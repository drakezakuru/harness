"""Production polling and durable, explicit opt-in watch/editorial schedules."""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from dontdo.guards.secrets import redact_text
from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramAssignment, TelegramRegistry
from swarmdeck.core.models.telegram_runtime import (
    TelegramInbox,
    TelegramSchedule,
    TelegramScheduleRun,
)
from swarmdeck.services import tasks
from swarmdeck.services import telegram as svc
from swarmdeck.services.telegram_updates import BotUpdateConsumer
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.telegram.runtime")


@dataclass(frozen=True)
class TelegramRuntimeFlags:
    polling: bool = False
    watch: bool = False
    drafts: bool = False
    sending: bool = False


class DurableUpdateHandler:
    async def handle(self, session, owner_id, bot_id, update):
        message = next((update[k] for k in ("message", "edited_message", "channel_post", "edited_channel_post") if isinstance(update.get(k), dict)), None)
        if not message:
            return
        text, _ = redact_text(message.get("text") or message.get("caption") or "")
        safe = {"message_id": message.get("message_id"), "chat_id": str(message.get("chat", {}).get("id", "")),
                "text": text[:4096], "sender_is_bot": bool(message.get("from", {}).get("is_bot")),
                "reply_username": message.get("reply_to_message", {}).get("from", {}).get("username", "")}
        svc.checked(safe)
        await session.execute(insert(TelegramInbox).values(bot_id=bot_id, update_id=update["update_id"],
            owner_id=owner_id, payload=safe).on_conflict_do_nothing())


async def create_schedule(session, owner_id, data: dto.ScheduleInput):
    await svc.control(session)
    subject = await svc.owned(session, TelegramRegistry, data.subject_id, owner_id)
    if subject.kind != ("source" if data.kind == "watch" else "entity"):
        raise SwarmError(ErrorCode.validation_error)
    existing = await session.scalar(select(TelegramSchedule).where(TelegramSchedule.owner_id == owner_id,
        TelegramSchedule.kind == data.kind, TelegramSchedule.subject_id == data.subject_id).with_for_update())
    if existing:
        if existing.interval_seconds != data.interval_seconds or existing.enabled != data.enabled:
            raise SwarmError(ErrorCode.state_conflict)
        return existing
    row = TelegramSchedule(id=uuid.uuid4(), owner_id=owner_id, **data.model_dump())
    session.add(row)
    await session.flush()
    return row


class TelegramRuntime:
    def __init__(self, sessionmaker, owner_id, worker, transport, *, ingestion=None, flags=TelegramRuntimeFlags()):
        self.sm, self.owner, self.worker, self.ingestion, self.flags = sessionmaker, owner_id, worker, ingestion, flags
        self.consumer = BotUpdateConsumer(sessionmaker, transport, DurableUpdateHandler())
        # One logical broker owns polling and dispatch for each credential; local lock serializes both.
        self.consumer.holder_id = worker.holder_id
        self.consumer.locks = worker.credential_locks
        self.active = set()
        self.closing = False

    async def start(self):
        self.closing = False
        await self.worker.start()
        async with transaction(self.sm) as session:
            rows = list(await session.scalars(select(TelegramScheduleRun).where(TelegramScheduleRun.status == "running").with_for_update()))
            for row in rows:
                row.status = "interrupted"

    async def tick(self):
        async with transaction(self.sm) as session:
            ctl = await svc.control(session)
            paused = ctl.paused or ctl.restore_id is not None
        if paused:
            await self.stop_active()
            await self.worker.tick()
            return
        if self.flags.polling:
            async with transaction(self.sm) as session:
                bots = list(await session.scalars(select(TelegramRegistry).where(TelegramRegistry.owner_id == self.owner,
                    TelegramRegistry.kind == "bot", TelegramRegistry.enabled.is_(True))))
            for bot in bots:
                self.spawn("poll:" + str(bot.id), self.consumer.poll(self.owner, bot.id))
            await self.process_inbox()
        await self.schedule_tick()
        await self.worker.tick()

    def spawn(self, key, coroutine):
        if any(getattr(t, "telegram_key", None) == key for t in self.active):
            coroutine.close()
            return
        task = asyncio.create_task(coroutine)
        task.telegram_key = key
        self.active.add(task)
        def done(t):
            self.active.discard(t)
            if not t.cancelled() and t.exception():
                log.warning("Telegram work refused: %s", type(t.exception()).__name__)
        task.add_done_callback(done)

    async def process_inbox(self):
        async with transaction(self.sm) as session:
            ctl = await svc.control(session, dispatch=True)
            rows = list(await session.scalars(select(TelegramInbox).where(TelegramInbox.owner_id == self.owner,
                TelegramInbox.state == "pending").limit(50).with_for_update(skip_locked=True)))
            for row in rows:
                bot = await svc.owned(session, TelegramRegistry, row.bot_id, self.owner)
                target = await session.scalar(select(TelegramRegistry).where(TelegramRegistry.owner_id == self.owner,
                    TelegramRegistry.parent_id == bot.id, TelegramRegistry.kind == "entity",
                    TelegramRegistry.remote_id == row.payload["chat_id"], TelegramRegistry.enabled.is_(True)))
                if not target or row.payload["sender_is_bot"] or not row.payload["text"]:
                    row.state = "ignored"
                    continue
                username = bot.settings.get("username", "").lstrip("@").lower()
                triggered = username and ("@" + username in row.payload["text"].lower() or row.payload["reply_username"].lower() == username)
                if not triggered:
                    row.state = "ignored"
                    continue
                task = await tasks.create_task(session, created_by=self.owner, role="researcher",
                    goal=f"Telegram ответ: {row.payload['text']}\nИспользуй telegram_chat_context для bot_id={bot.id}, target_id={target.id}, message_id={row.payload['message_id']}, mentioned=true; подготовь ответ как черновик, а не отправку.",
                    params={"telegram_update": row.update_id, "telegram_bot_id": str(bot.id)})
                row.task_id, row.state = uuid.UUID(task.task_id), "task_created"
                session.add(TelegramAssignment(id=uuid.uuid4(), owner_id=self.owner, task_id=row.task_id, bot_id=bot.id,
                    targets=[str(target.id)], actions=["chat", "draft"], stop_epoch=ctl.stop_epoch, restore_epoch=ctl.restore_epoch))

    async def schedule_tick(self):
        async with transaction(self.sm) as session:
            await svc.control(session, dispatch=True)
            now = await svc.clock(session)
            rows = list(await session.scalars(select(TelegramSchedule).where(TelegramSchedule.owner_id == self.owner,
                TelegramSchedule.enabled.is_(True), TelegramSchedule.next_due_at <= now).with_for_update(skip_locked=True)))
            watch = []
            for row in rows:
                if not (self.flags.watch if row.kind == "watch" else self.flags.drafts):
                    continue
                subject = await svc.owned(session, TelegramRegistry, row.subject_id, self.owner)
                if not subject.enabled:
                    continue
                run = TelegramScheduleRun(schedule_id=row.id, due_at=row.next_due_at, status="running")
                session.add(run)
                due = row.next_due_at
                row.next_due_at = now + timedelta(seconds=row.interval_seconds)
                row.revision += 1
                if row.kind == "draft":
                    task = await tasks.create_task(session, created_by=self.owner, role="researcher", system=True,
                        goal=f"Подготовь Telegram пост для target_id={subject.id}, bot_id={subject.parent_id}. Прочитай назначение telegram_status; сохрани telegram_draft с provenance, рубрикой и подписью. Только редакторский черновик.")
                    run.task_id, run.status = uuid.UUID(task.task_id), "task_created"
                    ctl = await svc.control(session)
                    session.add(TelegramAssignment(id=uuid.uuid4(), owner_id=self.owner, task_id=run.task_id,
                        bot_id=subject.parent_id, targets=[str(subject.id)], actions=["draft"],
                        stop_epoch=ctl.stop_epoch, restore_epoch=ctl.restore_epoch))
                    row.last_status = "task_created"
                else:
                    watch.append((row.id, due, row.subject_id))
            await session.flush()
        for id, due, subject_id in watch:
            self.spawn("watch:" + str(id), self.run_watch(id, due, subject_id))

    async def run_watch(self, id, due, subject_id):
        status = "unconfigured"
        try:
            if self.ingestion:
                result = await self.ingestion.collect(self.owner, subject_id)
                status = result["status"]
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        except Exception as exc:
            status = exc.code.value if isinstance(exc, SwarmError) else type(exc).__name__
        finally:
            async with transaction(self.sm) as session:
                run = await session.get(TelegramScheduleRun, (id, due))
                schedule = await session.get(TelegramSchedule, id)
                run.status = status
                schedule.last_status = status

    async def stop_active(self):
        for task in list(self.active):
            task.cancel()
        await asyncio.gather(*list(self.active), return_exceptions=True)

    async def run(self):
        await self.start()
        try:
            while not self.closing:
                try:
                    await self.tick()
                except SwarmError:
                    pass
                await asyncio.sleep(0.5)
        finally:
            await self.aclose()

    async def aclose(self):
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self.closing = True
        await self.stop_active()
        await self.worker.aclose()
        media = getattr(self, "media_worker", None)
        if media is not None:
            await media.aclose()
        reader = self.ingestion.transport if self.ingestion else None
        # Транспорт бота уже закрыт воркером; повторно закрываем только отдельный транспорт читателя.
        if reader is not None and reader is not self.worker.transport and hasattr(reader, "aclose"):
            await reader.aclose()
