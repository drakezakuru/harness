"""Воркер Telegram: СТОП снимает неоднозначную отправку, очередь уходит один раз, транспорт Bot API не раскрывает токен."""

import asyncio
import uuid

import pytest
from sqlalchemy import select
from test_telegram_worker import Transport, ready_effect

from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.core.models.telegram import TelegramEffect
from swarmdeck.services import credentials, stop
from swarmdeck.services.telegram_worker import (
    BrokerConfig,
    EncryptedBotTransport,
    TelegramRejected,
    TelegramWorker,
    classify_api_response,
)
from swarmdeck.wire.c15_system import StopReason
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

TOKEN = "1234567890:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def state_of(sm, effect_id):
    async with transaction(sm) as session:
        return (await session.get(TelegramEffect, effect_id)).state


async def test_with_sending_off_a_tick_sends_nothing_and_with_sending_on_it_sends_each_due_effect_once(sessionmaker):
    _, effect = await ready_effect(sessionmaker)
    off = Transport()
    await TelegramWorker(sessionmaker, off).tick()
    assert off.calls == [] and await state_of(sessionmaker, effect.id) == "queued"
    transport = Transport()
    worker = TelegramWorker(sessionmaker, transport, BrokerConfig(external_sending=True))
    await worker.tick()
    await asyncio.gather(*list(worker.active.values()))
    await worker.tick()  # уже отправлено: второй раз не уходит
    assert len(transport.calls) == 1 and await state_of(sessionmaker, effect.id) == "sent"
    await worker.aclose()
    await worker.tick()  # закрытый воркер ничего не делает
    assert len(transport.calls) == 1


async def test_a_stop_turns_a_dispatched_effect_into_unknown_cancels_sends_and_acknowledges_once(sessionmaker):
    _, effect = await ready_effect(sessionmaker)
    gate = asyncio.Event()

    class Slow(Transport):
        async def call(self, *args):
            self.calls.append(args)
            await gate.wait()
            return {"message_id": 1}

    transport = Slow()
    worker = TelegramWorker(sessionmaker, transport, BrokerConfig(external_sending=True))
    await worker.start()
    await worker.tick()
    await asyncio.sleep(0.2)  # отправка уже началась и ждёт ответа
    assert len(transport.calls) == 1 and await state_of(sessionmaker, effect.id) == "dispatched"
    async with transaction(sessionmaker) as session:
        await stop.request_stop(session, reason=StopReason.owner_stop)
    await worker.tick()
    assert await state_of(sessionmaker, effect.id) == "unknown"  # исход неизвестен: повтора вслепую нет
    assert worker.active == {}
    async with transaction(sessionmaker) as session:
        snapshot = await stop.get_system_snapshot(session)
    assert snapshot.stop_barrier is not None
    await worker.tick()  # СТОП действует: новых отправок нет
    assert len(transport.calls) == 1
    await worker.aclose()


def test_a_bot_api_answer_is_classified_as_result_definite_rejection_or_unknown_outcome():
    assert classify_api_response(200, {"ok": True, "result": {"message_id": 5}}) == {"message_id": 5}
    assert classify_api_response(200, {"ok": True, "result": True}) == {"result": True}
    with pytest.raises(TelegramRejected):
        classify_api_response(400, {"ok": False, "error_code": 400, "description": "chat not found"})
    for status, body in ((502, {"ok": False}), (200, {"ok": False, "error_code": "x", "description": "d"}), (500, {"ok": True}), (200, []), (200, {"result": {}}), (200, None)):
        with pytest.raises(SwarmError) as error:
            classify_api_response(status, body)
        assert error.value.code is ErrorCode.operation_unknown, (status, body)


class Response:
    def __init__(self, status_code=200, body=None):
        self.status_code, self.body = status_code, body if body is not None else {"ok": True, "result": {"message_id": 9}}

    def json(self):
        return self.body


class Client:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.posts, self.closed = response or Response(), error, [], False

    async def post(self, url, json):
        self.posts.append((url, json))
        if self.error:
            raise self.error
        return self.response

    async def aclose(self):
        self.closed = True


KEYS = CryptoKeyRing({1: b"m" * 32}, 1)


async def telegram_credential(sm, secret=TOKEN, *, enabled=True):
    async with transaction(sm) as session:
        created = await credentials.ingest_credential(session, provider="telegram", kind="api_key", label="Бот", secret=SecretValue(secret), master_keys=KEYS,
                                                      hmac_key=b"h" * 32, actor_id="test", owner_authorized=True)
        if enabled:
            await credentials.set_manual_enabled(session, created.credential_id, True, expected_revision=created.revision, actor_id="test", owner_authorized=True)
    return uuid.UUID(created.credential_id)


async def test_the_transport_posts_to_the_bot_api_with_the_decrypted_token_and_audits_the_read(sessionmaker):
    credential_id = await telegram_credential(sessionmaker)
    client = Client()
    result = await EncryptedBotTransport(sessionmaker, KEYS, client=client).call(credential_id, "sendMessage", {"chat_id": "1", "text": "привет"})
    assert result == {"message_id": 9}
    assert client.posts == [(f"https://api.telegram.org/bot{TOKEN}/sendMessage", {"chat_id": "1", "text": "привет"})]
    async with transaction(sessionmaker) as session:
        from swarmdeck.core.models.credentials import CredentialAuditRow

        actions = [a.action for a in (await session.execute(select(CredentialAuditRow).where(CredentialAuditRow.credential_id == credential_id))).scalars()]
    assert "secret_read" in actions
    await EncryptedBotTransport(sessionmaker, KEYS, client=client).aclose()
    assert client.closed


async def test_the_transport_refuses_a_disabled_or_missing_key_and_a_malformed_token_without_calling_out(sessionmaker):
    disabled = await telegram_credential(sessionmaker, enabled=False)
    bad_token = "not-a-telegram-" + "token-at-all-0123456789"  # не токен: форма не подходит
    malformed = await telegram_credential(sessionmaker, secret=bad_token, enabled=True)
    client = Client()
    transport = EncryptedBotTransport(sessionmaker, KEYS, client=client)
    for credential_id, code in ((disabled, ErrorCode.forbidden), (uuid.uuid4(), ErrorCode.forbidden), (malformed, ErrorCode.validation_error)):
        with pytest.raises(SwarmError) as error:
            await transport.call(credential_id, "sendMessage", {})
        assert error.value.code is code
    assert client.posts == []


async def test_a_network_failure_is_an_unknown_outcome_and_never_carries_the_token(sessionmaker):
    credential_id = await telegram_credential(sessionmaker)
    failing = Client(error=RuntimeError(f"connection reset: https://api.telegram.org/bot{TOKEN}/sendMessage"))
    with pytest.raises(SwarmError) as error:
        await EncryptedBotTransport(sessionmaker, KEYS, client=failing).call(credential_id, "sendMessage", {})
    assert error.value.code is ErrorCode.operation_unknown and TOKEN not in repr(error.value) and error.value.__cause__ is None
    rejected = Client(response=Response(400, {"ok": False, "error_code": 400, "description": "bad"}))
    with pytest.raises(TelegramRejected):
        await EncryptedBotTransport(sessionmaker, KEYS, client=rejected).call(credential_id, "sendMessage", {})
    async with transaction(sessionmaker) as session:
        assert (await session.get(CredentialRow, credential_id)).manual_enabled is True
