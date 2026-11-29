"""Single-consumer bot updates with a durable cursor and transactional handler."""

from __future__ import annotations

import asyncio
import uuid
from typing import Protocol

from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramRegistry
from swarmdeck.services import collectors
from swarmdeck.services import telegram as service
from swarmdeck.wire.errors import ErrorCode, SwarmError


class UpdateHandler(Protocol):
    async def handle(
        self, session, owner_id: uuid.UUID, bot_id: uuid.UUID, update: dict
    ) -> None: ...


class BotUpdateConsumer:
    def __init__(self, sessionmaker, transport, handler: UpdateHandler):
        self.sessionmaker, self.transport, self.handler = sessionmaker, transport, handler
        self.holder_id = uuid.uuid4()
        self.locks: dict[uuid.UUID, asyncio.Lock] = {}
        self.closing = False

    async def poll(self, owner_id, bot_id):
        async with transaction(self.sessionmaker) as session:
            bot = await service.owned(session, TelegramRegistry, bot_id, owner_id)
            credential_id = bot.credential_id
        lock = self.locks.setdefault(credential_id, asyncio.Lock())
        async with lock:
            if self.closing:
                raise SwarmError(ErrorCode.system_paused)
            async with transaction(self.sessionmaker) as session:
                await service.control(session, dispatch=True)
                bot = await service.owned(session, TelegramRegistry, bot_id, owner_id)
                if bot.kind != "bot" or not bot.enabled or bot.credential_id is None:
                    raise SwarmError(ErrorCode.state_conflict)
                ref = "telegram-bot:" + str(bot_id)
                await collectors.register_source(session, ref, "telegram")
                state = await collectors.check_source(session, ref)
                if not state.allowed:
                    return {"processed": 0, "status": state.status.value}
                lease = await service.acquire_broker(session, bot.credential_id, self.holder_id)
                credential_id, epoch, revision = bot.credential_id, lease.epoch, bot.revision
                offset = int(state.cursor or 0)
            # getUpdates returns without confirming the batch; acknowledgement happens next poll,
            # only after the cursor and handler effects have committed together.
            result = await self.transport.call(
                credential_id,
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": 20,
                    "limit": 100,
                    "allowed_updates": [
                        "message",
                        "edited_message",
                        "channel_post",
                        "edited_channel_post",
                        "callback_query",
                    ],
                },
            )
            updates = result.get("result", result.get("updates", []))
            if not isinstance(updates, list) or len(updates) > 100:
                raise SwarmError(ErrorCode.validation_error)
            async with transaction(self.sessionmaker) as session:
                await service.require_broker(session, credential_id, self.holder_id, epoch)
                bot = await service.owned(session, TelegramRegistry, bot_id, owner_id)
                if bot.revision != revision or not bot.enabled:
                    raise SwarmError(ErrorCode.stale_revision)
                items = []
                next_offset = offset
                for update in sorted(updates, key=lambda u: u.get("update_id", -1)):
                    if type(update.get("update_id")) is not int:
                        raise SwarmError(ErrorCode.validation_error)
                    if update["update_id"] < offset:
                        continue
                    try:
                        service.checked(update)
                    except SwarmError:
                        # Обновление с распознанным секретом не должно «отравить» поток: пропускаем его,
                        # но курсор двигаем — иначе Telegram будет отдавать его снова и снова.
                        next_offset = max(next_offset, update["update_id"] + 1)
                        continue
                    await self.handler.handle(session, owner_id, bot_id, update)
                    items.append(
                        collectors.RawItem(
                            remote_item_id=str(update["update_id"]),
                            content_hash=service.digest(update),
                        )
                    )
                    next_offset = max(next_offset, update["update_id"] + 1)
                await collectors.record_batch(
                    session, ref, items, expected_cursor=state.cursor, new_cursor=str(next_offset)
                )
                return {"processed": len(items), "cursor": str(next_offset)}

    async def aclose(self):
        self.closing = True
        await self.transport.aclose()
