"""A2 register/status through real cookie auth, CSRF and migrated PostgreSQL (runtime role).

Nothing is replaced: authenticator, command receipts, node lookup and SQL are production code.
Seed data and DDL-level checks use the owner/admin connections of the shared PG fixtures.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import subprocess
import sys
import time
import uuid

import httpx
import psycopg
import pytest
from sqwidix.workspace_manifest import canonical_bytes, manifest_digest, register_payload
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import CommandReceipt
from swarmdeck.core.models.harness_workspace import HarnessUploadOperation, HarnessWorkspaceRevision
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.db.roles import MIGRATOR
from swarmdeck.services import workspace_revisions
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.testing.pg import _PREFIX, BACKEND_DIR, PgDb, _drop
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
# Звено, которое поднимает тест миграции, — но не голова: номер головы в тесте не фиксируется.
WORKSPACE_REVISIONS_REVISION = "0082"

OWNER = uuid.UUID(int=8301)
FOREIGN_OWNER = uuid.UUID(int=8302)
PASSWORD = "synthetic" + "-a2-owner-" + "phrase"
FINGERPRINT = "SHA256:" + "a" * 43
SHA = hashlib.sha256(b"payload").hexdigest()


def manifest_entries(count=2, prefix="src"):
    return [
        {"path": f"{prefix}/f{i:05d}.py", "size": i + 1, "sha256": SHA, "mode": 0o644}
        for i in range(count)
    ]


def register_body(server_id, entries=None, command_id=None):
    return {
        "schema_version": "0.2",
        "command_id": str(command_id or uuid.uuid4()),
        "expected_revision": None,
        "payload": register_payload(str(server_id), entries or manifest_entries()),
    }


@pytest.fixture
async def owner_sessions(sessionmaker):
    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"e" * 32)
    async with transaction(sessionmaker) as session:
        await sessions.set_password(session, PASSWORD)
    return sessions


@pytest.fixture
async def client(sessionmaker, owner_sessions):
    app = create_app(
        sessionmaker, CookieSessionAuthenticator(owner_sessions),
        owner_sessions=owner_sessions, feed_signing_key=b"f" * 32,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("203.0.113.82", 1)), base_url="https://test",
    ) as client:
        yield client


@pytest.fixture
async def nodes(owner_sessionmaker):
    ids = {name: uuid.uuid4() for name in ("own", "foreign", "unowned", "disabled", "unpinned", "missing")}
    specs = {
        "own": (OWNER, True, FINGERPRINT), "foreign": (FOREIGN_OWNER, True, FINGERPRINT),
        "unowned": (None, True, FINGERPRINT), "disabled": (OWNER, False, FINGERPRINT),
        "unpinned": (OWNER, True, None),
    }
    async with transaction(owner_sessionmaker) as session:
        for name, (owner, enabled, fingerprint) in specs.items():
            session.add(RoyNode(
                node_id=ids[name], name=f"a2-{name}", owner_id=owner, host="203.0.113.10",
                api_base="http://127.0.0.1:8000", roles=["swarmdeck"], max_agents=2,
                token_hash="synthetic-node-hash", ssh_port=2222, ssh_user="worker",
                ssh_fingerprint=fingerprint, enabled=enabled,
            ))
    return ids


async def login(client):
    response = await client.post("/api/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200, response.text
    return {
        "Cookie": f"swarm_session={response.cookies['swarm_session']}",
        "X-CSRF-Token": response.json()["csrf_token"],
    }


async def post(client, headers, body):
    return await client.post("/api/harness/uploads", json=body, headers=headers)


async def count(sessionmaker, model=HarnessUploadOperation):
    async with transaction(sessionmaker) as session:
        return await session.scalar(select(func.count()).select_from(model))


async def test_register_creates_one_registered_upload_with_descriptor_and_no_evidence(
    client, nodes, sessionmaker,
):
    headers = await login(client)
    body = register_body(nodes["own"])
    response = await post(client, headers, body)
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    result = response.json()["result"]
    assert result["state"] == "registered" and result["revision"] == "1"
    assert result["server_id"] == str(nodes["own"])
    assert result["verified_manifest_sha256"] is None and result["workspace_revision"] is None
    assert result["manifest_sha256"] == body["payload"]["manifest_sha256"]
    descriptor = result["transport_descriptor"]
    assert descriptor["version"] == 1 and descriptor["node_id"] == str(nodes["own"])
    assert (descriptor["host"], descriptor["user"], descriptor["port"]) == ("203.0.113.10", "worker", 2222)
    assert descriptor["fingerprint"] == FINGERPRINT
    assert descriptor["staging_id"] == result["staging_id"]
    assert descriptor["staging_locator"] == f"{OWNER}/{nodes['own']}/{result['staging_id']}"
    for forbidden in ("ssh_key", "token_hash", "ciphertext", "private", "password"):
        assert forbidden not in response.text.lower()
    async with transaction(sessionmaker) as session:
        row = await session.get(HarnessUploadOperation, uuid.UUID(result["upload_id"]))
        assert row.owner_id == OWNER and row.node_id == nodes["own"] and row.state == "registered"
        assert row.manifest == canonical_bytes(body["payload"]["manifest"])
        assert row.manifest_sha256 == manifest_digest(body["payload"]["manifest"])
        assert (row.verified_manifest_sha256, row.verified_at, row.frozen_at, row.published_marker,
                row.workspace_revision_ref) == (None,) * 5
        assert await session.scalar(select(func.count()).select_from(HarnessWorkspaceRevision)) == 0
    status = await client.get(f"/api/harness/uploads/{result['upload_id']}", headers=headers)
    assert status.status_code == 200, status.text
    assert status.json()["data"] == {k: result[k] for k in status.json()["data"]}
    assert status.json()["data"]["state"] == "registered"


async def test_same_command_and_manifest_returns_same_upload_new_command_gets_new_staging(
    client, nodes, sessionmaker,
):
    headers = await login(client)
    body = register_body(nodes["own"])
    first = await post(client, headers, body)
    second = await post(client, headers, body)
    assert first.status_code == 201 and second.status_code in (200, 201), second.text
    assert second.json()["replayed"] is True
    assert second.json()["result"] == first.json()["result"]
    assert await count(sessionmaker) == 1
    # Same manifest under a new command_id is a separate upload with its own staging.
    other = register_body(nodes["own"], command_id=uuid.uuid4())
    third = await post(client, headers, other)
    assert third.status_code == 201, third.text
    assert third.json()["result"]["upload_id"] != first.json()["result"]["upload_id"]
    assert third.json()["result"]["staging_id"] != first.json()["result"]["staging_id"]
    assert await count(sessionmaker) == 2


async def test_conflicting_manifest_under_the_same_command_is_409_and_creates_nothing(
    client, nodes, sessionmaker,
):
    headers = await login(client)
    body = register_body(nodes["own"])
    assert (await post(client, headers, body)).status_code == 201
    changed = register_body(nodes["own"], manifest_entries(3), command_id=body["command_id"])
    conflict = await post(client, headers, changed)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "idempotency_conflict"
    assert await count(sessionmaker) == 1


async def test_concurrent_same_command_register_makes_exactly_one_upload(client, nodes, sessionmaker):
    headers = await login(client)
    body = register_body(nodes["own"])
    responses = await asyncio.gather(*[post(client, headers, body) for _ in range(6)])
    assert all(r.status_code in (200, 201) for r in responses), [r.text for r in responses]
    assert len({r.json()["result"]["upload_id"] for r in responses}) == 1
    assert sum(1 for r in responses if not r.json()["replayed"]) == 1
    assert await count(sessionmaker) == 1
    async with transaction(sessionmaker) as session:
        assert await session.scalar(
            select(func.count()).select_from(CommandReceipt).where(CommandReceipt.command_kind == "harness.upload.register")
        ) == 1


@pytest.mark.parametrize("kind", ["foreign", "unowned", "missing"])
async def test_foreign_null_owner_and_unknown_nodes_are_not_found_with_no_rows(client, nodes, sessionmaker, kind):
    headers = await login(client)
    response = await post(client, headers, register_body(nodes[kind] if kind in nodes else uuid.uuid4()))
    assert response.status_code == 404, response.text
    error = response.json()["error"]
    assert error["code"] == "not_found"
    # Correlation UUIDs may contain "a2-"; inspect only semantic error fields.
    assert error.get("details") in (None, {})
    assert not any(f"a2-{name}" in error.get("message", "") for name in nodes)
    assert await count(sessionmaker) == 0


@pytest.mark.parametrize("kind", ["disabled", "unpinned"])
async def test_unusable_node_is_state_conflict_and_the_insert_is_rolled_back(client, nodes, sessionmaker, kind):
    headers = await login(client)
    response = await post(client, headers, register_body(nodes[kind]))
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "state_conflict"
    assert await count(sessionmaker) == 0


@pytest.mark.parametrize("code", [ErrorCode.state_conflict, ErrorCode.dependency_unavailable])
async def test_failure_after_the_insert_rolls_the_upload_row_back(client, nodes, sessionmaker, monkeypatch, code):
    """The INSERT really ran (seen by the hook), then the handler failed: no upload row may survive."""
    seen = []

    def fail_after_insert(row):
        seen.append((row.state, row.manifest_sha256))
        raise SwarmError(code)

    monkeypatch.setattr(workspace_revisions, "status_view", fail_after_insert)
    headers = await login(client)
    body = register_body(nodes["own"])
    response = await post(client, headers, body)
    assert len(seen) == 1 and seen[0][0] == "registered", seen
    assert response.json()["error"]["code"] == code.value, response.text
    assert await count(sessionmaker) == 0
    assert await count(sessionmaker, HarnessWorkspaceRevision) == 0
    async with transaction(sessionmaker) as session:
        receipts = await session.scalar(
            select(func.count()).select_from(CommandReceipt).where(
                CommandReceipt.command_kind == "harness.upload.register"
            )
        )
    # A stored rejection keeps its receipt (standard C0); an unstored failure leaves none.
    assert receipts == (1 if code is ErrorCode.state_conflict else 0)


@pytest.mark.parametrize(
    "mutate,codes",
    [
        (lambda p: p.update(manifest_sha256="0" * 64), {422}),
        (lambda p: p.update(files_count=99), {422}),
        (lambda p: p["manifest"][0].update(path="../escape"), {422}),
        (lambda p: p["manifest"][0].update(mode=0o4755), {422}),
        (lambda p: p["manifest"].append(dict(p["manifest"][0])), {422}),
    ],
)
async def test_malformed_or_inconsistent_manifests_are_rejected_without_rows(
    client, nodes, sessionmaker, mutate, codes,
):
    headers = await login(client)
    body = register_body(nodes["own"])
    mutate(body["payload"])
    response = await post(client, headers, body)
    assert response.status_code in codes, response.text
    assert await count(sessionmaker) == 0


@pytest.mark.parametrize("name", [".env", "config/credentials.json", "keys/id_ed25519", "deploy/prod.pem"])
async def test_secret_looking_names_reject_a_self_consistent_manifest_without_rows(
    client, nodes, sessionmaker, name,
):
    headers = await login(client)
    entries = [*manifest_entries(), {"path": name, "size": 1, "sha256": SHA, "mode": 0o600}]
    response = await post(client, headers, register_body(nodes["own"], entries))
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    assert await count(sessionmaker) == 0


async def test_large_manifest_beyond_the_ordinary_command_limit_is_accepted(client, nodes, sessionmaker):
    headers = await login(client)
    body = register_body(nodes["own"], manifest_entries(4000, prefix="a/very/long/directory/name/for/size"))
    assert len(str(body)) > 256 * 1024
    response = await post(client, headers, body)
    assert response.status_code == 201, response.text[:300]
    assert response.json()["result"]["files_count"] == 4000


@pytest.mark.parametrize("rejection", ["no-cookie", "missing-csrf", "wrong-csrf", "bad-origin"])
async def test_cookie_and_csrf_are_enforced_without_consuming_the_command(client, nodes, sessionmaker, rejection):
    headers = await login(client)
    client.cookies.clear()
    body = register_body(nodes["own"])
    sent = dict(headers)
    if rejection == "no-cookie":
        sent = {}
    elif rejection == "missing-csrf":
        sent.pop("X-CSRF-Token")
    elif rejection == "wrong-csrf":
        sent["X-CSRF-Token"] = "0" * 64
    else:
        sent["Origin"] = "https://evil.example"
    refused = await post(client, sent, body)
    assert refused.status_code == (401 if rejection == "no-cookie" else 403), refused.text
    assert await count(sessionmaker) == 0
    accepted = await post(client, headers, body)
    assert accepted.status_code == 201, accepted.text
    assert await count(sessionmaker) == 1


async def test_status_is_owner_scoped_and_read_does_not_need_csrf(client, nodes, owner_sessionmaker):
    headers = await login(client)
    foreign_upload = uuid.uuid4()
    entries = manifest_entries()
    async with transaction(owner_sessionmaker) as session:
        session.add(HarnessUploadOperation(
            upload_id=foreign_upload, owner_id=FOREIGN_OWNER, node_id=nodes["foreign"], command_id=uuid.uuid4(),
            staging_id="stg-" + "e" * 32, staging_locator="x", manifest=canonical_bytes(entries),
            manifest_sha256=manifest_digest(entries), files_count=2, total_bytes=3,
        ))
    cookie_only = {"Cookie": headers["Cookie"]}
    for upload in (foreign_upload, uuid.uuid4()):
        response = await client.get(f"/api/harness/uploads/{upload}", headers=cookie_only)
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "not_found"
    assert (await client.get(f"/api/harness/uploads/{foreign_upload}")).status_code in (401, 404)


async def test_stale_revision_is_reported_with_the_current_revision(client, nodes, sessionmaker):
    headers = await login(client)
    upload_id = uuid.UUID((await post(client, headers, register_body(nodes["own"]))).json()["result"]["upload_id"])
    async with transaction(sessionmaker) as session:
        row = await workspace_revisions.lock_upload_at_revision(
            session, owner_id=OWNER, upload_id=upload_id, expected_revision="1")
        assert row.state == "registered"
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as stale:
            await workspace_revisions.lock_upload_at_revision(
                session, owner_id=OWNER, upload_id=upload_id, expected_revision="2")
    assert stale.value.code is ErrorCode.stale_revision and stale.value.current_revision == "1"
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as foreign:
            await workspace_revisions.lock_upload_at_revision(
                session, owner_id=FOREIGN_OWNER, upload_id=upload_id, expected_revision="1")
    assert foreign.value.code is ErrorCode.not_found


async def _runtime_fails(sessionmaker, sql, **params):
    with pytest.raises(DBAPIError):
        async with transaction(sessionmaker) as session:
            await session.execute(text(sql), params)


async def test_database_refuses_verified_or_active_without_evidence_under_runtime_role(
    client, nodes, sessionmaker,
):
    headers = await login(client)
    upload_id = (await post(client, headers, register_body(nodes["own"]))).json()["result"]["upload_id"]
    for state in ("verified", "active"):
        await _runtime_fails(
            sessionmaker, "UPDATE harness_upload_operations SET state = :s WHERE upload_id = :u",
            s=state, u=uuid.UUID(upload_id))
    await _runtime_fails(
        sessionmaker, "UPDATE harness_upload_operations SET manifest_sha256 = :d WHERE upload_id = :u",
        d="0" * 64, u=uuid.UUID(upload_id))
    await _runtime_fails(
        sessionmaker, "UPDATE harness_upload_operations SET staging_id = :s WHERE upload_id = :u",
        s="stg-" + "f" * 32, u=uuid.UUID(upload_id))
    await _runtime_fails(
        sessionmaker, "UPDATE harness_upload_operations SET state = 'failed' WHERE upload_id = :u",
        u=uuid.UUID(upload_id))  # failed requires an error code
    await _runtime_fails(sessionmaker, "DELETE FROM harness_upload_operations WHERE upload_id = :u",
                         u=uuid.UUID(upload_id))
    await _runtime_fails(sessionmaker, "DELETE FROM harness_workspace_revisions")
    await _runtime_fails(sessionmaker, "UPDATE harness_workspace_revisions SET files_count = 1")
    async with transaction(sessionmaker) as session:
        await session.execute(
            text("UPDATE harness_upload_operations SET state = 'failed', error_code = 'verify_failed', "
                 "revision = revision + 1 WHERE upload_id = :u"), {"u": uuid.UUID(upload_id)})
    status = await client.get(f"/api/harness/uploads/{upload_id}", headers=headers)
    assert status.json()["data"]["state"] == "failed" and status.json()["data"]["revision"] == "2"
    assert status.json()["data"]["workspace_revision"] is None


async def test_published_revision_is_immutable_even_for_the_table_owner(client, nodes, owner_sessionmaker):
    headers = await login(client)
    body = register_body(nodes["own"])
    upload_id = uuid.UUID((await post(client, headers, body)).json()["result"]["upload_id"])
    digest = body["payload"]["manifest_sha256"]
    async with transaction(owner_sessionmaker) as session:
        upload = await session.get(HarnessUploadOperation, upload_id)
        session.add(HarnessWorkspaceRevision(
            revision_id=uuid.uuid4(), revision_ref="rev-a2-1", owner_id=OWNER, node_id=nodes["own"],
            upload_id=upload_id, verified_generation=1, staging_id=upload.staging_id, manifest=upload.manifest,
            manifest_sha256=digest, verified_manifest_sha256=digest, files_count=2, total_bytes=3,
            published_marker="marker", published_at=func.now(),
        ))
        await session.flush()
        await session.execute(text(
            "UPDATE harness_upload_operations SET state = 'active', frozen_generation = 1, frozen_at = now(), "
            "verified_generation = 1, verified_manifest_sha256 = manifest_sha256, verified_at = now(), "
            "published_marker = 'marker', published_at = now(), workspace_revision_ref = 'rev-a2-1', "
            "revision = revision + 1 WHERE upload_id = :u"), {"u": upload_id})
    status = await client.get(f"/api/harness/uploads/{upload_id}", headers=headers)
    assert status.json()["data"]["state"] == "active"
    assert status.json()["data"]["workspace_revision"] == "rev-a2-1"
    for sql in ("UPDATE harness_workspace_revisions SET files_count = 9",
                "DELETE FROM harness_workspace_revisions"):
        with pytest.raises(DBAPIError):
            async with transaction(owner_sessionmaker) as session:
                await session.execute(text(sql))
    # Revision ref points at a published row: the registered upload cannot reuse another's ref.
    with pytest.raises(DBAPIError):
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("DELETE FROM harness_upload_operations WHERE upload_id = :u"), {"u": upload_id})


async def test_task_params_revision_reference_is_indexed_for_cleanup(owner_engine):
    async with owner_engine.connect() as conn:
        definition = (await conn.execute(text(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_tasks_harness_workspace_revision'"))).scalar_one()
    assert "workspace_revision" in definition and "harness_v1" in definition


def _alembic(dsn, *args):
    env = {**os.environ, "SWARMDECK_MIGRATION_DSN": dsn}
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "-x", f"role={MIGRATOR}", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, check=False,
    )


def test_upgrade_0081_to_0082_on_a_private_database_and_guarded_downgrade(pg_admin):
    parts, admin = pg_admin
    name = f"{_PREFIX}mig_{int(time.time())}_{os.getpid()}_{secrets.token_hex(3)}"
    admin.execute(f'CREATE DATABASE "{name}"')
    db = PgDb(name, parts)
    try:
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            conn.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
        upgraded = _alembic(db.sync_conninfo, "upgrade", "0081")
        assert upgraded.returncode == 0, upgraded.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert conn.execute("SELECT to_regclass('harness_upload_operations')").fetchone()[0] is None
        step = _alembic(db.sync_conninfo, "upgrade", "0082")
        assert step.returncode == 0, step.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == WORKSPACE_REVISIONS_REVISION
            runtime = {
                table: {p for p in ("SELECT", "INSERT", "UPDATE", "DELETE")
                        if conn.execute("SELECT has_table_privilege('swarmdeck_runtime', %s::text, %s::text)", (table, p)).fetchone()[0]}
                for table in ("harness_upload_operations", "harness_workspace_revisions")
            }
            assert runtime == {"harness_upload_operations": {"SELECT", "INSERT", "UPDATE"},
                               "harness_workspace_revisions": {"SELECT", "INSERT"}}
            node = uuid.uuid4()
            conn.execute("INSERT INTO roy_nodes (node_id, name, token_hash, owner_id) VALUES (%s, 'mig-node', 'h', %s)",
                         (node, OWNER))
        # Empty tables: downgrade works and upgrade is repeatable.
        down = _alembic(db.sync_conninfo, "downgrade", "0081")
        assert down.returncode == 0, down.stderr[-2000:]
        again = _alembic(db.sync_conninfo, "upgrade", "0082")
        assert again.returncode == 0, again.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO harness_upload_operations (upload_id, owner_id, node_id, command_id, staging_id, "
                "staging_locator, manifest, manifest_sha256, files_count, total_bytes) "
                "VALUES (%s, %s, %s, %s, %s, 'x', %s, %s, 0, 0)",
                (uuid.uuid4(), OWNER, node, uuid.uuid4(), "stg-" + "d" * 32, b"[]", hashlib.sha256(b"[]").hexdigest()),
            )
        refused = _alembic(db.sync_conninfo, "downgrade", "0081")
        assert refused.returncode != 0
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == WORKSPACE_REVISIONS_REVISION
            assert conn.execute("SELECT count(*) FROM harness_upload_operations").fetchone()[0] == 1
    finally:
        _drop(admin, name)
