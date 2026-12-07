"""A2 stage03 on real PostgreSQL: verify -> activate -> Task.create through cookie auth, CSRF and real files.

Nothing is replaced except where a failure is injected on purpose (named in the test). Files live in a
real temporary WorkspaceStore; the runtime DB role runs every request; seed DDL uses the owner connection.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid

import httpx
import pytest
from sqwidix.workspace_manifest import register_payload
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import CommandReceipt, Task
from swarmdeck.core.models.harness_workspace import HarnessUploadOperation, HarnessWorkspaceRevision
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.core.models.royal import ChatSession
from swarmdeck.services import harness_bindings, workspace_revisions
from swarmdeck.services.harness_workspace_store import WorkspaceStore
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=8401)
FOREIGN_OWNER = uuid.UUID(int=8402)
PASSWORD = "synthetic" + "-a2-stage03-" + "phrase"
FINGERPRINT = "SHA256:" + "a" * 43
FILES = {"src/main.py": (b"print('x')\n", 0o644), "run.sh": (b"#!/bin/sh\n", 0o755), "docs/readme": (b"hi", 0o600)}
OLD = dict(goal="Stage03 task", role="coder", important=False, input_artifact_ids=[], template_id=None,
           template_revision=None)


def manifest_entries(files=None):
    return [{"path": p, "size": len(b), "sha256": hashlib.sha256(b).hexdigest(), "mode": m}
            for p, (b, m) in (files or FILES).items()]


def envelope(payload, expected=None, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": expected,
            "payload": payload}


@pytest.fixture
async def owner_sessions(sessionmaker):
    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"e" * 32)
    async with transaction(sessionmaker) as session:
        await sessions.set_password(session, PASSWORD)
    return sessions


@pytest.fixture
def store(tmp_path):
    return WorkspaceStore(tmp_path / "ws")


@pytest.fixture
async def client(sessionmaker, owner_sessions, store):
    app = create_app(sessionmaker, CookieSessionAuthenticator(owner_sessions), owner_sessions=owner_sessions,
                     feed_signing_key=b"f" * 32)
    app.state.harness_workspace_store = store
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.83", 1)),
                                 base_url="https://test") as client:
        yield client


@pytest.fixture
async def nodes(owner_sessionmaker):
    ids = {name: uuid.uuid4() for name in ("own", "other", "foreign", "disabled")}
    owners = {"own": OWNER, "other": OWNER, "foreign": FOREIGN_OWNER, "disabled": OWNER}
    async with transaction(owner_sessionmaker) as session:
        for name, node_id in ids.items():
            session.add(RoyNode(
                node_id=node_id, name=f"s3-{name}", owner_id=owners[name], host="203.0.113.10",
                api_base="http://127.0.0.1:8000", roles=["swarmdeck"], max_agents=2, token_hash="synthetic-node-hash",
                ssh_port=2222, ssh_user="worker", ssh_fingerprint=FINGERPRINT, enabled=name != "disabled"))
    return ids


@pytest.fixture
async def chats(owner_sessionmaker):
    ids = {"own": uuid.uuid4(), "foreign": uuid.uuid4()}
    async with transaction(owner_sessionmaker) as session:
        session.add(ChatSession(id=ids["own"], created_by=OWNER, title="S3"))
        session.add(ChatSession(id=ids["foreign"], created_by=FOREIGN_OWNER, title="S3 foreign"))
    return ids


async def login(client):
    response = await client.post("/api/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"Cookie": f"swarm_session={response.cookies['swarm_session']}",
            "X-CSRF-Token": response.json()["csrf_token"]}


def write_staging(store, locator, files=None):
    root = store.root / "staging" / locator
    for rel, (data, mode) in (files or FILES).items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.chmod(path, mode)
    return root


async def register(client, headers, node_id, store, files=None, stage=True):
    body = envelope(register_payload(str(node_id), manifest_entries(files)))
    response = await client.post("/api/harness/uploads", json=body, headers=headers)
    assert response.status_code == 201, response.text
    result = response.json()["result"]
    if stage:
        write_staging(store, result["transport_descriptor"]["staging_locator"], files)
    return result


async def status(client, headers, upload_id):
    response = await client.get(f"/api/harness/uploads/{upload_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def act(client, headers, upload_id, action, expected, command_id=None):
    return await client.post(f"/api/harness/uploads/{upload_id}/{action}", headers=headers,
                            json=envelope({}, expected, command_id))


async def to_active(client, headers, node_id, store, files=None):
    result = await register(client, headers, node_id, store, files)
    upload_id = result["upload_id"]
    verified = await act(client, headers, upload_id, "verify", result["revision"])
    assert verified.status_code == 200, verified.text
    current = await status(client, headers, upload_id)
    assert current["state"] == "verified", current
    activated = await act(client, headers, upload_id, "activate", current["revision"])
    assert activated.status_code == 200, activated.text
    return upload_id, activated.json()["result"]["workspace_revision"]


async def rows(sessionmaker, model):
    async with transaction(sessionmaker) as session:
        return (await session.scalars(select(model))).all()


async def create_task(client, headers, node_id, chat_id, ref, command_id=None):
    body = envelope(OLD | dict(execution="harness", server_id=str(node_id), chat_session_id=str(chat_id),
                               workspace_revision=ref), None, command_id)
    return await client.post("/api/tasks", json=body, headers=headers)


async def upload_row(sessionmaker, upload_id):
    async with transaction(sessionmaker) as session:
        return await session.get(HarnessUploadOperation, uuid.UUID(str(upload_id)), populate_existing=True)


def parsed(row):
    from sqwidix.workspace_manifest import parse_canonical_bytes
    return parse_canonical_bytes(bytes(row.manifest))


# ---------------------------------------------------------------- verify / activate effects

async def test_verify_reads_real_bytes_and_activate_publishes_readonly_input(client, nodes, store, sessionmaker):
    headers = await login(client)
    upload_id, ref = await to_active(client, headers, nodes["own"], store)
    row = await upload_row(sessionmaker, upload_id)
    assert row.state == "active" and row.workspace_revision_ref == ref and ref.startswith("rev-")
    assert row.verified_manifest_sha256 == row.manifest_sha256 and row.verified_generation == row.frozen_generation
    revisions = await rows(sessionmaker, HarnessWorkspaceRevision)
    assert [r.revision_ref for r in revisions] == [ref] and revisions[0].published_marker == row.published_marker
    published = store.published_path(ref)
    for rel, (data, _mode) in FILES.items():
        assert (published / rel).read_bytes() == data
        assert (published / rel).stat().st_mode & 0o222 == 0
    if os.geteuid() != 0:
        with pytest.raises(PermissionError):
            (published / "new.txt").write_bytes(b"x")
    assert (await status(client, headers, upload_id))["workspace_revision"] == ref
    assert not any((store.root / "frozen").iterdir())


@pytest.mark.parametrize("damage,code", [
    ("missing", "verify_missing_file"), ("extra", "verify_extra_file"), ("changed", "verify_content_mismatch"),
    ("truncated", "verify_size_mismatch"), ("mode", "verify_mode_mismatch"), ("absent", "verify_missing_tree"),
])
async def test_partial_or_altered_tree_never_becomes_verified_or_active(client, nodes, store, sessionmaker, damage, code):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store, stage=damage != "absent")
    root = store.root / "staging" / result["transport_descriptor"]["staging_locator"]
    if damage == "missing":
        write_staging(store, result["transport_descriptor"]["staging_locator"])
        (root / "run.sh").unlink()
    elif damage == "extra":
        (root / "extra.bin").write_bytes(b"?")
    elif damage == "changed":
        (root / "src/main.py").write_bytes(b"print('y')\n")
    elif damage == "truncated":
        (root / "src/main.py").write_bytes(b"pri")
    elif damage == "mode":
        os.chmod(root / "run.sh", 0o644)
    response = await act(client, headers, result["upload_id"], "verify", result["revision"])
    assert response.status_code == 200, response.text
    view = response.json()["result"]
    assert view["state"] == "staging" and view["error_code"] == code and view["verified_manifest_sha256"] is None
    row = await upload_row(sessionmaker, result["upload_id"])
    assert (row.verified_generation, row.verified_at, row.frozen_generation) == (None, None, None)
    refused = await act(client, headers, result["upload_id"], "activate", view["revision"])
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "state_conflict"
    assert await rows(sessionmaker, HarnessWorkspaceRevision) == []
    assert list((store.root / "published").iterdir()) == [] and list((store.root / "frozen").iterdir()) == []


async def test_failed_verify_can_be_repaired_and_reverified(client, nodes, store):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    root = store.root / "staging" / result["transport_descriptor"]["staging_locator"]
    (root / "run.sh").unlink()
    failed = (await act(client, headers, result["upload_id"], "verify", result["revision"])).json()["result"]
    assert failed["state"] == "staging"
    (root / "run.sh").write_bytes(FILES["run.sh"][0])
    os.chmod(root / "run.sh", 0o755)
    fixed = (await act(client, headers, result["upload_id"], "verify", failed["revision"])).json()["result"]
    assert fixed["state"] == "verified" and fixed["error_code"] is None
    assert fixed["verified_manifest_sha256"] == fixed["manifest_sha256"]


async def test_same_command_replays_receipt_without_touching_files_or_state(client, nodes, store, sessionmaker):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    command_id = uuid.uuid4()
    first = await act(client, headers, result["upload_id"], "verify", result["revision"], command_id)
    assert first.status_code == 200 and first.json()["result"]["state"] == "verified"
    revision_after = (await upload_row(sessionmaker, result["upload_id"])).revision
    # The staging tree disappears; a true replay must not re-read it or move the operation.
    import shutil
    shutil.rmtree(store.root / "staging" / result["transport_descriptor"]["staging_locator"])
    again = await act(client, headers, result["upload_id"], "verify", result["revision"], command_id)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["result"] == first.json()["result"]
    row = await upload_row(sessionmaker, result["upload_id"])
    assert (row.state, row.revision) == ("verified", revision_after)
    changed = await act(client, headers, result["upload_id"], "verify", "99", command_id)
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "idempotency_conflict"


async def test_stale_expected_revision_is_409_and_changes_nothing(client, nodes, store, sessionmaker):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    assert (await act(client, headers, result["upload_id"], "verify", result["revision"])).status_code == 200
    stale = await act(client, headers, result["upload_id"], "verify", result["revision"])
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
    assert stale.json()["error"]["current_revision"] == (await status(client, headers, result["upload_id"]))["revision"]
    assert (await upload_row(sessionmaker, result["upload_id"])).state == "verified"
    missing = await client.post(f"/api/harness/uploads/{result['upload_id']}/verify", headers=headers,
                                json=envelope({}, None))
    assert missing.status_code == 422
    unknown = await act(client, headers, uuid.uuid4(), "verify", "1")
    assert unknown.status_code == 404


async def test_concurrent_verify_with_different_commands_has_one_winner(client, nodes, store, sessionmaker):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    responses = await asyncio.gather(*[act(client, headers, result["upload_id"], "verify", result["revision"])
                                       for _ in range(5)])
    codes = sorted(r.status_code for r in responses)
    assert codes.count(200) == 1 and set(codes) <= {200, 409}, [r.text for r in responses]
    row = await upload_row(sessionmaker, result["upload_id"])
    assert row.state == "verified" and row.generation == 2
    assert len(list((store.root / "frozen").iterdir())) == 1


async def test_staging_mutation_after_verify_cannot_change_published_bytes(client, nodes, store):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    assert (await act(client, headers, result["upload_id"], "verify", result["revision"])).status_code == 200
    root = store.root / "staging" / result["transport_descriptor"]["staging_locator"]
    (root / "src/main.py").write_bytes(b"print('evil')\n")  # writer keeps going after verify
    current = await status(client, headers, result["upload_id"])
    activated = await act(client, headers, result["upload_id"], "activate", current["revision"])
    assert activated.status_code == 200, activated.text
    ref = activated.json()["result"]["workspace_revision"]
    assert (store.published_path(ref) / "src/main.py").read_bytes() == FILES["src/main.py"][0]


async def test_activate_requires_verified_state_and_current_revision(client, nodes, store, sessionmaker):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    early = await act(client, headers, result["upload_id"], "activate", result["revision"])
    assert early.status_code == 409 and early.json()["error"]["code"] == "state_conflict"
    assert await rows(sessionmaker, HarnessWorkspaceRevision) == []
    await act(client, headers, result["upload_id"], "verify", result["revision"])
    stale = await act(client, headers, result["upload_id"], "activate", result["revision"])
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
    assert list((store.root / "published").iterdir()) == []


async def test_concurrent_activate_publishes_once_and_returns_same_ref(client, nodes, store, sessionmaker):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    await act(client, headers, result["upload_id"], "verify", result["revision"])
    current = await status(client, headers, result["upload_id"])
    responses = await asyncio.gather(*[act(client, headers, result["upload_id"], "activate", current["revision"])
                                       for _ in range(5)])
    assert any(r.status_code == 200 for r in responses), [r.text for r in responses]
    assert {r.status_code for r in responses} <= {200, 409}
    refs = {r.json()["result"]["workspace_revision"] for r in responses if r.status_code == 200}
    assert len(refs) == 1
    assert len(await rows(sessionmaker, HarnessWorkspaceRevision)) == 1
    assert [p.name for p in (store.root / "published").iterdir()] == list(refs)
    # A new command after the goal is reached returns the current evidence and publishes nothing again.
    latest = await status(client, headers, result["upload_id"])
    later = await act(client, headers, result["upload_id"], "activate", latest["revision"])
    assert later.status_code == 200 and later.json()["result"]["workspace_revision"] == refs.pop()
    assert len(await rows(sessionmaker, HarnessWorkspaceRevision)) == 1


async def test_tampered_frozen_copy_blocks_activation_and_demotes_verification(client, nodes, store, sessionmaker):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    await act(client, headers, result["upload_id"], "verify", result["revision"])
    frozen = next((store.root / "frozen").iterdir())
    os.chmod(frozen / "src", 0o700)
    os.chmod(frozen / "src/main.py", 0o600)
    (frozen / "src/main.py").write_bytes(b"corrupt")
    current = await status(client, headers, result["upload_id"])
    refused = await act(client, headers, result["upload_id"], "activate", current["revision"])
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "state_conflict"
    row = await upload_row(sessionmaker, result["upload_id"])
    assert row.state == "staging" and row.error_code == "frozen_changed" and row.verified_generation is None
    assert await rows(sessionmaker, HarnessWorkspaceRevision) == []
    assert list((store.root / "published").iterdir()) == []


async def test_commit_failure_after_filesystem_publish_is_reconciled_not_republished(
    client, nodes, store, sessionmaker, monkeypatch,
):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    await act(client, headers, result["upload_id"], "verify", result["revision"])
    current = await status(client, headers, result["upload_id"])
    original = workspace_revisions.complete_activate

    async def crash_after_publish(session, store_, *, plan):
        await original(session, store_, plan=plan)  # rename done and rows written inside the transaction ...
        raise SwarmError(ErrorCode.dependency_unavailable)  # ... but the command never commits

    monkeypatch.setattr(workspace_revisions, "complete_activate", crash_after_publish)
    failed = await act(client, headers, result["upload_id"], "activate", current["revision"])
    assert failed.status_code == 503, failed.text
    monkeypatch.setattr(workspace_revisions, "complete_activate", original)  # reconcile reuses the real completion
    row = await upload_row(sessionmaker, result["upload_id"])
    assert row.state == "verified" and row.workspace_revision_ref is None  # DB rolled back, no timeout-as-success
    assert await rows(sessionmaker, HarnessWorkspaceRevision) == []
    ref = f"rev-{uuid.UUID(result['upload_id']).hex}-g{row.verified_generation}"
    assert store.read_marker(ref)["digest"] == row.manifest_sha256 and store.published_path(ref).is_dir()
    seen = await workspace_revisions.reconcile(sessionmaker, store, owner_id=OWNER, upload_id=uuid.UUID(result["upload_id"]))
    assert seen == "completed"
    done = await upload_row(sessionmaker, result["upload_id"])
    assert done.state == "active" and done.workspace_revision_ref == ref
    assert len(await rows(sessionmaker, HarnessWorkspaceRevision)) == 1
    again = await workspace_revisions.reconcile(sessionmaker, store, owner_id=OWNER, upload_id=uuid.UUID(result["upload_id"]))
    assert again == "active" and len(await rows(sessionmaker, HarnessWorkspaceRevision)) == 1


async def test_retry_after_commit_failure_adopts_existing_publication(client, nodes, store, sessionmaker, monkeypatch):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    await act(client, headers, result["upload_id"], "verify", result["revision"])
    current = await status(client, headers, result["upload_id"])
    original = workspace_revisions.complete_activate

    async def crash(session, store_, *, plan):
        await original(session, store_, plan=plan)
        raise SwarmError(ErrorCode.dependency_unavailable)

    monkeypatch.setattr(workspace_revisions, "complete_activate", crash)
    assert (await act(client, headers, result["upload_id"], "activate", current["revision"])).status_code == 503
    monkeypatch.setattr(workspace_revisions, "complete_activate", original)
    retried = await act(client, headers, result["upload_id"], "activate", current["revision"])
    assert retried.status_code == 200, retried.text
    assert len(await rows(sessionmaker, HarnessWorkspaceRevision)) == 1
    assert len(list((store.root / "published").iterdir())) == 1


async def test_crash_before_marker_leaves_nothing_published_and_stale_verify_is_abandoned(
    client, nodes, store, sessionmaker, owner_sessionmaker,
):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    upload_id = uuid.UUID(result["upload_id"])
    plan = await workspace_revisions.plan_verify(sessionmaker, owner_id=OWNER, upload_id=upload_id,
                                                 expected_revision=result["revision"])
    assert plan.generation == 2
    # Fresh verifying operation: another verify is refused, reconcile keeps waiting.
    busy = await act(client, headers, result["upload_id"], "verify", str(plan.revision))
    assert busy.status_code == 409 and busy.json()["error"]["code"] == "state_conflict"
    assert await workspace_revisions.reconcile(sessionmaker, store, owner_id=OWNER, upload_id=upload_id) == "pending"
    # The worker died: the lease is long over.
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE harness_upload_operations SET frozen_at = now() - interval '1 hour' "
                                   "WHERE upload_id = :u"), {"u": upload_id})
    assert await workspace_revisions.reconcile(sessionmaker, store, owner_id=OWNER, upload_id=upload_id) == "abandoned"
    row = await upload_row(sessionmaker, upload_id)
    assert row.state == "staging" and row.error_code == "verify_abandoned" and row.verified_generation is None
    assert list((store.root / "published").iterdir()) == []
    ok = await act(client, headers, result["upload_id"], "verify", int_str(row.revision))
    assert ok.status_code == 200 and ok.json()["result"]["state"] == "verified"


def int_str(value):
    return str(int(value))


async def test_verify_unavailable_store_error_releases_generation(client, nodes, store, sessionmaker, monkeypatch):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)

    def boom(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(WorkspaceStore, "stage_copy", boom)
    failed = await act(client, headers, result["upload_id"], "verify", result["revision"])
    assert failed.status_code == 503, failed.text
    row = await upload_row(sessionmaker, result["upload_id"])
    assert row.state == "staging" and row.error_code == "verify_unavailable" and row.verified_at is None
    monkeypatch.undo()
    retry = await act(client, headers, result["upload_id"], "verify", int_str(row.revision))
    assert retry.status_code == 200 and retry.json()["result"]["state"] == "verified"


async def test_verify_and_activate_are_owner_scoped_and_need_csrf_and_store(client, nodes, store, sessionmaker, owner_sessionmaker):
    headers = await login(client)
    result = await register(client, headers, nodes["own"], store)
    no_csrf = await client.post(f"/api/harness/uploads/{result['upload_id']}/verify",
                                headers={"Cookie": headers["Cookie"]}, json=envelope({}, result["revision"]))
    assert no_csrf.status_code == 403
    foreign_id = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        session.add(HarnessUploadOperation(
            upload_id=foreign_id, owner_id=FOREIGN_OWNER, node_id=nodes["foreign"], command_id=uuid.uuid4(),
            staging_id="stg-" + "d" * 32, staging_locator=f"{FOREIGN_OWNER}/{nodes['foreign']}/stg-{'d' * 32}",
            manifest=b"[]", manifest_sha256=hashlib.sha256(b"[]").hexdigest(), files_count=0, total_bytes=0))
    for action in ("verify", "activate"):
        response = await act(client, headers, foreign_id, action, "1")
        assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"
    client._transport.app.state.harness_workspace_store = None
    unavailable = await act(client, headers, result["upload_id"], "verify", result["revision"])
    assert unavailable.status_code == 503
    assert (await upload_row(sessionmaker, result["upload_id"])).state == "registered"


# ---------------------------------------------------------------- admission through real task.create

async def test_create_task_with_active_revision_stores_context_and_replays_same_task(
    client, nodes, chats, store, sessionmaker,
):
    headers = await login(client)
    _, ref = await to_active(client, headers, nodes["own"], store)
    command_id = uuid.uuid4()
    first = await create_task(client, headers, nodes["own"], chats["own"], ref, command_id)
    assert first.status_code == 201, first.text
    replay = await create_task(client, headers, nodes["own"], chats["own"], ref, command_id)
    assert replay.status_code == 201 and replay.json()["replayed"] is True
    assert replay.json()["entity_ref"] == first.json()["entity_ref"]
    task_id = uuid.UUID(first.json()["entity_ref"]["id"])
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1
        task = await session.get(Task, task_id)
        assert task.params["harness_v1"] == {
            "execution": "harness", "server_id": str(nodes["own"]), "chat_session_id": str(chats["own"]),
            "workspace_revision": ref}
    shown = await client.get(f"/api/tasks/{task_id}", headers=headers)
    assert shown.status_code == 200 and shown.json()["data"]["harness_v1"]["workspace_revision"] == ref
    listed = await client.get("/api/tasks", headers=headers)
    assert listed.json()["items"][0]["harness_v1"]["server_id"] == str(nodes["own"])
    changed = envelope(OLD | dict(execution="harness", server_id=str(nodes["own"]), chat_session_id=str(chats["own"]),
                                  workspace_revision=ref, goal="other"), None, command_id)
    conflict = await client.post("/api/tasks", json=changed, headers=headers)
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"


async def test_default_task_view_has_no_harness_key(client, nodes, sessionmaker):
    headers = await login(client)
    created = await client.post("/api/tasks", json=envelope(OLD), headers=headers)
    assert created.status_code == 201, created.text
    shown = await client.get(f"/api/tasks/{created.json()['entity_ref']['id']}", headers=headers)
    assert "harness_v1" not in shown.json()["data"]


async def test_admission_refusals_have_zero_task_inserts(client, nodes, chats, store, sessionmaker, owner_sessionmaker):
    headers = await login(client)
    upload_id, ref = await to_active(client, headers, nodes["own"], store)
    registered = await register(client, headers, nodes["other"], store)  # not verified, not active
    inactive_ref = f"rev-{uuid.UUID(registered['upload_id']).hex}-g1"
    cases = {
        "foreign node": (nodes["foreign"], chats["own"], ref, 404, "not_found"),
        "unknown node": (uuid.uuid4(), chats["own"], ref, 404, "not_found"),
        "foreign chat": (nodes["own"], chats["foreign"], ref, 404, "not_found"),
        "unknown chat": (nodes["own"], uuid.uuid4(), ref, 404, "not_found"),
        "unknown revision": (nodes["own"], chats["own"], f"rev-{uuid.uuid4().hex}-g2", 404, "not_found"),
        "revision on other node": (nodes["other"], chats["own"], ref, 409, "state_conflict"),
        "not active upload": (nodes["other"], chats["own"], inactive_ref, 409, "state_conflict"),
        "disabled node": (nodes["disabled"], chats["own"], ref, 409, "state_conflict"),
        "local receipt ref": (nodes["own"], chats["own"], "rev-local-receipt", 422, "unsupported_feature"),
    }
    for name, (node_id, chat_id, rev, status_code, code) in cases.items():
        response = await create_task(client, headers, node_id, chat_id, rev)
        assert (response.status_code, response.json()["error"]["code"]) == (status_code, code), (name, response.text)
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 0
    # A foreign owner's active revision is invisible even with a guessed ref.
    foreign_id = uuid.uuid4()
    foreign_ref = f"rev-{foreign_id.hex}-g2"
    async with transaction(owner_sessionmaker) as session:
        manifest = b"[]"
        digest = hashlib.sha256(manifest).hexdigest()
        session.add(HarnessUploadOperation(
            upload_id=foreign_id, owner_id=FOREIGN_OWNER, node_id=nodes["foreign"], command_id=uuid.uuid4(),
            staging_id="stg-" + "e" * 32, staging_locator=f"{FOREIGN_OWNER}/{nodes['foreign']}/stg-{'e' * 32}",
            manifest=manifest, manifest_sha256=digest, files_count=0, total_bytes=0))
        await session.flush()
        session.add(HarnessWorkspaceRevision(
            revision_id=uuid.uuid4(), revision_ref=foreign_ref, owner_id=FOREIGN_OWNER, node_id=nodes["foreign"],
            upload_id=foreign_id, verified_generation=2, staging_id="stg-" + "e" * 32, manifest=manifest,
            manifest_sha256=digest, verified_manifest_sha256=digest, files_count=0, total_bytes=0,
            published_marker="m", published_at=func.now()))
        await session.flush()
        await session.execute(text(
            "UPDATE harness_upload_operations SET state = 'active', generation = 2, frozen_generation = 2, "
            "frozen_at = now(), verified_generation = 2, verified_manifest_sha256 = manifest_sha256, "
            "verified_at = now(), published_marker = 'm', published_at = now(), workspace_revision_ref = :r "
            "WHERE upload_id = :u"), {"r": foreign_ref, "u": foreign_id})
    for node in (nodes["own"], nodes["foreign"]):
        hidden = await create_task(client, headers, node, chats["own"], foreign_ref)
        assert hidden.status_code == 404, hidden.text
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 0


async def test_lock_active_revision_holds_cleanup_off_until_the_task_transaction_ends(
    client, nodes, chats, store, sessionmaker, owner_sessionmaker,
):
    headers = await login(client)
    upload_id, ref = await to_active(client, headers, nodes["own"], store)
    blocked = False
    async with transaction(sessionmaker) as creator:
        revision = await workspace_revisions.lock_active_revision(
            creator, owner_id=OWNER, node_id=nodes["own"], ref=ref)
        assert revision.revision_ref == ref
        with pytest.raises(DBAPIError):  # cleanup must take X on the upload row; it cannot while create holds S
            async with transaction(owner_sessionmaker) as cleaner:
                await cleaner.execute(text("SET LOCAL lock_timeout = '300ms'"))
                await cleaner.execute(text("SELECT 1 FROM harness_upload_operations WHERE upload_id = :u FOR UPDATE"),
                                      {"u": uuid.UUID(upload_id)})
        blocked = True
    assert blocked


async def test_create_waits_for_a_running_cleanup_and_then_succeeds(
    client, nodes, chats, store, sessionmaker, owner_sessionmaker,
):
    headers = await login(client)
    upload_id, ref = await to_active(client, headers, nodes["own"], store)
    started = asyncio.Event()

    async def cleanup():
        async with transaction(owner_sessionmaker) as cleaner:
            await cleaner.execute(text("SELECT 1 FROM harness_upload_operations WHERE upload_id = :u FOR UPDATE"),
                                  {"u": uuid.UUID(upload_id)})
            started.set()
            await asyncio.sleep(0.7)

    cleaner = asyncio.create_task(cleanup())
    await started.wait()
    begun = asyncio.get_running_loop().time()
    response = await create_task(client, headers, nodes["own"], chats["own"], ref)
    await cleaner
    assert response.status_code == 201, response.text
    assert asyncio.get_running_loop().time() - begun >= 0.5  # it really waited on the upload row


async def test_binding_context_check_uses_real_registry_and_node(client, nodes, chats, store, sessionmaker, owner_sessionmaker):
    headers = await login(client)
    _, ref = await to_active(client, headers, nodes["own"], store)
    created = await create_task(client, headers, nodes["own"], chats["own"], ref)
    task_id = created.json()["entity_ref"]["id"]
    ids = dict(task_id=task_id, run_id=str(uuid.uuid4()), runtime_session_id=str(uuid.uuid4()),
               lease_id=str(uuid.uuid4()))
    binding = harness_bindings.Binding(
        owner_id=str(OWNER), server_id=str(nodes["own"]), chat_session_id=str(chats["own"]),
        workspace_ref=task_id, workspace_revision=ref, attempt_no=1, run_epoch=1, stop_epoch=0, restore_epoch=0, **ids)

    async def check(b):
        async with transaction(sessionmaker) as session:
            task = await session.get(Task, uuid.UUID(task_id))
            await harness_bindings._check_admitted_context(session, task, b, owner_id=str(OWNER))

    await check(binding)
    for field, value in (("server_id", str(nodes["other"])), ("chat_session_id", str(chats["foreign"])),
                         ("workspace_revision", f"rev-{uuid.uuid4().hex}-g1")):
        with pytest.raises(harness_bindings.BindingError):
            await check(harness_bindings.Binding.model_validate({**binding.model_dump(), field: value}))
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE roy_nodes SET enabled = false WHERE node_id = :n"), {"n": nodes["own"]})
    with pytest.raises(harness_bindings.BindingError, match="server unavailable"):
        await check(binding)


async def test_recover_and_quiescence_ack_still_work_after_node_is_disabled_but_bind_is_refused(
    client, nodes, chats, store, sessionmaker, owner_sessionmaker,
):
    headers = await login(client)
    _, ref = await to_active(client, headers, nodes["own"], store)
    task_id = (await create_task(client, headers, nodes["own"], chats["own"], ref)).json()["entity_ref"]["id"]
    run_id, lease_id, receipt_id, observation = (uuid.uuid4() for _ in range(4))
    binding = harness_bindings.Binding(
        owner_id=str(OWNER), server_id=str(nodes["own"]), task_id=task_id, run_id=str(run_id),
        chat_session_id=str(chats["own"]), runtime_session_id=str(uuid.uuid4()), workspace_ref=task_id,
        workspace_revision=ref, attempt_no=1, run_epoch=1, lease_id=str(lease_id), stop_epoch=0, restore_epoch=0)
    receipt = harness_bindings.Receipt(binding=binding, receipt_id=str(receipt_id), state="execution_unknown")
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text(
            "INSERT INTO agent_runs (run_id, task_id, attempt_no, lease_id, holder_id, status, lease_state, run_epoch, "
            "leader_epoch, stop_epoch, restore_epoch, policy_revision, token_hash, expires_at, adapter) VALUES "
            "(:r, :t, 1, :l, :h, 'running', 'active', 1, 1, 0, 0, 1, 'sha256:' || repeat('a', 64), now() + interval '1 minute', "
            "CAST(:a AS jsonb))"),
            {"r": run_id, "t": uuid.UUID(task_id), "l": lease_id, "h": uuid.uuid4(),
             "a": json.dumps({harness_bindings.NAMESPACE: receipt.model_dump(mode="json")})})
        await session.execute(text("UPDATE roy_nodes SET enabled = false WHERE node_id = :n"), {"n": nodes["own"]})
    kwargs = dict(owner_id=str(OWNER), server_id=str(nodes["own"]))
    async with transaction(sessionmaker) as session:
        assert (await harness_bindings.recover(session, binding, **kwargs)) == receipt
    async with transaction(sessionmaker) as session:
        acked = await harness_bindings.acknowledge_quiescence(
            session, binding, receipt_id=str(receipt_id), observation_id=str(observation), exited=True,
            inventory=set(), **kwargs)
    assert acked.state == "quiescent" and acked.physical_ack_id == str(observation)
    second_run, second_lease = uuid.uuid4(), uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        # ux_agent_runs_active allows one active lease per task: retire the first run.
        await session.execute(text(
            "UPDATE agent_runs SET lease_state = 'revoked', status = 'finished' WHERE run_id = :r"), {"r": run_id})
        await session.execute(text(
            "INSERT INTO agent_runs (run_id, task_id, attempt_no, lease_id, holder_id, status, lease_state, run_epoch, "
            "leader_epoch, stop_epoch, restore_epoch, policy_revision, token_hash, expires_at) VALUES "
            "(:r, :t, 2, :l, :h, 'running', 'active', 2, 1, 0, 0, 1, 'sha256:' || repeat('b', 64), now() + interval '1 minute')"),
            {"r": second_run, "t": uuid.UUID(task_id), "l": second_lease, "h": uuid.uuid4()})
    fresh = harness_bindings.Binding.model_validate({
        **binding.model_dump(), "run_id": str(second_run), "lease_id": str(second_lease), "attempt_no": 2,
        "run_epoch": 2})
    async with transaction(sessionmaker) as session:
        with pytest.raises(harness_bindings.BindingError, match="server unavailable"):
            await harness_bindings.bind(session, fresh, run_token="synthetic", **kwargs)


async def test_published_revision_row_and_marker_survive_and_runtime_cannot_mutate_them(
    client, nodes, store, sessionmaker,
):
    headers = await login(client)
    _, ref = await to_active(client, headers, nodes["own"], store)
    for sql in ("UPDATE harness_workspace_revisions SET files_count = 0", "DELETE FROM harness_workspace_revisions"):
        with pytest.raises(DBAPIError):
            async with transaction(sessionmaker) as session:
                await session.execute(text(sql))
    assert store.read_marker(ref)["revision_ref"] == ref
    receipts = await rows(sessionmaker, CommandReceipt)
    kinds = {r.command_kind for r in receipts}
    assert {"harness.upload.register", "harness.upload.verify", "harness.upload.activate"} <= kinds
