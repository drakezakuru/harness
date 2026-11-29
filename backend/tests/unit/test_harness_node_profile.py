"""Owner profile contract with fake sessions; no PostgreSQL or real auth store."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes import roy_nodes as routes
from swarmdeck.api.routes.roy_control import NodeMetrics
from swarmdeck.services import roy_nodes
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

OWNER = uuid.UUID(int=71)
OTHER_OWNER = uuid.UUID(int=72)
NODE = uuid.UUID(int=73)
AT = datetime(2026, 10, 22, 12, 30, tzinfo=UTC)


def node_row(**changes):
    return {
        "node_id": NODE,
        "owner_id": OWNER,
        "name": "test-node",
        "host": "203.0.113.10",
        "api_base": "http://127.0.0.1:8000",
        "roles": ["swarmdeck"],
        "max_agents": 2,
        "enabled": True,
        "ssh_port": 2222,
        "ssh_user": "worker",
        "ssh_fingerprint": "SHA256:" + "a" * 43,
        "ssh_key_mask": "••••",
        "has_key": True,
        "has_token": True,
        "approval_state": "active",
        "added_by": OWNER,
        "created_at": AT,
        "updated_at": AT,
        "last_seen_at": AT,
        "load1": 1.25,
        "load5": 0.75,
        "ram_free_mb": 4096,
        "ram_total_mb": 8192,
        "disk_free_gb": 25.5,
        "agents_running": 1,
        "agents_max": 2,
        "measured_at": AT,
        **changes,
    }


class FakeSession:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    async def execute(self, statement, params):
        sql = " ".join(str(statement).split())
        self.calls.append((sql, params))
        # Check the actual helper's SQL, then emulate its owner-scoped predicate.
        assert "WHERE n.node_id = :node_id AND n.owner_id = :owner_id" in sql
        assert "AND (owner_id = :owner_id OR owner_id IS NULL)" in sql
        assert "ORDER BY at DESC, metric_id DESC LIMIT 1" in sql
        assert "SELECT *" not in sql
        for column in ("ssh_key_ciphertext", "node_token_ciphertext"):
            assert f"(n.{column} IS NOT NULL)" in sql
            assert sql.count(column) == 1
        row = next(
            (row for row in self.rows
             if row["node_id"] == params["node_id"] and row["owner_id"] == params["owner_id"]),
            None,
        )

        class Result:
            def mappings(self):
                return self

            def first(self):
                return row

        return Result()


@pytest.mark.asyncio
async def test_owner_profile_preserves_legacy_fields_and_observation_time():
    session = FakeSession([node_row()])
    profile = await roy_nodes.get_node_profile(session, str(NODE), owner_id=OWNER)
    legacy = roy_nodes.node_view({
        **node_row(), "ssh_key_ciphertext": b"synthetic-key", "node_token_ciphertext": b"synthetic-token",
    })
    assert {key: profile[key] for key in legacy} == legacy
    assert profile["last_seen_at"] == AT.isoformat()
    assert profile["metrics"] == {
        "load1": 1.25, "load5": 0.75,
        "ram_free_mb": 4096, "ram_total_mb": 8192,
        "disk_free_gb": 25.5, "agents_running": 1, "agents_max": 2,
        "measured_at": AT.isoformat(),
    }
    assert routes.NodeProfile.model_validate(profile).metrics == NodeMetrics(**profile["metrics"])
    assert session.calls[0][1] == {"node_id": NODE, "owner_id": OWNER}


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], [node_row(owner_id=OTHER_OWNER)], [node_row(owner_id=None)]])
async def test_missing_foreign_and_unowned_nodes_have_same_not_found(rows):
    with pytest.raises(SwarmError) as exc:
        await roy_nodes.get_node_profile(FakeSession(rows), NODE, owner_id=OWNER)
    assert exc.value.code is ErrorCode.not_found
    assert str(NODE) not in exc.value.message


@pytest.mark.asyncio
async def test_missing_owner_does_not_query():
    session = FakeSession([node_row()])
    with pytest.raises(SwarmError) as exc:
        await roy_nodes.get_node_profile(session, NODE, owner_id=None)
    assert exc.value.code is ErrorCode.forbidden
    assert not session.calls


@pytest.mark.asyncio
async def test_unknown_metrics_and_fingerprint_are_null_not_invented():
    metrics = {key: None for key in NodeMetrics.model_fields}
    session = FakeSession([node_row(
        **metrics, last_seen_at=None, ssh_fingerprint=None,
        has_key=False, has_token=False, ssh_key_mask="",
    )])
    profile = await roy_nodes.get_node_profile(session, NODE, owner_id=OWNER)
    assert profile["metrics"] == metrics
    assert profile["last_seen_at"] is None and profile["fingerprint"] is None
    assert profile["key_mask"] == "" and not profile["has_key"] and not profile["has_token"]
    routes.NodeProfile.model_validate(profile)


class StubAuthenticator:
    def __init__(self, context):
        self.context = context

    async def authenticate(self, request):
        if self.context is None:
            raise SwarmError(ErrorCode.unauthenticated)
        return self.context


def app_with_session(monkeypatch, session, context):
    @asynccontextmanager
    async def fake_transaction(factory):
        yield session

    monkeypatch.setattr(routes, "transaction", fake_transaction)
    return create_app(object(), StubAuthenticator(context))


def owner_context():
    return AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.owner, owner_id=OWNER)


@pytest.mark.asyncio
async def test_http_profile_envelope_and_export_route_are_available(monkeypatch):
    session = FakeSession([node_row()])
    app = app_with_session(monkeypatch, session, owner_context())

    async def fake_list(session):
        return [roy_nodes.node_view(node_row())]

    monkeypatch.setattr(roy_nodes, "list_nodes", fake_list)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/roy/nodes/{NODE}")
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert set(body) == {"schema_version", "node"}
        assert body["schema_version"] == "0.2"
        assert body["node"]["node_id"] == str(NODE)
        assert body["node"]["owner_id"] == str(OWNER)
        assert body["node"]["fingerprint"] == "SHA256:" + "a" * 43
        assert body["node"]["metrics"]["measured_at"] == AT.isoformat()
        routes.NodeProfileEnvelope.model_validate(body)
        exported = await client.get("/api/roy/nodes/export")
        assert exported.status_code == 200, exported.text
        assert exported.json()["schema_version"] == "0.1"
        assert exported.json()["items"][0]["name"] == "test-node"
    assert len(session.calls) == 1  # export did not enter the UUID profile handler


@pytest.mark.asyncio
@pytest.mark.parametrize("context,status,code", [
    (None, 401, "unauthenticated"),
    (AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.owner), 403, "forbidden"),
    (AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.run, owner_id=OWNER), 403, "forbidden"),
    (AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.service, owner_id=OWNER), 403, "forbidden"),
])
async def test_http_profile_requires_owner_before_read(monkeypatch, context, status, code):
    session = FakeSession([node_row()])
    app = app_with_session(monkeypatch, session, context)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/roy/nodes/{NODE}")
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert not session.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], [node_row(owner_id=OTHER_OWNER)], [node_row(owner_id=None)]])
async def test_http_owner_scope_uses_authenticated_owner(monkeypatch, rows):
    session = FakeSession(rows)
    app = app_with_session(monkeypatch, session, owner_context())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/roy/nodes/{NODE}", params={"owner_id": str(OTHER_OWNER)})
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
    assert session.calls[0][1]["owner_id"] == OWNER
