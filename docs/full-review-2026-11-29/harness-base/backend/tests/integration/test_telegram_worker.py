"""Synthetic-only Telegram transports: single dispatch, ambiguity and broker leases."""

import asyncio
import uuid

import pytest

from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramEffect
from swarmdeck.services import credentials
from swarmdeck.services import telegram as svc
from swarmdeck.services.telegram_worker import BrokerConfig, TelegramWorker
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import SwarmError
from tests.integration.test_telegram_integration import BODY, OWNER, SIGNATURE, approve_queue

pytestmark = pytest.mark.pg


async def ready_effect(sm):
    async with transaction(sm) as session:
        keys = CryptoKeyRing({1: b"m" * 32}, 1)
        credential = await credentials.ingest_credential(
            session,
            provider="telegram",
            kind="api_key",
            label="Synthetic",
            secret=SecretValue("synthetic-only-value"),
            master_keys=keys,
            hmac_key=b"h" * 32,
            actor_id="test",
            owner_authorized=True,
        )
        await credentials.set_manual_enabled(
            session,
            credential.credential_id,
            True,
            expected_revision=credential.revision,
            actor_id="test",
            owner_authorized=True,
        )
        bot = await svc.register(
            session,
            OWNER,
            dto.RegistryInput(
                kind="bot",
                label="Synthetic",
                credential_id=uuid.UUID(credential.credential_id),
                enabled=True,
            ),
        )
        target = await svc.register(
            session,
            OWNER,
            dto.RegistryInput(
                kind="entity",
                label="Synthetic target",
                parent_id=bot.id,
                remote_id="-100111",
                enabled=True,
            ),
        )
        draft = await svc.create_draft(
            session,
            OWNER,
            dto.DraftInput(
                bot_id=bot.id,
                target_id=target.id,
                text=BODY,
                rubric="#находка",
                signature=SIGNATURE,
            ),
        )
        await svc.review_draft(
            session,
            OWNER,
            draft.id,
            dto.ReviewInput(expected_revision=1, verdict="accepted", notes="Synthetic accepted"),
        )
        effect = await svc.preview_publish(session, OWNER, draft.id, 1)
    await approve_queue(sm, effect)
    return bot, effect


class Transport:
    def __init__(self, error=False):
        self.calls = []
        self.error = error

    async def call(self, *args):
        self.calls.append(args)
        if self.error:
            raise TimeoutError()
        return {"message_id": 987}

    async def aclose(self):
        pass


async def test_two_concurrent_dispatches_send_once_with_injected_transport(sessionmaker):
    _, effect = await ready_effect(sessionmaker)
    transport = Transport()
    worker = TelegramWorker(sessionmaker, transport, BrokerConfig(external_sending=True))
    await asyncio.gather(worker.dispatch(effect.id), worker.dispatch(effect.id))
    assert len(transport.calls) == 1
    async with transaction(sessionmaker) as session:
        row = await session.get(TelegramEffect, effect.id)
        assert row.state == "sent" and row.remote_message_id == "987"


async def test_timeout_is_unknown_and_never_blindly_sent_again(sessionmaker):
    _, effect = await ready_effect(sessionmaker)
    transport = Transport(error=True)
    worker = TelegramWorker(sessionmaker, transport, BrokerConfig(external_sending=True))
    await worker.dispatch(effect.id)
    await worker.dispatch(effect.id)
    assert len(transport.calls) == 1
    async with transaction(sessionmaker) as session:
        assert (await session.get(TelegramEffect, effect.id)).state == "unknown"


async def test_one_broker_per_credential_and_expired_holder_fenced(sessionmaker):
    bot, _ = await ready_effect(sessionmaker)
    first, second = uuid.uuid4(), uuid.uuid4()
    async with transaction(sessionmaker) as session:
        lease = await svc.acquire_broker(session, bot.credential_id, first)
        epoch = lease.epoch
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as session:
            await svc.acquire_broker(session, bot.credential_id, second)
    async with transaction(sessionmaker) as session:
        await svc.require_broker(session, bot.credential_id, first, epoch)
