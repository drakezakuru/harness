"""Ручное включение и удаление секрета ключа: права, ревизии, повтор без эффекта, аудит, отсутствие секрета после удаления."""

import uuid

import pytest
from sqlalchemy import func, select
from test_credentials_lifecycle import _ingest, _material

from swarmdeck.core.models.credentials import CredentialAuditRow, CredentialRow
from swarmdeck.services.credentials import (
    delete_credential_secret,
    get_credential,
    set_manual_enabled,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
ACTOR = "owner-panel"


async def audit_actions(session, credential_id):
    rows = await session.scalars(select(CredentialAuditRow.action).where(CredentialAuditRow.credential_id == uuid.UUID(credential_id)).order_by(CredentialAuditRow.audit_id))
    return sorted(rows)


async def error_of(awaitable):
    with pytest.raises(SwarmError) as info:
        await awaitable
    return info.value


async def test_enabling_needs_owner_authority_a_valid_flag_and_the_current_revision(sessionmaker):
    keys, hmac_key = _material()
    async with sessionmaker.begin() as session:
        credential = await _ingest(session, keys, hmac_key)
        cid, revision = credential.credential_id, credential.revision
        assert (await error_of(set_manual_enabled(session, cid, True, expected_revision=revision, actor_id=ACTOR))).code == ErrorCode.forbidden
        assert (await error_of(set_manual_enabled(session, cid, "yes", expected_revision=revision, actor_id=ACTOR, owner_authorized=True))).code == ErrorCode.validation_error
        assert (await error_of(set_manual_enabled(session, cid, True, expected_revision=revision, actor_id="", owner_authorized=True))).code == ErrorCode.validation_error
        stale = await error_of(set_manual_enabled(session, cid, True, expected_revision="999", actor_id=ACTOR, owner_authorized=True))
        assert stale.code == ErrorCode.stale_revision and stale.current_revision == revision
        assert (await error_of(set_manual_enabled(session, uuid.uuid4(), True, expected_revision="1", actor_id=ACTOR, owner_authorized=True))).code == ErrorCode.not_found
        assert (await get_credential(session, cid)).manual_enabled is False  # отказы ничего не включили


async def test_enabling_toggles_bumps_the_revision_and_is_audited_and_a_repeat_changes_nothing(sessionmaker):
    keys, hmac_key = _material()
    async with sessionmaker.begin() as session:
        credential = await _ingest(session, keys, hmac_key)
        cid = credential.credential_id
        on = await set_manual_enabled(session, cid, True, expected_revision=credential.revision, actor_id=ACTOR, owner_authorized=True)
        assert on.manual_enabled is True and int(on.revision) == int(credential.revision) + 1
        again = await set_manual_enabled(session, cid, True, expected_revision=on.revision, actor_id=ACTOR, owner_authorized=True)
        assert again.revision == on.revision  # то же состояние: ревизия не растёт, второй записи аудита нет
        off = await set_manual_enabled(session, cid, False, expected_revision=on.revision, actor_id=ACTOR, owner_authorized=True)
        assert off.manual_enabled is False and int(off.revision) == int(on.revision) + 1
        actions = await audit_actions(session, cid)
        assert actions.count("manual_enabled") == 1 and actions.count("manual_disabled") == 1


async def test_a_credential_without_a_secret_cannot_be_enabled(sessionmaker):
    keys, hmac_key = _material()
    async with sessionmaker.begin() as session:
        credential = await _ingest(session, keys, hmac_key)
        gone = await delete_credential_secret(session, credential.credential_id, expected_revision=credential.revision, actor_id=ACTOR, owner_authorized=True)
        blocked = await error_of(set_manual_enabled(session, credential.credential_id, True, expected_revision=gone.revision, actor_id=ACTOR, owner_authorized=True))
        assert blocked.code == ErrorCode.state_conflict


async def test_deleting_the_secret_removes_every_trace_disables_the_key_and_is_idempotent(sessionmaker):
    keys, hmac_key = _material()
    async with sessionmaker.begin() as session:
        credential = await _ingest(session, keys, hmac_key)
        cid = credential.credential_id
        enabled = await set_manual_enabled(session, cid, True, expected_revision=credential.revision, actor_id=ACTOR, owner_authorized=True)
        assert (await error_of(delete_credential_secret(session, cid, expected_revision=enabled.revision, actor_id=ACTOR))).code == ErrorCode.forbidden
        assert (await error_of(delete_credential_secret(session, cid, expected_revision="999", actor_id=ACTOR, owner_authorized=True))).code == ErrorCode.stale_revision
        deleted = await delete_credential_secret(session, cid, expected_revision=enabled.revision, actor_id=ACTOR, owner_authorized=True)
        assert deleted.manual_enabled is False and int(deleted.revision) == int(enabled.revision) + 1
        row = await session.get(CredentialRow, uuid.UUID(cid), populate_existing=True)
        assert (row.secret_ciphertext, row.secret_nonce, row.secret_hmac, row.key_version, row.crypto_version) == (None, None, None, None, None)
        assert row.secret_version == 2
        repeat = await delete_credential_secret(session, cid, expected_revision=deleted.revision, actor_id=ACTOR, owner_authorized=True)
        assert repeat.revision == deleted.revision  # повторное удаление ничего не меняет
        assert len([a for a in await audit_actions(session, cid) if "delet" in a]) == 1  # повторное удаление второй записи аудита не добавляет
        assert await session.scalar(select(func.count()).select_from(CredentialRow)) == 1  # запись ключа (метаданные) остаётся


async def test_deleting_the_secret_of_an_unknown_credential_is_not_found(sessionmaker):
    async with sessionmaker.begin() as session:
        error = await error_of(delete_credential_secret(session, uuid.uuid4(), expected_revision="1", actor_id=ACTOR, owner_authorized=True))
        assert error.code == ErrorCode.not_found
