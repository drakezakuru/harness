"""HTTP для панели: согласования, журнал сессий, промпты (PostgreSQL, роль runtime)."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import approvals, journal
from swarmdeck.services.approvals import ActionTarget
from swarmdeck.testing.factories import digest
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c05_approval import ApprovalKind

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=101)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def command(payload, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def new_approval(sessionmaker):
    async with transaction(sessionmaker) as session:
        row = await approvals.create_approval(
            session, owner_id=OWNER,
            target=ActionTarget(action_kind=ApprovalKind.patch_accept, target_id=uuid.uuid4(), target_revision=1, payload_hash=digest("p")),
        )
        return row.approval_id


async def test_approvals_list_decide_and_revoke(client, sessionmaker):
    approval_id = await new_approval(sessionmaker)
    listed = (await client.get("/api/approvals", params={"status": "pending"})).json()["items"]
    assert [a["approval_id"] for a in listed] == [str(approval_id)] and listed[0]["status"] == "pending"
    assert (await client.get(f"/api/approvals/{approval_id}")).json()["data"]["revision"] == listed[0]["revision"]

    stale = await client.post(f"/api/approvals/{approval_id}/decision", json=command({"decision": "approve"}, "99"))
    assert stale.status_code == 409, stale.text
    done = await client.post(f"/api/approvals/{approval_id}/decision", json=command({"decision": "approve"}, listed[0]["revision"]))
    assert done.status_code == 200 and done.json()["result"]["status"] == "approved"
    revision = done.json()["result"]["revision"]
    revoked = await client.post(f"/api/approvals/{approval_id}/revoke", json=command({}, revision))
    assert revoked.status_code == 200 and revoked.json()["result"]["status"] == "revoked"
    assert (await client.get("/api/approvals", params={"status": "pending"})).json()["items"] == []
    assert (await client.post(f"/api/approvals/{uuid.uuid4()}/decision", json=command({"decision": "approve"}, "1"))).status_code == 404
    assert (await client.post(f"/api/approvals/{approval_id}/decision", json=command({"decision": "maybe"}, "1"))).status_code == 422


async def test_sessions_and_entries_are_readable_by_the_owner_only(client, sessionmaker):
    run = await start_run(sessionmaker)
    async with transaction(sessionmaker) as session:
        created = await journal.create_session_run(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id))
        await journal.append_entry(session, uuid.UUID(created.session_id), kind="decision", summary="решение", correlation_id=uuid.uuid4())
    listed = await client.get("/api/sessions", params={"task_id": run.task_id})
    assert listed.status_code == 200 and [s["session_id"] for s in listed.json()["items"]] == [created.session_id]
    entries = await client.get(f"/api/sessions/{created.session_id}/entries")
    assert entries.status_code == 200 and [e["kind"] for e in entries.json()["entries"]] == ["decision"]
    assert (await client.get(f"/api/sessions/{uuid.uuid4()}/entries")).status_code == 404
    assert (await client.get("/api/sessions")).status_code == 422
    assert (await client.get("/api/sessions", params={"incomplete": "true"})).json()["items"]
    app = create_app(sessionmaker, DenyAllAuthenticator())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
        assert (await anon.get("/api/sessions", params={"task_id": run.task_id})).status_code in (401, 403)
        assert (await anon.get("/api/approvals")).status_code in (401, 403)


async def test_prompt_publish_history_text_and_rollback(client):
    first = await client.post("/api/prompts/role/coder", json=command({"content": "Первая версия роли", "note": "старт"}))
    assert first.status_code == 201, first.text
    revision = first.json()["result"]["revision"]
    first_version = first.json()["result"]["version"]["version_id"]
    second = await client.post("/api/prompts/role/coder", json=command({"content": "Вторая версия"}, revision))
    assert second.status_code == 201
    stale = await client.post("/api/prompts/role/coder", json=command({"content": "Третья"}, revision))
    assert stale.status_code == 409, stale.text

    history = (await client.get("/api/prompts/role/coder")).json()
    assert [v["version_no"] for v in history["versions"]] == [2, 1] and history["current"]["version"]["version_no"] == 2
    text = (await client.get(f"/api/prompts/versions/{first_version}")).json()["content"]
    assert text == "Первая версия роли"
    back = await client.post("/api/prompts/role/coder/rollback", json=command({"version_id": first_version}, history["current"]["revision"]))
    assert back.status_code == 200 and back.json()["result"]["version"]["version_no"] == 3
    assert (await client.get("/api/prompts/role/coder")).json()["current"]["version"]["rollback_of"] == first_version
    for path, payload in (("/api/prompts/role/claim", {"content": "x"}), ("/api/prompts/common/common", {"content": " "}),
                          ("/api/prompts/bogus/x", {"content": "x"}), ("/api/prompts/common/common", {"content": "ключ sk-" + "a1B2" * 12})):
        assert (await client.post(path, json=command(payload))).status_code in (400, 422), path
