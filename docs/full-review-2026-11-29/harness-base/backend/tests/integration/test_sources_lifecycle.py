from __future__ import annotations

import os
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.services.credentials import ingest_credential
from swarmdeck.services.sources import (
    create_source,
    set_source_manual_enabled,
    update_source_health,
    update_source_prices,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError


def _material() -> tuple[CryptoKeyRing, bytes]:
    master, hmac_key = os.urandom(32), os.urandom(32)
    while master == hmac_key:
        hmac_key = os.urandom(32)
    return CryptoKeyRing({1: master}, 1), hmac_key


async def _credential(session):
    keys, hmac_key = _material()
    return await ingest_credential(
        session,
        provider="provider",
        kind="api_key",
        label="source-fixture",
        secret="synthetic-" + os.urandom(24).hex(),
        master_keys=keys,
        hmac_key=hmac_key,
        actor_id=str(uuid.uuid4()),
        owner_authorized=True,
    )


async def _create(session, credential_id: str):
    return await create_source(
        session,
        credential_id=credential_id,
        kind="provider",
        base_url="https://gateway.example/v1",
        endpoint_policy_id=uuid.uuid4(),
        protocol="openai_chat",
        model_aliases=["alpha", "beta"],
        capabilities=["llm.free", "tools.fetch"],
        actor_id=str(uuid.uuid4()),
        owner_authorized=True,
    )


async def test_source_stores_typed_config_and_unknown_prices_as_null(sessionmaker) -> None:
    async with sessionmaker.begin() as session:
        credential = await _credential(session)
        source = await _create(session, credential.credential_id)
        row = await session.get(SourceRow, uuid.UUID(source.source_id))
        assert row is not None
        assert row.credential_id == uuid.UUID(credential.credential_id)
        assert row.model_aliases == ["alpha", "beta"]
        assert row.capabilities == ["llm.free", "tools.fetch"]
        assert row.input_price_usd_per_million is None
        assert row.output_price_usd_per_million is None
        assert row.price_revision == 1
        assert source.technical_health == "unverified"
        assert source.manual_enabled is False


async def test_source_url_owner_gate_and_no_query_credentials(sessionmaker) -> None:
    async with sessionmaker.begin() as session:
        credential = await _credential(session)
        with pytest.raises(SwarmError) as forbidden:
            await create_source(
                session,
                credential_id=credential.credential_id,
                kind="provider",
                base_url="https://gateway.example/v1",
                endpoint_policy_id=uuid.uuid4(),
                protocol="openai_chat",
                model_aliases=[],
                capabilities=[],
                actor_id=str(uuid.uuid4()),
                owner_authorized=False,
            )
        assert forbidden.value.code == ErrorCode.forbidden
        with pytest.raises(SwarmError):
            await create_source(
                session,
                credential_id=credential.credential_id,
                kind="provider",
                base_url="https://gateway.example/v1?token=synthetic",
                endpoint_policy_id=uuid.uuid4(),
                protocol="openai_chat",
                model_aliases=[],
                capabilities=[],
                actor_id=str(uuid.uuid4()),
                owner_authorized=True,
            )
        assert await session.scalar(select(CredentialRow.credential_id)) == uuid.UUID(
            credential.credential_id
        )


async def test_source_manual_and_health_are_independent_and_price_revisioned(sessionmaker) -> None:
    async with sessionmaker.begin() as session:
        credential = await _credential(session)
        source = await _create(session, credential.credential_id)
        source = await set_source_manual_enabled(
            session, source.source_id, True, expected_revision=source.revision,
            actor_id=str(uuid.uuid4()), owner_authorized=True,
        )
        source = await update_source_health(
            session, source.source_id, "unsupported", expected_revision=source.revision,
            actor_id=str(uuid.uuid4()),
        )
        assert source.manual_enabled is True
        assert source.technical_health == "unverified"
        source = await update_source_prices(
            session,
            source.source_id,
            expected_revision=source.revision,
            actor_id=str(uuid.uuid4()),
            owner_authorized=True,
            input_price_usd_per_million=Decimal("0.250000000000"),
            output_price_usd_per_million=None,
        )
        row = await session.get(SourceRow, uuid.UUID(source.source_id))
        assert row is not None
        assert row.input_price_usd_per_million == Decimal("0.250000000000")
        assert row.output_price_usd_per_million is None
        assert row.price_revision == 2
        assert row.manual_enabled is True
