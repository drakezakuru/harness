"""A2 register/status: wire DTO, manifest policy, migration chain, grants and route wiring (no database)."""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqwidix.sync_transport import compute_manifest_digest
from sqwidix.workspace_manifest import canonical_bytes, register_payload
from pydantic import ValidationError

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.models import Base
from swarmdeck.core.models.harness_workspace import HarnessUploadOperation, HarnessWorkspaceRevision
from swarmdeck.db import grants
from swarmdeck.db.roles import RUNTIME
from swarmdeck.services import workspace_revisions
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.harness_workspace import (
    RegisterUploadPayload,
    TransportDescriptor,
    UploadStatus,
)
from tests.migration_chain import assert_links, linear_order, read, single_head

OWNER = uuid.UUID(int=8201)
NODE = uuid.UUID(int=8202)
VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"
H = hashlib.sha256(b"a").hexdigest()


def files():
    return [
        {"path": "src/b.py", "size": 5, "sha256": H, "mode": 0o644},
        {"path": "a.txt", "size": 2, "sha256": H, "mode": 0o755},
    ]


def payload(**override):
    value = register_payload(str(NODE), files())
    value.update(override)
    return value


def test_client_payload_is_accepted_and_stored_in_canonical_order():
    parsed = RegisterUploadPayload.model_validate(payload())
    assert [item.path for item in parsed.manifest] == ["a.txt", "src/b.py"]
    reversed_payload = payload(manifest=list(reversed(payload()["manifest"])))
    assert RegisterUploadPayload.model_validate(reversed_payload) == parsed


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(extra=1),
        lambda p: p.update(server_id="not-a-uuid"),
        lambda p: p.update(files_count="2"),
        lambda p: p["manifest"].append(dict(p["manifest"][0])),  # duplicate path
        lambda p: p["manifest"][0].update(path="../x"),
        lambda p: p["manifest"][0].update(mode=0o10000),
        lambda p: p["manifest"][0].update(size=True),
        lambda p: p["manifest"][0].update(sha256=H.upper()),
        lambda p: p["manifest"][0].pop("mode"),
        lambda p: p["manifest"][0].update(extra=1),
    ],
)
def test_malformed_manifest_is_rejected_by_the_dto(mutate):
    body = payload()
    mutate(body)
    with pytest.raises(ValidationError):
        RegisterUploadPayload.model_validate(body)


def test_server_digest_is_the_single_client_implementation(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"hello")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "b.txt").write_bytes(b"world!")
    (tmp_path / "d" / "b.txt").chmod(0o600)
    client_digest, _, total = compute_manifest_digest(tmp_path, ["d/b.txt", "a.txt"])
    from sqwidix.sync_transport import compute_manifest_entries

    entries = [entry.as_dict() for entry in compute_manifest_entries(tmp_path, ["a.txt", "d/b.txt"])]
    body = register_payload(str(NODE), entries)
    parsed = RegisterUploadPayload.model_validate(body)
    data, server_digest = workspace_revisions._checked_manifest(parsed)
    assert server_digest == client_digest == body["manifest_sha256"]
    assert data == canonical_bytes(entries)
    assert total == body["total_bytes"] == 11


@pytest.mark.parametrize(
    "override",
    [dict(manifest_sha256="0" * 64), dict(files_count=3), dict(total_bytes=8), dict(manifest_sha256=H.upper())],
)
def test_declared_digest_and_counters_must_match_the_server_computation(override):
    parsed = RegisterUploadPayload.model_validate(payload(**override))
    with pytest.raises(SwarmError) as raised:
        workspace_revisions._checked_manifest(parsed)
    assert raised.value.code in (ErrorCode.forbidden, ErrorCode.validation_error)


def test_secret_looking_file_names_reject_the_whole_manifest():
    for name in (".env", "config/credentials.json", "id_ed25519", "x/prod.pem"):
        entries = files() + [{"path": name, "size": 1, "sha256": H, "mode": 0o600}]
        parsed = RegisterUploadPayload.model_validate(register_payload(str(NODE), entries))
        with pytest.raises(SwarmError):
            workspace_revisions._checked_manifest(parsed)


def node(**override):
    value = dict(node_id=NODE, host="node-1.example.com", ssh_user="worker", ssh_port=2222,
                 ssh_fingerprint="SHA256:" + "a" * 43)
    value.update(override)
    return SimpleNamespace(**value)


def test_descriptor_is_pinned_and_has_no_secret_fields():
    staging = "stg-" + "b" * 32
    descriptor = workspace_revisions._descriptor(
        node(), owner_id=OWNER, staging_id=staging, locator=f"{OWNER}/{NODE}/{staging}"
    )
    assert isinstance(descriptor, TransportDescriptor)
    dumped = descriptor.model_dump()
    assert set(dumped) == {"version", "node_id", "host", "user", "port", "fingerprint", "staging_locator",
                           "staging_id", "credential_resolver"}
    assert dumped["fingerprint"].startswith("SHA256:")
    assert not any(word in str(dumped).lower() for word in ("private", "password", "token"))


@pytest.mark.parametrize("override", [dict(ssh_fingerprint=None), dict(ssh_fingerprint=""), dict(host=""),
                                      dict(ssh_user="Root user"), dict(ssh_port=0)])
def test_node_without_a_pinned_profile_gives_state_conflict(override):
    staging = "stg-" + "b" * 32
    with pytest.raises(SwarmError) as raised:
        workspace_revisions._descriptor(
            node(**override), owner_id=OWNER, staging_id=staging, locator=f"{OWNER}/{NODE}/{staging}"
        )
    assert raised.value.code is ErrorCode.state_conflict


def row(**override):
    value = dict(upload_id=uuid.uuid4(), revision=3, node_id=NODE, state="registered", staging_id="stg-" + "c" * 32,
                 manifest_sha256=H, verified_manifest_sha256=None, files_count=2, total_bytes=7,
                 workspace_revision_ref=None, error_code=None)
    value.update(override)
    return SimpleNamespace(**value)


def test_status_has_decimal_revision_and_never_claims_verified_or_active_from_register():
    view = workspace_revisions.status_view(row())
    assert isinstance(view, UploadStatus)
    dumped = view.model_dump(mode="json")
    assert dumped["revision"] == "3" and dumped["state"] == "registered"
    assert dumped["verified_manifest_sha256"] is None and dumped["workspace_revision"] is None
    # A revision ref on a non-active row is never exposed.
    assert workspace_revisions.status_view(row(workspace_revision_ref="rev-x")).workspace_revision is None
    assert workspace_revisions.status_view(row(state="active", workspace_revision_ref="rev-x")).workspace_revision == "rev-x"


def test_stale_revision_check_reports_the_current_revision(monkeypatch):
    locked = row(revision=4)
    monkeypatch.setattr(workspace_revisions, "get_upload", AsyncMock(return_value=locked))
    import asyncio

    with pytest.raises(SwarmError) as raised:
        asyncio.run(workspace_revisions.lock_upload_at_revision(
            object(), owner_id=OWNER, upload_id=locked.upload_id, expected_revision="3"))
    assert raised.value.code is ErrorCode.stale_revision and raised.value.current_revision == "4"


def test_models_are_registered_and_have_no_runtime_delete():
    assert {"harness_upload_operations", "harness_workspace_revisions"} <= set(Base.metadata.tables)
    tables = grants.tables(RUNTIME)
    assert tables["harness_upload_operations"] == frozenset({"INSERT", "SELECT", "UPDATE"})
    assert tables["harness_workspace_revisions"] == frozenset({"INSERT", "SELECT"})
    assert HarnessUploadOperation.__table__.c.owner_id.nullable is False
    assert HarnessWorkspaceRevision.__table__.c.owner_id.nullable is False


def test_registry_and_conductor_migrations_are_linear_intermediate_links():
    migrations = read()
    # Один корень, одна голова, каждый шаг — непосредственно предыдущая ревизия. Номер головы не фиксируем:
    # добавление новой миграции не должно ломать тест.
    assert single_head(migrations) == linear_order(migrations)[-1]
    assert_links(
        migrations,
        ("0082_harness_workspace_revisions.py", "0082", "0081"),
        ("0083_harness_results.py", "0083", "0082"),
        ("0084_harness_children.py", "0084", "0083"),
        ("0085_harness_control.py", "0085", "0084"),
        ("0086_harness_operations.py", "0086", "0085"),
        ("0087_registry_directives.py", "0087", "0086"),
        ("0088_conductor_commands.py", "0088", "0087"),
        ("0089_cost_enforcement.py", "0089", "0088"),
    )


def test_migration_sql_declares_the_required_state_machine_and_grants():
    text = (VERSIONS / "0082_harness_workspace_revisions.py").read_text(encoding="utf-8")
    for state in ("registered", "staging", "verifying", "verified", "active", "failed", "expired"):
        assert f"'{state}'" in text
    assert re.search(r"UNIQUE \(owner_id, command_id\)", text)
    assert "GRANT SELECT, INSERT ON harness_workspace_revisions TO swarmdeck_runtime" in text
    grant_lines = [line for line in text.splitlines() if line.startswith("GRANT")]
    assert len(grant_lines) == 2 and not any("DELETE" in line or "TRUNCATE" in line for line in grant_lines)


async def _app(auth_context):
    auth = SimpleNamespace(authenticate=AsyncMock(return_value=auth_context))
    return create_app(object(), auth), auth


async def test_routes_exist_once_and_non_owner_principals_are_forbidden():
    context = AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.service, owner_id=OWNER)
    app, _ = await _app(context)
    effective = [
        effective
        for route in app.routes
        for effective in (route.effective_route_contexts() if hasattr(route, "effective_route_contexts") else [route])
    ]
    pairs = [(r.path, m) for r in effective if hasattr(r, "methods") for m in r.methods
             if r.path.startswith("/api/harness/uploads")]
    assert sorted(pairs) == [
        ("/api/harness/uploads", "POST"), ("/api/harness/uploads/{upload_id}", "GET"),
        ("/api/harness/uploads/{upload_id}/activate", "POST"), ("/api/harness/uploads/{upload_id}/verify", "POST"),
    ]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for response in (
            await client.get(f"/api/harness/uploads/{uuid.uuid4()}"),
            await client.post("/api/harness/uploads", json={}),
        ):
            assert response.status_code == 403, response.text
            assert response.json()["error"]["code"] == "forbidden"
        # verify/activate exist since stage03 and are owner-only like register/status.
        for action in ("verify", "activate"):
            response = await client.post(f"/api/harness/uploads/{uuid.uuid4()}/{action}", json={})
            assert response.status_code == 403, response.text
            assert response.json()["error"]["code"] == "forbidden"
