"""Версия HMAC-ключа отпечатков: ротация пересчитывает отпечатки, дубли находятся новым ключом, старые чеки не воспроизводятся."""

import os
import uuid

import pytest
from sqlalchemy import select

from swarmdeck import preflight
from swarmdeck.core.crypto import CryptoKeyRing, SecretValue, fingerprint_secret
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.services.credentials import (
    hmac_versions_in_use,
    ingest_credential,
    rotate_hmac_fingerprints,
    verify_hmac_fingerprints,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

SECRET = "sk-synthetic-" + "a" * 30


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def ingest(sessionmaker, keys, hmac_key, version, *, secret=SECRET, command_id=None):
    async with transaction(sessionmaker) as session:
        return await ingest_credential(
            session, provider="openrouter", kind="api_key", label="ключ", secret=SecretValue(secret), master_keys=keys,
            hmac_key=hmac_key, hmac_version=version, actor_id="owner", owner_authorized=True, command_id=command_id,
        )


async def test_rotation_recomputes_fingerprints_and_dedup_works_with_the_new_key(sessionmaker):
    keys, old, new = CryptoKeyRing({1: os.urandom(32)}, 1), os.urandom(32), os.urandom(32)
    first = await ingest(sessionmaker, keys, old, 1)
    async with transaction(sessionmaker) as session:
        assert await hmac_versions_in_use(session) == {1}
        assert await rotate_hmac_fingerprints(session, master_keys=keys, new_hmac_key=new, new_version=2) == 1
    async with transaction(sessionmaker) as session:
        row = await session.get(CredentialRow, uuid.UUID(str(first.credential_id)))
        assert row.hmac_version == 2 and row.secret_hmac == fingerprint_secret(SECRET, new)
        assert await hmac_versions_in_use(session) == {2}
    again = await ingest(sessionmaker, keys, new, 2)
    assert str(again.credential_id) == str(first.credential_id)  # тот же секрет — не второй записью
    async with transaction(sessionmaker) as session:
        assert await rotate_hmac_fingerprints(session, master_keys=keys, new_hmac_key=new, new_version=2) == 1  # повтор безвреден
        row = await session.get(CredentialRow, uuid.UUID(str(first.credential_id)))
        assert row.secret_hmac == fingerprint_secret(SECRET, new)


async def test_a_new_key_under_the_same_version_number_is_still_recomputed_and_a_swapped_key_file_is_caught(sessionmaker):
    keys, key_a, key_b = CryptoKeyRing({1: os.urandom(32)}, 1), os.urandom(32), os.urandom(32)
    first = await ingest(sessionmaker, keys, key_a, 1)
    async with transaction(sessionmaker) as session:
        assert (await verify_hmac_fingerprints(session, master_keys=keys, hmac_key=key_a)).mismatched == 0
        swapped = await verify_hmac_fingerprints(session, master_keys=keys, hmac_key=key_b)  # файл ключа подменили, версия прежняя
        assert (swapped.checked, swapped.mismatched, swapped.undecryptable) == (1, 1, 0)
    assert await preflight.check_hmac_version(sessionmaker, 1) is None  # одной версии недостаточно
    problem = await preflight.check_hmac_version(sessionmaker, 1, keys=keys, hmac_key=key_b)
    assert problem is not None and "не подходит" in problem and SECRET not in problem
    assert await preflight.check_hmac_version(sessionmaker, 1, keys=keys, hmac_key=key_a) is None
    async with transaction(sessionmaker) as session:  # ротация под тем же номером версии пересчитывает отпечатки
        assert await rotate_hmac_fingerprints(session, master_keys=keys, new_hmac_key=key_b, new_version=1) == 1
        row = await session.get(CredentialRow, uuid.UUID(str(first.credential_id)))
        assert row.secret_hmac == fingerprint_secret(SECRET, key_b) and row.hmac_version == 1
    assert await preflight.check_hmac_version(sessionmaker, 1, keys=keys, hmac_key=key_b) is None
    wrong_master = CryptoKeyRing({1: os.urandom(32)}, 1)
    async with transaction(sessionmaker) as session:
        result = await verify_hmac_fingerprints(session, master_keys=wrong_master, hmac_key=key_b)
        assert (result.checked, result.mismatched, result.undecryptable) == (1, 0, 1)


async def test_an_old_receipt_cannot_be_replayed_after_rotation(sessionmaker):
    keys, old, new = CryptoKeyRing({1: os.urandom(32)}, 1), os.urandom(32), os.urandom(32)
    command_id = uuid.uuid4()
    await ingest(sessionmaker, keys, old, 1, command_id=command_id)
    async with transaction(sessionmaker) as session:
        await rotate_hmac_fingerprints(session, master_keys=keys, new_hmac_key=new, new_version=2)
    with pytest.raises(SwarmError) as info:
        await ingest(sessionmaker, keys, new, 2, command_id=command_id)
    assert info.value.code is ErrorCode.idempotency_conflict
    async with transaction(sessionmaker) as session:
        assert len(list(await session.scalars(select(CredentialRow)))) == 1


async def test_rotation_is_all_or_nothing_and_refuses_a_reused_master_key(sessionmaker):
    master = os.urandom(32)
    keys, old = CryptoKeyRing({1: master}, 1), os.urandom(32)
    await ingest(sessionmaker, keys, old, 1)
    with pytest.raises(Exception):  # noqa: B017 — ключ шифрования как ключ отпечатков отвергается
        async with transaction(sessionmaker) as session:
            await rotate_hmac_fingerprints(session, master_keys=keys, new_hmac_key=master, new_version=2)
    wrong = CryptoKeyRing({1: os.urandom(32)}, 1)  # чужой мастер-ключ: расшифровка не удаётся
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as session:
            await rotate_hmac_fingerprints(session, master_keys=wrong, new_hmac_key=os.urandom(32), new_version=2)
    async with transaction(sessionmaker) as session:
        assert await hmac_versions_in_use(session) == {1}


async def test_preflight_refuses_a_start_with_a_mismatched_version(sessionmaker):
    keys, old = CryptoKeyRing({1: os.urandom(32)}, 1), os.urandom(32)
    assert await preflight.check_hmac_version(sessionmaker, 1) is None  # пусто — нечего проверять
    await ingest(sessionmaker, keys, old, 1)
    assert await preflight.check_hmac_version(sessionmaker, 1) is None
    problem = await preflight.check_hmac_version(sessionmaker, 2)
    assert problem is not None and "rotate_hmac" in problem
    assert SECRET not in problem


async def test_service_port_save_key_uses_configured_hmac_version_after_rotation(sessionmaker):
    from swarmdeck.agents.service_port import ServicePort
    from swarmdeck.testing.runs import start_run

    keys, old, new = CryptoKeyRing({1: os.urandom(32)}, 1), os.urandom(32), os.urandom(32)
    await ingest(sessionmaker, keys, old, 1)
    async with transaction(sessionmaker) as session:
        await rotate_hmac_fingerprints(session, master_keys=keys, new_hmac_key=new, new_version=2)
    caps = ("task.control", "browser.read", "browser.act", "credential.store", "llm.free")
    run = await start_run(sessionmaker, capabilities=caps)

    async def chat_fn(_messages):
        return "{}"

    port = ServicePort(
        sessionmaker,
        task_id=uuid.UUID(run.task_id),
        run_id=uuid.UUID(run.run_id),
        run_token=run.run_token,
        owner_id=run.owner_id,
        capabilities=caps,
        chat_fn=chat_fn,
        storage=None,  # type: ignore[arg-type]
        producer_id=uuid.uuid4(),
        credential_keys=keys,
        credential_hmac_key=new,
        credential_hmac_version=2,
    )
    obs = await port.save_key("openrouter", "sk-synthetic-claim-v2-" + "b" * 20, "claim-key", None, None)
    assert "ключ сохранён" in obs.text
    async with transaction(sessionmaker) as session:
        assert await hmac_versions_in_use(session) == {2}
    assert await preflight.check_hmac_version(sessionmaker, 2, keys=keys, hmac_key=new) is None

