"""a14-servers: секреты по узлу и изоляция зон/узлов."""

from __future__ import annotations

import hashlib
import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.services import roy_node_secrets as secrets

KEYS = CryptoKeyRing({1: b"k" * 32}, 1)
NODE_A = uuid.uuid4()
NODE_B = uuid.uuid4()
TOKEN_A = "a" * 64
TOKEN_B = "b" * 64
SECRET_VALUE = "sk-live-0123456789abcdef"

DDL = """
CREATE TABLE IF NOT EXISTS roy_node_secrets (
    secret_id        uuid PRIMARY KEY,
    node_id          uuid NOT NULL REFERENCES roy_nodes(node_id) ON DELETE CASCADE,
    zone             text NOT NULL,
    name             text NOT NULL,
    ciphertext       bytea NOT NULL,
    nonce            bytea NOT NULL,
    key_version      integer NOT NULL,
    crypto_version   text NOT NULL,
    secret_version   bigint NOT NULL,
    mask             text NOT NULL DEFAULT '',
    revision         bigint NOT NULL DEFAULT 1,
    created_by       uuid,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (node_id, name)
)
"""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def insert_node(conn, node_id: uuid.UUID, name: str, roles: list[str], token: str) -> None:
    await conn.execute(
        text(
            "INSERT INTO roy_nodes (node_id, name, host, api_base, roles, max_agents, enabled,"
            " token_hash, approval_state) VALUES (:node_id, :name, :name, '', :roles, 3, true,"
            " :token_hash, 'active')"
        ),
        {"node_id": node_id, "name": name, "roles": roles, "token_hash": token_hash(token)},
    )


@pytest.fixture
async def secrets_ready(owner_engine):
    async with owner_engine.begin() as conn:
        await conn.execute(text(DDL))
        await conn.execute(text("GRANT SELECT, INSERT, UPDATE, DELETE ON roy_node_secrets TO swarmdeck_runtime"))
        await insert_node(conn, NODE_A, "chi1", ["swarmdeck", "site"], TOKEN_A)
        await insert_node(conn, NODE_B, "lon1", ["site"], TOKEN_B)


def test_mask_and_scope_rules():
    assert secrets.mask_value("short") == ""
    assert secrets.mask_value(SECRET_VALUE) == "cdef"
    owner = secrets.SecretScope()
    agent = secrets.SecretScope(actor_node_id=NODE_A, zones=("swarmdeck",))
    assert owner.allows(node_id=NODE_B, zone="site") is True
    assert agent.allows(node_id=NODE_A, zone="swarmdeck") is True
    assert agent.allows(node_id=NODE_B, zone="site") is False
    assert agent.allows(node_id=NODE_A, zone="owner") is False


@pytest.mark.pg
async def test_secret_store_roundtrip_and_agent_isolation(secrets_ready, sessionmaker):
    owner_scope = secrets.SecretScope()
    async with sessionmaker() as session:
        async with session.begin():
            meta = await secrets.put_node_secret(
                session,
                node_id=NODE_A,
                zone="swarmdeck",
                name="api_key",
                value=SECRET_VALUE,
                keys=KEYS,
                actor_id=uuid.uuid4(),
            )
    assert meta["mask"] == "cdef" and meta["revision"] == 1
    assert "ciphertext" not in str(meta) and SECRET_VALUE not in str(meta)

    async with sessionmaker() as session:
        async with session.begin():
            items = await secrets.list_node_secrets(session, node_id=NODE_A, scope=owner_scope)
            read = await secrets.read_node_secret(
                session, name="api_key", node_id=NODE_A, zone="swarmdeck", keys=KEYS, scope=owner_scope
            )
    assert [item["name"] for item in items] == ["api_key"]
    assert read["value"] == SECRET_VALUE

    agent_a = secrets.SecretScope(actor_node_id=NODE_A, zones=("swarmdeck",))
    agent_b = secrets.SecretScope(actor_node_id=NODE_B, zones=("site",))
    async with sessionmaker() as session:
        async with session.begin():
            own = await secrets.list_node_secrets(session, scope=agent_a)
            own_value = await secrets.read_node_secret(
                session, name="api_key", zone="swarmdeck", keys=KEYS, scope=agent_a
            )
    assert [item["name"] for item in own] == ["api_key"]
    assert own_value["value"] == SECRET_VALUE

    async with sessionmaker() as session:
        async with session.begin():
            assert await secrets.list_node_secrets(session, scope=agent_b) == []
            with pytest.raises(secrets.SecretError):
                await secrets.read_node_secret(
                    session, name="api_key", node_id=NODE_B, zone="site", keys=KEYS, scope=agent_b
                )
            with pytest.raises(secrets.SecretError):
                await secrets.read_node_secret(
                    session, name="api_key", node_id=NODE_A, zone="site", keys=KEYS, scope=agent_a
                )


@pytest.mark.pg
async def test_secret_update_rotates_revision_and_zone_must_belong(secrets_ready, sessionmaker):
    async with sessionmaker() as session:
        async with session.begin():
            await secrets.put_node_secret(
                session, node_id=NODE_A, zone="swarmdeck", name="api_key", value=SECRET_VALUE, keys=KEYS
            )
            updated = await secrets.put_node_secret(
                session,
                node_id=NODE_A,
                zone="swarmdeck",
                name="api_key",
                value=SECRET_VALUE + "-new",
                keys=KEYS,
            )
    assert updated["revision"] == 2
    async with sessionmaker() as session:
        async with session.begin():
            with pytest.raises(secrets.SecretError):
                await secrets.put_node_secret(
                    session, node_id=NODE_A, zone="owner", name="bad", value=SECRET_VALUE, keys=KEYS
                )
            deleted = await secrets.delete_node_secret(session, node_id=NODE_A, name="api_key")
    assert deleted["name"] == "api_key"


@pytest.mark.pg
async def test_agent_api_returns_only_own_node_secret(secrets_ready, sessionmaker):
    owner = uuid.uuid4()
    app = create_app(
        sessionmaker,
        FixedOwnerAuthenticator(owner),
        credential_keys=KEYS,
        credential_hmac_key=b"h" * 32,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        created = await client.put(
            f"/api/roy/nodes/{NODE_A}/secrets/api_key",
            json={"zone": "swarmdeck", "value": SECRET_VALUE},
        )
        assert created.status_code == 200, created.text
        assert SECRET_VALUE not in created.text

        own = await client.get(
            "/api/roy/node-secrets", headers={"Authorization": f"Bearer {TOKEN_A}"}
        )
        assert own.status_code == 200, own.text
        assert [item["name"] for item in own.json()["items"]] == ["api_key"]

        foreign = await client.get(
            "/api/roy/node-secrets", headers={"Authorization": f"Bearer {TOKEN_B}"}
        )
        assert foreign.status_code == 200 and foreign.json()["items"] == []

        foreign_value = await client.get(
            "/api/roy/node-secrets/api_key?zone=swarmdeck",
            headers={"Authorization": f"Bearer {TOKEN_B}"},
        )
        assert foreign_value.status_code == 422
        assert SECRET_VALUE not in foreign_value.text