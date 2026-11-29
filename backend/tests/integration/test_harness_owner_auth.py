"""Harness node profile through real cookie owner auth and migrated PostgreSQL.

No authenticator, profile query or transaction is replaced. Seed data uses the
shared PG fixtures; HTTP requests run with the production runtime DB role.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, update

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.official_domains import OfficialDomainRow
from swarmdeck.core.models.owner_auth import OwnerSessionRow
from swarmdeck.core.models.roy_control import RoyNode, RoyNodeMetrics
from swarmdeck.services.owner_sessions import OwnerSessions, hash_token

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=8101)
FOREIGN_OWNER = uuid.UUID(int=8102)
PASSWORD = "synthetic-eauth-owner-password"
AT = datetime(2026, 10, 22, 12, 30, tzinfo=UTC)
FINGERPRINT = "SHA256:" + "a" * 43
METRIC_FIELDS = {
    "load1", "load5", "ram_free_mb", "ram_total_mb", "disk_free_gb",
    "agents_running", "agents_max", "measured_at",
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
        transport=httpx.ASGITransport(app=app, client=("203.0.113.81", 1)),
        base_url="https://test",
    ) as client:
        yield client


@pytest.fixture
async def nodes(owner_sessionmaker):
    ids = {name: uuid.uuid4() for name in ("own", "foreign", "unowned", "missing")}
    async with transaction(owner_sessionmaker) as session:
        for name, owner in (("own", OWNER), ("foreign", FOREIGN_OWNER), ("unowned", None)):
            session.add(RoyNode(
                node_id=ids[name], name=f"eauth-{name}", owner_id=owner,
                host="203.0.113.10", api_base="http://127.0.0.1:8000",
                roles=["swarmdeck"], max_agents=2, token_hash="synthetic-node-hash",
                ssh_port=2222, ssh_user="worker", ssh_fingerprint=FINGERPRINT,
                last_seen_at=AT,
            ))
    return ids


async def login(client):
    response = await client.post("/api/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200, response.text
    assert response.cookies.get("swarm_session")
    return response


def credentials(response):
    return {
        "Cookie": f"swarm_session={response.cookies['swarm_session']}",
        "X-CSRF-Token": response.json()["csrf_token"],
    }


def command(domain="eauth.example"):
    return {
        "schema_version": "0.2", "command_id": str(uuid.uuid4()),
        "expected_revision": None, "payload": {"domain": domain},
    }


async def domains_in_db(sessionmaker):
    async with transaction(sessionmaker) as session:
        return list((await session.scalars(select(OfficialDomainRow.domain).order_by(OfficialDomainRow.domain))).all())


async def profile(client, node_id, **kwargs):
    return await client.get(f"/api/roy/nodes/{node_id}", **kwargs)


@pytest.mark.parametrize("bearer", [False, True], ids=["missing-cookie", "bearer-only"])
async def test_profile_requires_cookie_even_when_bearer_is_a_real_session(client, nodes, bearer):
    issued = await login(client)
    client.cookies.clear()
    headers = {"Authorization": f"Bearer {issued.cookies['swarm_session']}"} if bearer else {}
    response = await profile(client, nodes["own"], headers=headers)
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "unauthenticated"


async def test_login_cookie_reads_own_profile_with_real_unknown_metrics(client, nodes):
    await login(client)
    response = await profile(client, nodes["own"])
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"schema_version", "node"}
    assert body["schema_version"] == "0.2"
    node = body["node"]
    assert node["node_id"] == str(nodes["own"])
    assert node["owner_id"] == str(OWNER)
    assert node["name"] == "eauth-own"
    assert node["host"] == "203.0.113.10"
    assert node["ssh_port"] == 2222 and node["ssh_user"] == "worker"
    assert node["fingerprint"] == FINGERPRINT
    assert node["last_seen_at"] == AT.isoformat()
    assert node["metrics"] == dict.fromkeys(METRIC_FIELDS)
    assert node["key_mask"] == "" and not node["has_key"] and not node["has_token"]


@pytest.mark.parametrize("kind", ["foreign", "missing", "unowned"])
async def test_profile_hides_non_owned_nodes_despite_owner_query_parameter(client, nodes, kind):
    await login(client)
    response = await profile(client, nodes[kind], params={"owner_id": str(FOREIGN_OWNER)})
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
    assert str(nodes[kind]) not in response.text
    assert "eauth-" not in response.text


@pytest.mark.parametrize("metric_owner", [OWNER, None], ids=["owned-metric", "legacy-null-owner"])
async def test_profile_orders_real_metrics_by_timestamp_then_id_and_excludes_foreign_owner(
    client, nodes, owner_sessionmaker, metric_owner,
):
    async with transaction(owner_sessionmaker) as session:
        # Equal timestamps: later ID wins. A still later ID with an older
        # timestamp must not win. Foreign-owner data is newer than all of them.
        for at, owner, load in (
            (AT, metric_owner, 1.0), (AT, metric_owner, 2.5),
            (AT - timedelta(minutes=1), metric_owner, 9.0),
            (AT + timedelta(minutes=1), FOREIGN_OWNER, 99.0),
        ):
            session.add(RoyNodeMetrics(
                node_id=nodes["own"], at=at, owner_id=owner,
                load1=load, load5=0.75, ram_free_mb=4096, ram_total_mb=8192,
                disk_free_gb=25.5, agents_running=1, agents_max=2,
            ))
            await session.flush()
    await login(client)
    response = await profile(client, nodes["own"])
    assert response.status_code == 200, response.text
    assert response.json()["node"]["metrics"] == {
        "load1": 2.5, "load5": 0.75, "ram_free_mb": 4096,
        "ram_total_mb": 8192, "disk_free_gb": 25.5,
        "agents_running": 1, "agents_max": 2, "measured_at": AT.isoformat(),
    }


async def test_profile_with_only_foreign_metrics_returns_null_observations(client, nodes, owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        session.add(RoyNodeMetrics(node_id=nodes["own"], owner_id=FOREIGN_OWNER, at=AT, load1=99))
    await login(client)
    response = await profile(client, nodes["own"])
    assert response.status_code == 200, response.text
    assert response.json()["node"]["metrics"] == dict.fromkeys(METRIC_FIELDS)


@pytest.mark.parametrize("rejection", ["missing-csrf", "wrong-csrf", "bad-origin", "null-origin"])
async def test_existing_mutation_refuses_invalid_csrf_or_origin_without_side_effect(
    client, sessionmaker, rejection,
):
    issued = await login(client)
    headers = {"X-CSRF-Token": issued.json()["csrf_token"]}
    if rejection == "missing-csrf":
        headers.clear()
    elif rejection == "wrong-csrf":
        headers["X-CSRF-Token"] = "0" * 64
    else:
        headers["Origin"] = "null" if rejection == "null-origin" else "https://evil.example"
    body = command()
    assert await domains_in_db(sessionmaker) == []
    response = await client.post("/api/official-domains", json=body, headers=headers)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "forbidden"
    assert await domains_in_db(sessionmaker) == []
    # Same command ID succeeds after authentication is corrected: a refusal
    # neither mutates the domain nor consumes the command receipt.
    response = await client.post(
        "/api/official-domains", json=body,
        headers={"X-CSRF-Token": issued.json()["csrf_token"]},
    )
    assert response.status_code == 200, response.text
    assert await domains_in_db(sessionmaker) == ["eauth.example"]


async def test_two_real_sessions_have_distinct_csrf_and_cannot_exchange_it(client, sessionmaker):
    first = await login(client)
    second = await login(client)
    assert first.cookies["swarm_session"] != second.cookies["swarm_session"]
    assert first.json()["csrf_token"] != second.json()["csrf_token"]
    client.cookies.clear()
    for index, (own, other) in enumerate(((first, second), (second, first))):
        own_headers = credentials(own)
        session = await client.get("/api/auth/session", headers={"Cookie": own_headers["Cookie"]})
        assert session.status_code == 200, session.text
        assert session.json()["csrf_token"] == own.json()["csrf_token"]
        before = await domains_in_db(sessionmaker)
        body = command(f"session{index}.example")
        refused = await client.post(
            "/api/official-domains", json=body,
            headers={**own_headers, "X-CSRF-Token": other.json()["csrf_token"]},
        )
        assert refused.status_code == 403, refused.text
        assert await domains_in_db(sessionmaker) == before
        accepted = await client.post("/api/official-domains", json=body, headers=own_headers)
        assert accepted.status_code == 200, accepted.text
        assert await domains_in_db(sessionmaker) == sorted([*before, f"session{index}.example"])


@pytest.mark.parametrize("invalidation", ["expiry", "revoke", "logout", "logout-all", "password-change"])
async def test_invalidated_session_cannot_read_profile(
    client, nodes, owner_sessions, sessionmaker, invalidation,
):
    issued = await login(client)
    token = issued.cookies["swarm_session"]
    assert (await profile(client, nodes["own"])).status_code == 200
    if invalidation == "expiry":
        async with transaction(sessionmaker) as session:
            await session.execute(
                update(OwnerSessionRow).where(OwnerSessionRow.token_hash == hash_token(token))
                .values(expires_at=func.now() - timedelta(seconds=1))
            )
    elif invalidation == "revoke":
        await owner_sessions.logout(token)
    elif invalidation == "password-change":
        async with transaction(sessionmaker) as session:
            await owner_sessions.set_password(session, "synthetic-replacement-password")
    else:
        response = await client.post(f"/api/auth/{invalidation}", headers=credentials(issued))
        assert response.status_code == 204, response.text
    # Re-send the old cookie explicitly, even after logout cleared the jar.
    client.cookies.clear()
    response = await profile(client, nodes["own"], headers={"Cookie": credentials(issued)["Cookie"]})
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "unauthenticated"
