"""Откат владельцем по HTTP (C21): список точек, откат одной командой, честная квитанция, идемпотентность и согласие для release/system."""

import uuid

import httpx
import pytest
from sqlalchemy import text
from test_rollback_points import BeforeImageRows, _seed_task_run  # noqa: F401

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import FixedContextAuthenticator, FixedOwnerAuthenticator
from swarmdeck.services import rollback
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.c21_rollback import RollbackCaptureDTO

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=91)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def command(payload, revision, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def capture(sessionmaker, owner_engine, scope="task"):
    task_id, _ = await _seed_task_run(owner_engine)
    async with owner_engine.begin() as conn:
        await conn.execute(text("CREATE TABLE IF NOT EXISTS rollback_test_rows (id integer PRIMARY KEY, value text NOT NULL, revision integer NOT NULL)"))
        await conn.execute(text("GRANT SELECT, UPDATE ON rollback_test_rows TO swarmdeck_runtime"))
        await conn.execute(text("INSERT INTO rollback_test_rows (id, value, revision) VALUES (1, 'before', 1) ON CONFLICT DO NOTHING"))
    request = RollbackCaptureDTO(
        scope=scope, reason="перед правкой", trigger="manual", task_id=str(task_id), run_id=None, release_id=None if scope != "release" else str(uuid.uuid4()),
        consistency_epoch="1", expected_revision="1", domains=["db_schema"],
    )
    async with sessionmaker.begin() as session:
        return task_id, await rollback.capture_rollback_point(session, request, handlers={"db_schema": BeforeImageRows()})


async def test_owner_lists_points_and_reverts_with_an_honest_partial_receipt_once(sessionmaker, owner_engine):
    task_id, point = await capture(sessionmaker, owner_engine)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        listed = (await client.get("/api/rollback/points", params={"task_id": str(task_id)})).json()["items"]
        assert [p["rollback_point_id"] for p in listed] == [point.rollback_point_id] and listed[0]["state"] == "ready"

        revert_id = uuid.uuid4()
        sent = command({"rollback_point_id": point.rollback_point_id}, listed[0]["expected_revision"], revert_id)
        first = await client.post("/api/rollback/revert", json=sent)
        assert first.status_code == 200, first.text
        receipt = first.json()["result"]
        # обработчика домена в процессе нет: откат честно «частично», а не «всё вернулось»
        assert receipt["state"] == "partial" and receipt["reverted_domains"] == [] and receipt["skipped_domains"] == [{"domain": "db_schema", "reason": "handler_unavailable"}]

        again = await client.post("/api/rollback/revert", json=sent)
        assert again.status_code == 200 and again.json()["result"] == receipt  # повтор той же команды — та же квитанция
        stored = (await client.get(f"/api/rollback/reverts/{revert_id}")).json()["data"]
        assert stored["state"] == "partial" and stored["revert_id"] == str(revert_id)

        second = await client.post("/api/rollback/revert", json=command({"rollback_point_id": point.rollback_point_id}, listed[0]["expected_revision"]))
        assert second.status_code == 409  # точка уже использована другим откатом
        assert (await client.get(f"/api/rollback/reverts/{uuid.uuid4()}")).status_code == 404


async def test_owner_can_preview_db_rows_without_consuming_the_point(sessionmaker, owner_engine):
    task_id, _run_id = await _seed_task_run(owner_engine)
    request = RollbackCaptureDTO(
        scope="task",
        reason="preview test",
        trigger="manual",
        task_id=str(task_id),
        run_id=None,
        release_id=None,
        consistency_epoch="1",
        expected_revision="1",
        domains=["db_rows"],
    )
    async with sessionmaker.begin() as session:
        point = await rollback.capture_rollback_point(session, request)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        response = await client.get(
            f"/api/rollback/points/{point.rollback_point_id}/preview",
            params={"expected_revision": "1"},
        )
    assert response.status_code == 200, response.text
    domain = response.json()["data"]["domains"][0]
    assert domain["domain"] == "db_rows" and domain["conflict"] is False
    async with sessionmaker.begin() as session:
        stored = await session.get(rollback.RollbackPoint, uuid.UUID(point.rollback_point_id))
        assert stored is not None and stored.consumed_by_revert_id is None


async def test_release_and_system_points_need_an_approval_and_a_stale_revision_is_refused(sessionmaker, owner_engine):
    _, release_point = await capture(sessionmaker, owner_engine, scope="release")
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        listed = (await client.get("/api/rollback/points")).json()["items"]
        revision = next(p for p in listed if p["rollback_point_id"] == release_point.rollback_point_id)["expected_revision"]
        refused = await client.post("/api/rollback/revert", json=command({"rollback_point_id": release_point.rollback_point_id}, revision))
        assert refused.status_code == 403 or "approval_required" in refused.text
        stale = await client.post("/api/rollback/revert", json=command({"rollback_point_id": release_point.rollback_point_id}, "99"))
        assert stale.status_code in (409, 403)


async def test_only_the_owner_can_see_or_use_rollback(sessionmaker, owner_engine):
    _, point = await capture(sessionmaker, owner_engine)
    principal = AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.run, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    app = create_app(sessionmaker, FixedContextAuthenticator(principal))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.get("/api/rollback/points")).status_code == 403
        assert (await client.post("/api/rollback/revert", json=command({"rollback_point_id": point.rollback_point_id}, "1"))).status_code == 403
