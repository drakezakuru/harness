"""Журнал сессий: вложение полезной нагрузки (только по ссылке на артефакт, с проверкой размера и digest) и исправление записи."""

import uuid

import pytest
from test_journal_sessions import _create_session, _seed_task_run

from swarmdeck.services import journal
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


async def opened(owner_engine, sessionmaker):
    task_id, run_id = await _seed_task_run(owner_engine)
    return uuid.UUID((await _create_session(sessionmaker, task_id, run_id)).session_id), run_id


async def append(session, session_id, run_id, **extra):
    return await journal.append_entry(session, session_id, kind="llm_response", summary="итог", correlation_id=uuid.uuid4(), actor_run_id=run_id, **extra)


async def test_an_inline_payload_needs_an_artifact_reference_and_a_big_one_is_too_large(owner_engine, sessionmaker, recorded_events):
    session_id, run_id = await opened(owner_engine, sessionmaker)
    async with sessionmaker.begin() as session:
        with pytest.raises(SwarmError) as small:
            await append(session, session_id, run_id, payload={"ok": True})
        assert small.value.code is ErrorCode.validation_error  # тело журнала хранится артефактом, а не строкой
        with pytest.raises(SwarmError) as big:
            await append(session, session_id, run_id, payload={"text": "я" * 5000})
        assert big.value.code is ErrorCode.payload_too_large


async def test_the_payload_digest_and_size_must_match_what_was_actually_sent(owner_engine, sessionmaker, recorded_events):
    session_id, run_id = await opened(owner_engine, sessionmaker)
    artifact = uuid.uuid4()
    async with sessionmaker.begin() as session:
        entry = await append(session, session_id, run_id, payload={"ok": True}, payload_artifact_id=artifact)
        assert entry.payload_digest.startswith("sha256:") and entry.payload_bytes > 0 and entry.payload_artifact_id == str(artifact)
        same = await append(session, session_id, run_id, payload={"ok": True}, payload_artifact_id=artifact, payload_digest=entry.payload_digest, payload_bytes=entry.payload_bytes)
        assert same.payload_digest == entry.payload_digest
        for wrong in ({"payload_digest": "sha256:" + "0" * 64}, {"payload_bytes": 1}, {"payload_bytes": entry.payload_bytes + 5}):
            with pytest.raises(SwarmError) as error:
                await append(session, session_id, run_id, payload={"ok": True}, payload_artifact_id=artifact, **wrong)
            assert error.value.code is ErrorCode.validation_error, wrong


async def test_a_truncated_payload_may_declare_a_larger_original(owner_engine, sessionmaker, recorded_events):
    session_id, run_id = await opened(owner_engine, sessionmaker)
    async with sessionmaker.begin() as session:
        entry = await append(session, session_id, run_id, payload={"ok": True}, payload_artifact_id=uuid.uuid4(), payload_truncated=True,
                             payload_digest="sha256:" + "a" * 64, payload_bytes=100000)
    assert entry.payload_truncated is True and entry.payload_bytes == 100000


async def test_a_correction_is_a_new_error_entry_and_only_for_an_entry_of_the_same_session(owner_engine, sessionmaker, recorded_events):
    session_id, run_id = await opened(owner_engine, sessionmaker)
    other_session, _ = await opened(owner_engine, sessionmaker)
    async with sessionmaker.begin() as session:
        original = await append(session, session_id, run_id)
        fixed = await journal.append_correction(session, session_id, uuid.UUID(original.entry_id), summary="уточнение: в итоге была ошибка", actor_run_id=run_id)
        assert fixed.kind == "error" and fixed.seq == "2" and fixed.correlation_id == original.correlation_id
        for session_of_entry, entry_id in ((session_id, uuid.uuid4()), (other_session, uuid.UUID(original.entry_id))):
            with pytest.raises(SwarmError) as missing:
                await journal.append_correction(session, session_of_entry, entry_id, summary="чужая запись", actor_run_id=run_id)
            assert missing.value.code is ErrorCode.not_found
