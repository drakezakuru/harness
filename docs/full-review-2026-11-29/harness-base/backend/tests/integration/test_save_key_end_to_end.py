"""T-16: `save_key` насквозь — loop._execute(SaveKey) → JournalingPort → ServicePort → ingest_credential → строка в БД (PostgreSQL).

Раньше тест вставлял строку в `credentials` сырым SQL (test_claim_sync_states), поэтому три блокера
(нет метода у обёртки, нет ключей у ServicePort, нет права в KNOWN_CAPABILITIES) никто не поймал.
Здесь настоящая цепочка без подмен, кроме модели.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import select, text

from swarmdeck.agents.actions import SaveKey
from swarmdeck.agents.journaling import JournalingPort
from swarmdeck.agents.loop import _execute, _State
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.services import capabilities
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg

SECRET = "sk-synthetic-e2e-" + "z" * 24
CAPS = ("task.control", "browser.read", "browser.act", "credential.store", "llm.free")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def _chat(_messages):
    return "{}"


def _chain(sessionmaker, run, keys, hmac_key, *, caps=CAPS):
    inner = ServicePort(
        sessionmaker, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token,
        owner_id=run.owner_id, capabilities=caps, chat_fn=_chat, storage=None,  # type: ignore[arg-type]
        producer_id=uuid.uuid4(), credential_keys=keys, credential_hmac_key=hmac_key, credential_hmac_version=1,
    )
    return JournalingPort(inner, sessionmaker, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id))


async def test_save_key_goes_from_the_loop_to_an_encrypted_row_bound_to_the_finding(sessionmaker):
    keys, hmac_key = CryptoKeyRing({1: os.urandom(32)}, 1), os.urandom(32)
    run = await start_run(sessionmaker, capabilities=CAPS)
    finding = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET params = CAST(:p AS jsonb) WHERE id = :t"),
            {"p": json.dumps({"claim_finding_id": str(finding)}), "t": uuid.UUID(run.task_id)},
        )
    port = _chain(sessionmaker, run, keys, hmac_key)
    state = _State(messages=[], capabilities=frozenset(CAPS))

    result = await _execute(SaveKey("openrouter", SECRET, "claim-key", None, None), state, port)

    assert result is None  # цикл продолжается, ошибки протокола нет
    observation = state.messages[-1]["content"]
    assert "ключ сохранён" in observation and SECRET not in observation
    async with transaction(sessionmaker) as session:
        rows = list(await session.scalars(select(CredentialRow).where(CredentialRow.provider == "openrouter")))
        journal = (await session.execute(text("SELECT summary FROM journal_entries"))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.zone == "harvested" and row.provenance == f"finding:{finding}"
    assert row.secret_ciphertext is not None and SECRET.encode() not in row.secret_ciphertext
    assert row.mask and len(row.mask) <= 4 and row.mask == SECRET[-len(row.mask):]
    assert any(s.startswith("save_key") for s in journal)  # JournalingPort записал вызов
    assert all(SECRET not in s for s in journal)  # секрета в журнале нет


async def test_save_key_without_the_credential_store_capability_is_refused_and_stores_nothing(sessionmaker):
    keys, hmac_key = CryptoKeyRing({1: os.urandom(32)}, 1), os.urandom(32)
    caps = tuple(c for c in CAPS if c != "credential.store")
    run = await start_run(sessionmaker, capabilities=caps)
    port = _chain(sessionmaker, run, keys, hmac_key, caps=caps)
    state = _State(messages=[], capabilities=frozenset(caps))

    await _execute(SaveKey("openrouter", SECRET, "k", None, None), state, port)

    assert SECRET not in state.messages[-1]["content"]
    async with transaction(sessionmaker) as session:
        assert list(await session.scalars(select(CredentialRow))) == []


def test_credential_store_is_a_known_capability():
    assert capabilities.CREDENTIAL_STORE in capabilities.KNOWN_CAPABILITIES
