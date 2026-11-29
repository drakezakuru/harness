"""Fencing исхода запуска и повтор команд агента после отзыва lease (замечания независимого ревью)."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import leases, tasks
from swarmdeck.testing.runs import RunHandle, start_run, task_revision
from swarmdeck.wire.c02_task import Wait
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=51)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def command(payload, *, revision, command_id=None):
    return {"schema_version": "0.2", "command_id": command_id or str(uuid.uuid4()),
            "expected_revision": revision, "payload": payload}


def bearer(run: RunHandle):
    return {"Authorization": f"Bearer {run.run_token}"}


async def expect(code, coro):
    with pytest.raises(SwarmError) as caught:
        await coro
    assert caught.value.code is code, caught.value


async def test_finish_replay_after_the_lease_was_revoked_returns_the_stored_result(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    body = command({"outcome": "completed", "summary": "готово", "artifact_ids": [], "test_result_ids": [],
                    "limitations": []}, revision=revision)
    first = await client.post("/agent/finish", json=body, headers=bearer(run))
    assert first.status_code == 200 and first.json()["replayed"] is False

    lost_response_retry = await client.post("/agent/finish", json=body, headers=bearer(run))
    assert lost_response_retry.status_code == 200, lost_response_retry.text
    assert lost_response_retry.json()["replayed"] is True
    assert lost_response_retry.json()["result"] == first.json()["result"]

    other = command(body["payload"], revision=first.json()["result"]["revision"])  # новая команда — эффекта нет
    rejected = await client.post("/agent/finish", json=other, headers=bearer(run))
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "stale_run"
    assert (await client.get(f"/api/tasks/{run.task_id}")).json()["data"]["state"] == "done"


async def test_ask_replay_after_the_run_was_drained_returns_the_stored_result(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    body = command({"question": "продолжать?", "choices": [], "checkpoint_artifact_id": str(uuid.uuid4())}, revision=revision)
    first = await client.post("/agent/ask", json=body, headers=bearer(run))
    assert first.status_code == 200
    async with transaction(sessionmaker) as session:  # executor остановлен, lease снят
        await leases.revoke_lease(session, run.run_id)
    again = await client.post("/agent/ask", json=body, headers=bearer(run))
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["result"] == first.json()["result"]


async def test_a_token_proves_identity_only_and_nothing_else(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    wrong = {"Authorization": "Bearer " + "x" * 40}
    body = command({"outcome": "completed", "summary": "x", "artifact_ids": [], "test_result_ids": [], "limitations": []}, revision=revision)
    unknown = await client.post("/agent/finish", json=body, headers=wrong)
    assert unknown.status_code == 409 and unknown.json()["error"]["code"] == "stale_run"
    cancel = command({}, revision=revision)
    await client.post(f"/api/tasks/{run.task_id}/cancel", json=cancel)
    late = await client.post("/agent/finish", json=body, headers=bearer(run))  # новая команда после отмены
    assert late.status_code == 409 and late.json()["error"]["code"] == "stale_run"
    assert (await client.get(f"/api/tasks/{run.task_id}")).json()["data"]["state"] == "cancelled"


async def _starting(sessionmaker) -> RunHandle:
    return await start_run(sessionmaker, owner_id=OWNER, first_heartbeat=False)


async def _outcome(sessionmaker, run, **kw):
    async with transaction(sessionmaker) as session:
        revision = (await tasks.get_task_snapshot(session, run.task_id)).revision
        return await leases.record_start_outcome(
            session, run.task_id, run_id=run.run_id, expected_revision=revision, outcome="not_started", **kw
        )


async def test_start_outcome_is_recorded_by_the_leader_that_started_the_run(sessionmaker):
    run = await _starting(sessionmaker)
    snapshot = await _outcome(sessionmaker, run)
    assert snapshot.state.value == "queued" and snapshot.active_run_id is None


async def test_start_outcome_is_refused_after_a_leader_change(sessionmaker, owner_sessionmaker):
    run = await _starting(sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("UPDATE leader_leases SET holder_id = :h, leader_epoch = leader_epoch + 1 WHERE name = 'orchestrator'"),
            {"h": uuid.uuid4()},
        )
    await expect(ErrorCode.stale_run, _outcome(sessionmaker, run))
    async with transaction(sessionmaker) as session:
        assert (await tasks.get_task_snapshot(session, run.task_id)).state.value == "starting"


async def test_start_outcome_fails_closed_when_the_leader_lease_expired_or_is_missing(sessionmaker, owner_sessionmaker):
    run = await _starting(sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE leader_leases SET expires_at = :t WHERE name = 'orchestrator'"),
                              {"t": datetime.now(UTC) - timedelta(seconds=1)})
    await expect(ErrorCode.authority_unavailable, _outcome(sessionmaker, run))
    async with transaction(sessionmaker) as session:
        assert (await tasks.get_task_snapshot(session, run.task_id)).state.value == "starting"


def test_a_wait_cannot_carry_children_unless_it_waits_for_children():
    base = {"wait_id": str(uuid.uuid4()), "generation": "1", "question_id": None, "completion_policy": None,
            "operation_id": None, "checkpoint_artifact_id": None, "satisfied": False}
    child = [str(uuid.uuid4())]
    for reason in ("budget", "resource"):
        Wait(**base, reason=reason, child_task_ids=[])
        with pytest.raises(ValueError):
            Wait(**base, reason=reason, child_task_ids=child)
    with pytest.raises(ValueError):
        Wait(**{**base, "operation_id": str(uuid.uuid4())}, reason="reconciliation", child_task_ids=child)
    Wait(**{**base, "completion_policy": "all_terminal"}, reason="children", child_task_ids=child)
