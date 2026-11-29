from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.models.credentials import (
    CredentialAuditRow,
    CredentialCheckRow,
    CredentialRow,
    SourceRow,
)
from swarmdeck.services.credentials import (
    CredentialReadContext,
    delete_credential_secret,
    expiration_warnings,
    get_credential,
    ingest_credential,
    read_secret_for_dispatch,
    record_check_result,
    set_manual_enabled,
)
from swarmdeck.services.sources import (
    create_source,
    set_source_manual_enabled,
    update_source_health,
)
from swarmdeck.testing.claims import make_claim_approval
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError


def _material() -> tuple[CryptoKeyRing, bytes]:
    master = os.urandom(32)
    hmac_key = os.urandom(32)
    while hmac_key == master:
        hmac_key = os.urandom(32)
    return CryptoKeyRing({1: master}, current_version=1), hmac_key


def _synthetic_secret() -> str:
    return "synthetic-" + os.urandom(32).hex()


async def _ingest(session, keys, hmac_key, value=None, *, expires_at=None, label="fixture") :
    return await ingest_credential(
        session,
        provider="provider",
        kind="api_key",
        label=label,
        secret=value or _synthetic_secret(),
        master_keys=keys,
        hmac_key=hmac_key,
        actor_id=str(uuid.uuid4()),
        expires_at=expires_at,
        owner_authorized=True,
    )


async def _source(session, credential_id: str):
    return await create_source(
        session,
        credential_id=credential_id,
        kind="provider",
        base_url="https://gateway.example/v1",
        endpoint_policy_id=uuid.uuid4(),
        protocol="openai_chat",
        model_aliases=["default"],
        capabilities=["llm.free"],
        actor_id=str(uuid.uuid4()),
        owner_authorized=True,
    )


async def _ready_for_task(session, keys, hmac_key, *, manual_enabled: bool = True, run_id=None):
    value = _synthetic_secret()
    credential = await _ingest(session, keys, hmac_key, value)
    credential = await record_check_result(
        session, credential.credential_id, "healthy", actor_id=str(uuid.uuid4()),
        expected_revision=credential.revision,
    )
    if manual_enabled:
        credential = await set_manual_enabled(
            session, credential.credential_id, True, expected_revision=credential.revision,
            actor_id=str(uuid.uuid4()),
            owner_authorized=True,
        )
    source = await _source(session, credential.credential_id)
    source = await update_source_health(
        session, source.source_id, "healthy", expected_revision=source.revision,
        actor_id=str(uuid.uuid4()),
    )
    source = await set_source_manual_enabled(
        session, source.source_id, True, expected_revision=source.revision,
        actor_id=str(uuid.uuid4()), owner_authorized=True,
    )
    context = CredentialReadContext(
        actor_id=str(uuid.uuid4()),
        caller_kind="gateway",
        source_id=uuid.UUID(source.source_id),
        endpoint_policy_id=uuid.UUID(source.endpoint_policy_id),
        credential_revision=int(credential.revision),
        secret_version=int(credential.secret_version),
        source_revision=int(source.revision),
        run_id=run_id or uuid.uuid4(),
    )
    return value, credential, source, context


async def test_ingestion_is_idempotent_and_database_contains_only_ciphertext(sessionmaker) -> None:
    keys, hmac_key = _material()
    secret = (_synthetic_secret())
    async with sessionmaker.begin() as session:
        first = await _ingest(session, keys, hmac_key, secret, label="First")
        repeated = await _ingest(session, keys, hmac_key, secret, label="ignored")

        assert first.credential_id == repeated.credential_id
        assert first.mask == secret[-4:]
        assert len(first.mask) <= 4
        row = (
            await session.execute(
                text("SELECT * FROM credentials WHERE credential_id = :credential_id"),
                {"credential_id": uuid.UUID(first.credential_id)},
            )
        ).mappings().one()
        assert row["secret_ciphertext"] != secret.encode()
        assert secret.encode() not in row["secret_ciphertext"]
        assert row["secret_hmac"] is not None
        assert row["zone"] == "owner" and row["health"] == "unverified"
        dump = await session.scalar(
            text("SELECT row_to_json(c)::text FROM credentials AS c WHERE credential_id = :id"),
            {"id": uuid.UUID(first.credential_id)},
        )
        assert secret not in dump
        audits = list(
            await session.scalars(
                select(CredentialAuditRow).where(
                    CredentialAuditRow.credential_id == uuid.UUID(first.credential_id)
                )
            )
        )
        assert len(audits) == 1
        assert secret not in repr(audits)
        assert await session.scalar(
            select(func.count()).select_from(CredentialRow).where(
                CredentialRow.zone == "owner", CredentialRow.provider == "provider"
            )
        ) == 1


async def test_manual_enabled_is_independent_from_health_and_unsupported_is_unverified(
    sessionmaker,
) -> None:
    keys, hmac_key = _material()
    async with sessionmaker.begin() as session:
        credential = await _ingest(session, keys, hmac_key)
        credential = await record_check_result(
            session, credential.credential_id, "dead", actor_id=str(uuid.uuid4()),
            expected_revision=credential.revision,
        )
        assert credential.technical_health == "dead"
        assert credential.manual_enabled is False
        credential = await record_check_result(
            session, credential.credential_id, "healthy", actor_id=str(uuid.uuid4()),
            expected_revision=credential.revision,
        )
        assert credential.technical_health == "healthy"
        assert credential.manual_enabled is False
        credential = await record_check_result(
            session, credential.credential_id, "unsupported", actor_id=str(uuid.uuid4()),
            expected_revision=credential.revision,
        )
        assert credential.technical_health == "unverified"
        assert credential.manual_enabled is False
        assert await session.scalar(
            select(func.count()).select_from(CredentialCheckRow).where(
                CredentialCheckRow.credential_id == uuid.UUID(credential.credential_id)
            )
        ) == 3


async def test_secret_read_requires_enabled_healthy_exact_source_and_writes_audit(sessionmaker) -> None:
    keys, hmac_key = _material()
    live = await start_run(sessionmaker, capabilities=("llm.free",))
    async with sessionmaker.begin() as session:
        secret, credential, source, context = await _ready_for_task(
            session, keys, hmac_key, manual_enabled=True, run_id=uuid.UUID(live.run_id)
        )
        returned = await read_secret_for_dispatch(
            session, credential.credential_id, "task", context, keys=keys
        )
        try:
            assert returned.reveal_bytes() == secret.encode()
            audits = list(
                await session.scalars(
                    select(CredentialAuditRow).where(
                        CredentialAuditRow.action == "secret_read",
                        CredentialAuditRow.credential_id == uuid.UUID(credential.credential_id),
                    )
                )
            )
            assert len(audits) == 1
            assert audits[0].purpose == "task"
            assert secret not in repr(audits[0])
        finally:
            returned.clear()

        stale = replace(context, source_revision=context.source_revision - 1)
        with pytest.raises(SwarmError) as caught:
            await read_secret_for_dispatch(
                session, credential.credential_id, "task", stale, keys=keys
            )
        assert caught.value.code == ErrorCode.stale_revision
        stale_secret = replace(context, secret_version=context.secret_version + 1)
        with pytest.raises(SwarmError) as stale_version:
            await read_secret_for_dispatch(
                session, credential.credential_id, "task", stale_secret, keys=keys
            )
        assert stale_version.value.code == ErrorCode.stale_revision
        agent = replace(context, caller_kind="agent")
        with pytest.raises(SwarmError) as untrusted:
            await read_secret_for_dispatch(
                session, credential.credential_id, "task", agent, keys=keys
            )
        assert untrusted.value.code == ErrorCode.forbidden
        assert source.manual_enabled is True


async def test_disabled_or_dead_credentials_cannot_be_dispatched(sessionmaker) -> None:
    keys, hmac_key = _material()
    live = await start_run(sessionmaker, capabilities=("llm.free",))  # иначе отказ был бы из-за run, а не из-за ключа
    async with sessionmaker.begin() as session:
        _, credential, _, context = await _ready_for_task(
            session, keys, hmac_key, manual_enabled=False, run_id=uuid.UUID(live.run_id)
        )
        with pytest.raises(SwarmError) as disabled:
            await read_secret_for_dispatch(
                session, credential.credential_id, "task", context, keys=keys
            )
        assert disabled.value.code == ErrorCode.forbidden

        credential = await set_manual_enabled(
            session, credential.credential_id, True, expected_revision=credential.revision,
            actor_id=str(uuid.uuid4()),
            owner_authorized=True,
        )
        credential = await record_check_result(
            session, credential.credential_id, "dead", actor_id=str(uuid.uuid4()),
            expected_revision=credential.revision,
        )
        current = replace(context, credential_revision=int(credential.revision))
        with pytest.raises(SwarmError) as dead:
            await read_secret_for_dispatch(
                session, credential.credential_id, "task", current, keys=keys
            )
        assert dead.value.code == ErrorCode.forbidden


async def test_secret_deletion_keeps_nonsecret_usage_snapshot(sessionmaker) -> None:
    keys, hmac_key = _material()
    async with sessionmaker.begin() as session:
        secret = (_synthetic_secret())
        credential = await _ingest(session, keys, hmac_key, secret, label="retained")
        source = await _source(session, credential.credential_id)
        snapshot = await delete_credential_secret(
            session,
            credential.credential_id,
            expected_revision=credential.revision,
            actor_id=str(uuid.uuid4()),
            owner_authorized=True,
        )
        row = await session.get(CredentialRow, uuid.UUID(credential.credential_id))
        linked_source = await session.get(SourceRow, uuid.UUID(source.source_id))
        assert row is not None and linked_source is not None
        assert row.secret_ciphertext is None and row.secret_hmac is None
        assert row.secret_version == 2 and row.manual_enabled is False
        assert row.provider == "provider" and row.label == "retained"
        assert row.mask == secret[-4:]
        assert snapshot.source_ids == [source.source_id]
        assert secret not in repr(row)


async def test_expiration_warning_thresholds_use_local_metadata(sessionmaker) -> None:
    keys, hmac_key = _material()
    at = datetime(2030, 1, 2, 12, tzinfo=UTC)
    async with sessionmaker.begin() as session:
        for days in (14, 7, 1):
            await _ingest(
                session, keys, hmac_key, expires_at=at + timedelta(days=days),
                label=f"expiry-{days}",
            )
        warnings = await expiration_warnings(session, at=at)
        assert {warning.days_remaining for warning in warnings} == {1, 7, 14}


async def test_harvested_ingestion_requires_trusted_approved_sink(sessionmaker) -> None:
    keys, hmac_key = _material()
    with pytest.raises(SwarmError) as caught:
        async with sessionmaker.begin() as session:
            await ingest_credential(
                session,
                provider="provider",
                kind="api_key",
                label="harvested",
                secret=SecretValue(_synthetic_secret()),
                master_keys=keys,
                hmac_key=hmac_key,
                actor_id=str(uuid.uuid4()),
                zone="harvested",
                provenance="synthetic source",
            )
    assert caught.value.code == ErrorCode.forbidden

async def test_ingestion_rejects_oversized_secret_without_echo(sessionmaker) -> None:
    keys, hmac_key = _material()
    secret = "s" * (16 * 1024 + 1)
    async with sessionmaker.begin() as session:
        with pytest.raises(SwarmError) as caught:
            await _ingest(session, keys, hmac_key, secret)
        assert caught.value.code == ErrorCode.payload_too_large
        assert secret not in str(caught.value)
        assert await session.scalar(
            select(func.count()).select_from(CredentialRow).where(
                CredentialRow.provider == "provider"
            )
        ) == 0


async def test_harvested_zone_is_separate_and_live_verification_is_denied(sessionmaker) -> None:
    keys, hmac_key = _material()
    secret = (_synthetic_secret())
    async with sessionmaker.begin() as session:
        claim = await make_claim_approval(session)
        credential = await ingest_credential(
            session,
            provider="provider",
            kind="api_key",
            label="harvested",
            secret=secret,
            master_keys=keys,
            hmac_key=hmac_key,
            actor_id=str(uuid.uuid4()),
            zone="harvested",
            provenance="synthetic source",
            harvested_at=datetime.now(UTC),
            trusted_claim_sink=True,
            claim_approval=claim,
        )
        assert credential.zone == "harvested"
        assert await session.scalar(
            select(func.count()).select_from(CredentialRow).where(
                CredentialRow.zone == "owner"
            )
        ) == 0
        credential = await set_manual_enabled(
            session, credential.credential_id, True,
            expected_revision=credential.revision, actor_id=str(uuid.uuid4()),
            owner_authorized=True,
        )
        source = await _source(session, credential.credential_id)
        context = CredentialReadContext(
            actor_id=str(uuid.uuid4()),
            caller_kind="service",
            source_id=uuid.UUID(source.source_id),
            endpoint_policy_id=uuid.UUID(source.endpoint_policy_id),
            credential_revision=int(credential.revision),
            secret_version=int(credential.secret_version),
            source_revision=int(source.revision),
            owner_controlled=True,
            selected_owner_request=True,
            live_environment=True,
        )
        with pytest.raises(SwarmError) as caught:
            await read_secret_for_dispatch(
                session, credential.credential_id, "verify", context, keys=keys
            )
        assert caught.value.code == ErrorCode.forbidden


async def test_credential_response_and_read_model_never_contain_plaintext(sessionmaker) -> None:
    keys, hmac_key = _material()
    secret = (_synthetic_secret())
    async with sessionmaker.begin() as session:
        credential = await _ingest(session, keys, hmac_key, secret)
        response = credential.model_dump_json()
        assert secret not in response
        read = await get_credential(session, credential.credential_id)
        assert secret not in read.model_dump_json()
        stored_events = await session.scalar(
            text(
                "SELECT COALESCE(string_agg(row_to_json(e)::text, ''), '') "
                "FROM outbox_events AS e"
            )
        )
        assert stored_events == ""


async def test_ingestion_receipt_uses_hmac_and_rejects_command_id_reuse(
    sessionmaker,
) -> None:
    from swarmdeck.core.models.credentials import CredentialIngestionReceiptRow

    keys, hmac_key = _material()
    command_id = uuid.uuid4()
    policy_id = uuid.uuid4()
    secret = (_synthetic_secret())
    async with sessionmaker.begin() as session:
        first = await ingest_credential(
            session,
            provider="provider",
            kind="api_key",
            label="receipt",
            secret=secret,
            master_keys=keys,
            hmac_key=hmac_key,
            actor_id=str(uuid.uuid4()),
            command_id=command_id,
            endpoint_policy_id=policy_id,
            owner_authorized=True,
        )
        replay = await ingest_credential(
            session,
            provider="provider",
            kind="api_key",
            label="receipt",
            secret=secret,
            master_keys=keys,
            hmac_key=hmac_key,
            actor_id=str(uuid.uuid4()),
            command_id=command_id,
            endpoint_policy_id=policy_id,
            owner_authorized=True,
        )
        assert first.credential_id == replay.credential_id
        receipt = await session.get(CredentialIngestionReceiptRow, command_id)
        assert receipt is not None
        assert len(receipt.request_hmac) == 32
        assert secret.encode() not in receipt.request_hmac
        assert secret not in repr(receipt)

        with pytest.raises(SwarmError) as conflict:
            await ingest_credential(
                session,
                provider="provider",
                kind="api_key",
                label="changed",
                secret=secret,
                master_keys=keys,
                hmac_key=hmac_key,
                actor_id=str(uuid.uuid4()),
                command_id=command_id,
                endpoint_policy_id=policy_id,
                owner_authorized=True,
            )
        assert conflict.value.code == ErrorCode.idempotency_conflict
        assert await session.scalar(
            select(func.count()).select_from(CredentialRow).where(
                CredentialRow.zone == "owner"
            )
        ) == 1


async def test_same_secret_cannot_be_duplicated_under_another_provider(sessionmaker) -> None:
    keys, hmac_key = _material()
    secret = (_synthetic_secret())
    async with sessionmaker.begin() as session:
        await _ingest(session, keys, hmac_key, secret)
        with pytest.raises(SwarmError) as caught:
            await ingest_credential(
                session,
                provider="other-provider",
                kind="api_key",
                label="other provider",
                secret=secret,
                master_keys=keys,
                hmac_key=hmac_key,
                actor_id=str(uuid.uuid4()),
                owner_authorized=True,
            )
        assert caught.value.code == ErrorCode.state_conflict
        assert await session.scalar(
            select(func.count()).select_from(CredentialRow).where(
                CredentialRow.zone == "owner"
            )
        ) == 1
