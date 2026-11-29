"""Жизненный цикл секрета ключа: перешифровка под новый мастер-ключ и удаление секрета (ревизии, аудит, расшифровка)."""

import pytest
from sqlalchemy import select

from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialAuditRow, CredentialRow
from swarmdeck.services import credentials
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OLD = CryptoKeyRing({1: b"a" * 32}, 1)
NEW = CryptoKeyRing({1: b"a" * 32, 2: b"b" * 32}, 2)
PLAIN = "synthetic-secret-value-0123456789"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def ingest(sm, *, enabled=True):
    async with transaction(sm) as session:
        created = await credentials.ingest_credential(session, provider="acme", kind="api_key", label="Ключ", secret=SecretValue(PLAIN), master_keys=OLD,
                                                      hmac_key=b"h" * 32, actor_id="owner", owner_authorized=True)
        if enabled:
            created = await credentials.set_manual_enabled(session, created.credential_id, True, expected_revision=created.revision, actor_id="owner", owner_authorized=True)
    return created


async def row_of(sm, credential_id):
    async with transaction(sm) as session:
        return await session.get(CredentialRow, credential_id, populate_existing=True)


async def actions(sm, credential_id):
    async with transaction(sm) as session:
        return [a.action for a in (await session.execute(select(CredentialAuditRow).where(CredentialAuditRow.credential_id == credential_id).order_by(CredentialAuditRow.created_at))).scalars()]


async def test_rewrap_moves_the_secret_to_the_new_master_key_without_changing_it_or_the_owners_decision(sessionmaker):
    created = await ingest(sessionmaker)
    before = await row_of(sessionmaker, created.credential_id)
    assert before.key_version == 1
    async with transaction(sessionmaker) as session:
        result = await credentials.rewrap_credential_secret(session, created.credential_id, expected_revision=created.revision, actor_id="owner", keys=NEW)
    after = await row_of(sessionmaker, created.credential_id)
    assert after.key_version == 2 and after.secret_ciphertext != before.secret_ciphertext and after.secret_nonce != before.secret_nonce
    assert after.secret_version == before.secret_version and after.manual_enabled is True and after.secret_hmac == before.secret_hmac
    assert int(result.revision) == int(created.revision) + 1
    decrypted = credentials._decrypt_row(after, CryptoKeyRing({2: b"b" * 32}, 2))  # старый ключ больше не нужен
    assert decrypted.reveal_bytes().decode() == PLAIN
    assert "secret_rewrapped" in await actions(sessionmaker, created.credential_id)


async def test_rewrap_refuses_a_stale_revision_a_missing_secret_and_a_key_ring_that_cannot_open_the_secret(sessionmaker):
    created = await ingest(sessionmaker)
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as stale:
            await credentials.rewrap_credential_secret(session, created.credential_id, expected_revision="99", actor_id="owner", keys=NEW)
    assert stale.value.code is ErrorCode.stale_revision
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as wrong:
            await credentials.rewrap_credential_secret(session, created.credential_id, expected_revision=created.revision, actor_id="owner",
                                                       keys=CryptoKeyRing({1: b"x" * 32, 2: b"b" * 32}, 2))  # мастер-ключ версии 1 не тот
    assert wrong.value.code is ErrorCode.dependency_unavailable
    assert (await row_of(sessionmaker, created.credential_id)).key_version == 1  # ничего не изменилось
    async with transaction(sessionmaker) as session:
        removed = await credentials.delete_credential_secret(session, created.credential_id, expected_revision=created.revision, actor_id="owner", owner_authorized=True)
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as empty:
            await credentials.rewrap_credential_secret(session, created.credential_id, expected_revision=removed.revision, actor_id="owner", keys=NEW)
    assert empty.value.code is ErrorCode.state_conflict


async def test_deleting_the_secret_erases_it_disables_the_key_and_is_idempotent(sessionmaker):
    created = await ingest(sessionmaker)
    async with transaction(sessionmaker) as session:
        removed = await credentials.delete_credential_secret(session, created.credential_id, expected_revision=created.revision, actor_id="owner", owner_authorized=True)
    row = await row_of(sessionmaker, created.credential_id)
    assert row.secret_ciphertext is None and row.secret_nonce is None and row.secret_hmac is None and row.key_version is None
    assert row.manual_enabled is False and row.secret_version == 2 and int(removed.revision) == int(created.revision) + 1
    assert (await actions(sessionmaker, created.credential_id)).count("secret_deleted") == 1
    async with transaction(sessionmaker) as session:
        again = await credentials.delete_credential_secret(session, created.credential_id, expected_revision=removed.revision, actor_id="owner", owner_authorized=True)
    assert again.revision == removed.revision and (await actions(sessionmaker, created.credential_id)).count("secret_deleted") == 1  # повтор ничего не пишет
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as stale:
            await credentials.delete_credential_secret(session, created.credential_id, expected_revision=created.revision, actor_id="owner", owner_authorized=True)
    assert stale.value.code is ErrorCode.stale_revision


async def test_deleting_a_secret_needs_the_owner_flag(sessionmaker):
    created = await ingest(sessionmaker)
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as refused:
            await credentials.delete_credential_secret(session, created.credential_id, expected_revision=created.revision, actor_id="owner")
    assert refused.value.code is ErrorCode.forbidden
    assert (await row_of(sessionmaker, created.credential_id)).secret_ciphertext is not None
