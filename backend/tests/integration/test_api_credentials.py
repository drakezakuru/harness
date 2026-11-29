from __future__ import annotations

import os
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import FixedContextAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.crypto import CryptoConfigurationError, CryptoKeyRing
from swarmdeck.core.models.credentials import CredentialIngestionReceiptRow, CredentialRow
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode


@pytest.fixture
async def credential_client(sessionmaker):
    master_key, hmac_key = os.urandom(32), os.urandom(32)
    while master_key == hmac_key:
        hmac_key = os.urandom(32)
    app = create_app(
        sessionmaker,
        FixedOwnerAuthenticator(uuid.UUID(int=1)),
        credential_keys=CryptoKeyRing({1: master_key}, 1),
        credential_hmac_key=hmac_key,
    )
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    yield client
    await client.aclose()


POLICY_ID = uuid.UUID(int=0xB0D1)  # ключ и его источник должны быть под одной политикой адреса


def _payload(secret: str, command_id: uuid.UUID | None = None) -> dict[str, object]:
    return {
        "schema_version": "0.2",
        "command_id": str(command_id or uuid.uuid4()),
        "expected_revision": None,
        "provider": "provider",
        "kind": "api_key",
        "zone": "owner",
        "endpoint_policy_id": str(POLICY_ID),
        "secret": secret,
        "label": "synthetic-key",
    }


async def test_http_ingestion_is_redacted_idempotent_and_no_store(
    credential_client, sessionmaker
) -> None:
    secret = "synthetic-" + os.urandom(32).hex()
    payload = _payload(secret)
    first = await credential_client.post("/api/credentials", json=payload)
    assert first.status_code == 201
    assert first.headers["cache-control"] == "no-store"
    assert secret not in first.text
    assert first.json()["data"]["mask"] == secret[-4:]
    assert "secret_hmac" not in first.text and "secret_ciphertext" not in first.text

    replay = await credential_client.post("/api/credentials", json=payload)
    assert replay.status_code == 201
    assert replay.json()["data"]["credential_id"] == first.json()["data"]["credential_id"]
    assert secret not in replay.text

    async with sessionmaker.begin() as session:
        credential_id = uuid.UUID(first.json()["data"]["credential_id"])
        stored = await session.get(CredentialRow, credential_id)
        receipt = await session.get(
            CredentialIngestionReceiptRow, uuid.UUID(payload["command_id"])
        )
        assert stored is not None and stored.secret_ciphertext != secret.encode()
        assert receipt is not None and secret.encode() not in receipt.request_hmac
        assert await session.scalar(select(func.count()).select_from(CredentialRow)) == 1
        assert await session.scalar(
            select(func.count()).select_from(CredentialIngestionReceiptRow)
        ) == 1


async def test_http_rejects_oversized_secret_and_body_without_echo(
    credential_client, sessionmaker
) -> None:
    secret = "s" * (16 * 1024 + 1)
    response = await credential_client.post("/api/credentials", json=_payload(secret))
    assert response.status_code == 413
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"]["code"] == ErrorCode.payload_too_large.value
    assert secret not in response.text

    body = _payload("synthetic").copy()
    body["filler"] = "x" * (32 * 1024)
    oversized = await credential_client.post("/api/credentials", json=body)
    assert oversized.status_code == 413
    assert oversized.headers["cache-control"] == "no-store"


async def test_http_owner_patch_delete_preserve_snapshot_no_store(credential_client, sessionmaker) -> None:
    secret = "synthetic-" + os.urandom(32).hex()
    created = await credential_client.post("/api/credentials", json=_payload(secret))
    credential_id = created.json()["data"]["credential_id"]
    patched = await credential_client.patch(
        f"/api/credentials/{credential_id}",
        json={
            "schema_version": "0.2",
            "expected_revision": "1",
            "manual_enabled": True,
        },
    )
    assert patched.status_code == 200
    assert patched.headers["cache-control"] == "no-store"
    assert patched.json()["data"]["manual_enabled"] is True

    deleted = await credential_client.request(
        "DELETE",
        f"/api/credentials/{credential_id}/secret",
        json={"schema_version": "0.2", "expected_revision": "2"},
    )
    assert deleted.status_code == 200
    assert deleted.headers["cache-control"] == "no-store"
    assert deleted.json()["data"]["mask"] == secret[-4:]
    assert secret not in deleted.text
    async with sessionmaker.begin() as session:
        row = await session.get(CredentialRow, uuid.UUID(credential_id))
        assert row is not None and row.secret_ciphertext is None


async def test_http_denies_non_owner_and_keeps_no_store_header(
    sessionmaker,
) -> None:
    principal = AuthContext(
        principal_id=uuid.uuid4(),
        principal_kind=PrincipalKind.run,
        task_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
    )
    app = create_app(sessionmaker, FixedContextAuthenticator(principal))
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    try:
        secret = "synthetic-" + os.urandom(24).hex()
        response = await client.post("/api/credentials", json=_payload(secret))
        assert response.status_code == 403
        assert response.headers["cache-control"] == "no-store"
        assert secret not in response.text
    finally:
        await client.aclose()


def test_app_rejects_shared_encryption_and_hmac_key(sessionmaker) -> None:
    key = os.urandom(32)
    with pytest.raises(CryptoConfigurationError):
        create_app(
            sessionmaker,
            FixedOwnerAuthenticator(uuid.UUID(int=1)),
            credential_keys=CryptoKeyRing({1: key}, 1),
            credential_hmac_key=key,
        )


async def test_owner_lists_keys_and_sources_without_secrets(credential_client, sessionmaker) -> None:
    from swarmdeck.services.sources import create_source

    secrets = ["synthetic-" + os.urandom(24).hex() for _ in range(2)]
    ids = []
    for secret in secrets:
        created = await credential_client.post("/api/credentials", json=_payload(secret))
        assert created.status_code == 201
        ids.append(created.json()["data"]["credential_id"])
    async with sessionmaker.begin() as session:
        source = await create_source(
            session, credential_id=ids[0], kind="provider", base_url="https://gateway.example/v1",
            endpoint_policy_id=POLICY_ID, protocol="openai_chat", model_aliases=["alpha"],
            capabilities=["llm.free"], actor_id=str(uuid.uuid4()), owner_authorized=True,
        )

    listed = await credential_client.get("/api/credentials")
    assert listed.status_code == 200 and listed.headers["cache-control"] == "no-store"
    items = {item["credential_id"]: item for item in listed.json()["data"]["items"]}
    assert set(items) == set(ids) and items[ids[0]]["source_ids"] == [source.source_id] and items[ids[1]]["source_ids"] == []
    assert all(secret not in listed.text for secret in secrets)
    assert "ciphertext" not in listed.text and "hmac" not in listed.text

    sources = await credential_client.get("/api/sources")
    assert sources.status_code == 200 and [s["source_id"] for s in sources.json()["data"]["items"]] == [source.source_id]
    assert sources.json()["data"]["items"][0]["breaker"] == "closed"


async def test_listing_keys_is_owner_only(sessionmaker) -> None:
    principal = AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.run, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(sessionmaker, FixedContextAuthenticator(principal))), base_url="http://test")
    try:
        for path in ("/api/credentials", "/api/sources"):
            assert (await client.get(path)).status_code == 403
    finally:
        await client.aclose()
