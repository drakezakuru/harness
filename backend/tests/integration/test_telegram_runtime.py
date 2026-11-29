"""Рабочий цикл Telegram: входящие, расписания, пауза, закрытие. Только подставной транспорт, отправка выключена."""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select
from test_orchestrator import boot
from test_telegram_integration import OWNER, FakeTransport

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import SystemControl, Task
from swarmdeck.core.models.telegram import TelegramAssignment
from swarmdeck.core.models.telegram_runtime import (
    TelegramInbox,
    TelegramSchedule,
    TelegramScheduleRun,
)
from swarmdeck.services import telegram as svc
from swarmdeck.services.telegram_runtime import (
    DurableUpdateHandler,
    TelegramRuntime,
    TelegramRuntimeFlags,
    create_schedule,
)
from swarmdeck.services.telegram_worker import TelegramWorker
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
CHAT = "-100555"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def route(sm, *, username="swarmbot", bot_enabled=True, chat_enabled=True):
    async with transaction(sm) as session:
        bot = await svc.register(session, OWNER, dto.RegistryInput(kind="bot", label="Бот", settings={"username": f"@{username}"}, enabled=bot_enabled))
        chat = await svc.register(session, OWNER, dto.RegistryInput(kind="entity", label="Чат", parent_id=bot.id, remote_id=CHAT, enabled=chat_enabled))
    return bot, chat


def update(update_id, text, *, chat=CHAT, from_bot=False, reply_to="", key="message"):
    message = {"message_id": update_id * 10, "chat": {"id": int(chat)}, "text": text, "from": {"is_bot": from_bot}}
    if reply_to:
        message["reply_to_message"] = {"from": {"username": reply_to}}
    return {"update_id": update_id, "kind": key, key: message}


async def store(sm, bot, *updates):
    handler = DurableUpdateHandler()
    async with transaction(sm) as session:
        for item in updates:
            await handler.handle(session, OWNER, bot.id, item)


async def runtime(sm, *, flags=TelegramRuntimeFlags(), ingestion=None):
    worker = TelegramWorker(sm, FakeTransport())
    return TelegramRuntime(sm, OWNER, worker, worker.transport, ingestion=ingestion, flags=flags)


async def rows(sm, model):
    async with transaction(sm) as session:
        return list((await session.execute(select(model))).scalars())


async def test_the_handler_stores_a_redacted_bounded_payload_once_and_skips_unsupported_updates(sessionmaker):
    bot, _ = await route(sessionmaker)
    secret = "sk-" + "Ab3dE6gH" * 5
    await store(sessionmaker, bot, update(1, f"@swarmbot ключ {secret}"), update(1, "дубль того же update_id"), {"update_id": 2, "poll": {"id": "x"}},
                {"update_id": 3, "edited_channel_post": {"message_id": 3, "chat": {"id": int(CHAT)}, "caption": "подпись " + "я" * 5000}})
    stored = {row.update_id: row for row in await rows(sessionmaker, TelegramInbox)}
    assert set(stored) == {1, 3}  # опрос без сообщения не сохранён, дубль не перезаписал
    assert secret not in stored[1].payload["text"] and "дубль" not in stored[1].payload["text"]
    assert len(stored[3].payload["text"]) == 4096 and stored[3].payload["text"].startswith("подпись")


async def test_only_a_mention_or_a_reply_in_an_enabled_chat_from_a_human_creates_a_draft_task_and_assignment(sessionmaker):
    await boot(sessionmaker)
    bot, chat = await route(sessionmaker)
    await store(sessionmaker, bot, update(1, "@SwarmBot привет"), update(2, "просто текст"), update(3, "ответ", reply_to="SwarmBot"),
                update(4, "@swarmbot от бота", from_bot=True), update(5, "@swarmbot в чужом чате", chat="-100999"), update(6, ""))
    await (await runtime(sessionmaker)).process_inbox()
    state = {row.update_id: row.state for row in await rows(sessionmaker, TelegramInbox)}
    assert state == {1: "task_created", 2: "ignored", 3: "task_created", 4: "ignored", 5: "ignored", 6: "ignored"}
    assignments = await rows(sessionmaker, TelegramAssignment)
    assert len(assignments) == 2 and all(a.actions == ["chat", "draft"] and a.targets == [str(chat.id)] for a in assignments)
    tasks = await rows(sessionmaker, Task)
    assert len(tasks) == 2 and all("подготовь ответ как черновик, а не отправку" in t.goal for t in tasks)
    await (await runtime(sessionmaker)).process_inbox()  # повтор: обработанное не создаёт задач заново
    assert len(await rows(sessionmaker, Task)) == 2


async def test_a_bot_without_a_username_never_triggers(sessionmaker):
    await boot(sessionmaker)
    bot, _ = await route(sessionmaker, username="")
    await store(sessionmaker, bot, update(1, "@ привет"))
    await (await runtime(sessionmaker)).process_inbox()
    assert [row.state for row in await rows(sessionmaker, TelegramInbox)] == ["ignored"] and await rows(sessionmaker, Task) == []


async def test_schedules_are_created_idempotently_per_subject_and_reject_a_different_setting_or_wrong_subject(sessionmaker):
    bot, chat = await route(sessionmaker)

    def data(kind, subject, **changes):
        return dto.ScheduleInput(**{"kind": kind, "subject_id": subject, "interval_seconds": 3600, "enabled": False, **changes})

    async with transaction(sessionmaker) as session:
        first = await create_schedule(session, OWNER, data("draft", chat.id))
    async with transaction(sessionmaker) as session:
        again = await create_schedule(session, OWNER, data("draft", chat.id))
    assert again.id == first.id and len(await rows(sessionmaker, TelegramSchedule)) == 1
    for bad, code in ((data("draft", chat.id, interval_seconds=60), ErrorCode.state_conflict), (data("draft", chat.id, enabled=True), ErrorCode.state_conflict),
                      (data("watch", chat.id), ErrorCode.validation_error), (data("draft", bot.id), ErrorCode.validation_error)):
        async with transaction(sessionmaker) as session:
            with pytest.raises(SwarmError) as error:
                await create_schedule(session, OWNER, bad)
        assert error.value.code is code
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as error:
            await create_schedule(session, uuid.UUID(int=1), data("draft", chat.id))  # чужой владелец
    assert error.value.code is ErrorCode.not_found


async def enabled_schedule(sm, kind, subject_id, *, interval=3600):
    async with transaction(sm) as session:
        row = TelegramSchedule(id=uuid.uuid4(), owner_id=OWNER, kind=kind, subject_id=subject_id, interval_seconds=interval, enabled=True)
        session.add(row)
    return row.id


async def test_a_due_draft_schedule_makes_one_draft_only_task_and_moves_the_next_due_time_forward(sessionmaker):
    await boot(sessionmaker)
    _, chat = await route(sessionmaker)
    schedule_id = await enabled_schedule(sessionmaker, "draft", chat.id)
    runtime_ = await runtime(sessionmaker, flags=TelegramRuntimeFlags(drafts=True))
    await runtime_.schedule_tick()
    await runtime_.schedule_tick()  # следующий срок в будущем: второй задачи нет
    (run,) = await rows(sessionmaker, TelegramScheduleRun)
    (assignment,) = await rows(sessionmaker, TelegramAssignment)
    async with transaction(sessionmaker) as session:
        schedule = await session.get(TelegramSchedule, schedule_id)
        now = await svc.clock(session)
    assert run.status == "task_created" and run.task_id == assignment.task_id and assignment.actions == ["draft"]
    assert schedule.revision == 2 and schedule.last_status == "task_created" and schedule.next_due_at > now


async def test_schedules_of_a_switched_off_kind_or_a_disabled_subject_are_skipped(sessionmaker):
    await boot(sessionmaker)
    _, chat = await route(sessionmaker)
    off_chat = (await route(sessionmaker, chat_enabled=False))[1]
    await enabled_schedule(sessionmaker, "draft", chat.id)
    await enabled_schedule(sessionmaker, "draft", off_chat.id)
    await (await runtime(sessionmaker, flags=TelegramRuntimeFlags(drafts=False))).schedule_tick()
    assert await rows(sessionmaker, TelegramScheduleRun) == []  # флаг выключен
    await (await runtime(sessionmaker, flags=TelegramRuntimeFlags(drafts=True))).schedule_tick()
    assert len(await rows(sessionmaker, TelegramScheduleRun)) == 1  # выключенный чат пропущен


class Ingestion:
    def __init__(self, result=None, error=None, wait=None):
        self.result, self.error, self.wait, self.transport, self.calls = result, error, wait, None, []

    async def collect(self, owner_id, source_id):
        self.calls.append(source_id)
        if self.wait is not None:
            await self.wait.wait()
        if self.error:
            raise self.error
        return self.result


async def source(sm):
    bot, _ = await route(sm)
    async with transaction(sm) as session:
        return await svc.register(session, OWNER, dto.RegistryInput(kind="source", label="Канал", parent_id=bot.id, remote_id="-100777", enabled=True))


async def test_a_watch_schedule_records_the_result_the_error_type_or_that_nothing_is_configured(sessionmaker):
    await boot(sessionmaker)
    for ingestion, expected in ((Ingestion(result={"status": "completed"}), "completed"), (Ingestion(error=ValueError("x")), "ValueError"), (None, "unconfigured")):
        subject = await source(sessionmaker)  # новый источник и расписание на каждый случай: рабочая роль строки не удаляет
        schedule_id = await enabled_schedule(sessionmaker, "watch", subject.id)
        runtime_ = await runtime(sessionmaker, flags=TelegramRuntimeFlags(watch=True), ingestion=ingestion)
        await runtime_.schedule_tick()
        await asyncio.gather(*list(runtime_.active))
        runs = [row for row in await rows(sessionmaker, TelegramScheduleRun) if row.schedule_id == schedule_id]
        async with transaction(sessionmaker) as session:
            assert [r.status for r in runs] == [expected] and (await session.get(TelegramSchedule, schedule_id)).last_status == expected


async def test_a_running_watch_is_started_once_per_schedule_and_cancelled_as_interrupted_on_pause(sessionmaker):
    await boot(sessionmaker)
    subject = await source(sessionmaker)
    await enabled_schedule(sessionmaker, "watch", subject.id, interval=60)
    gate = asyncio.Event()
    ingestion = Ingestion(result={"status": "completed"}, wait=gate)
    runtime_ = await runtime(sessionmaker, flags=TelegramRuntimeFlags(watch=True), ingestion=ingestion)
    await runtime_.schedule_tick()
    await asyncio.sleep(0.05)
    assert len(runtime_.active) == 1 and ingestion.calls == [subject.id]
    runtime_.spawn("watch:" + next(iter(runtime_.active)).telegram_key.split(":")[1], asyncio.sleep(0))  # тот же ключ: второй запуск не стартует
    assert len(runtime_.active) == 1
    async with transaction(sessionmaker) as session:
        (await session.get(SystemControl, 1)).paused = True
    await runtime_.tick()  # пауза: активная работа отменена
    assert runtime_.active == set()
    (run,) = await rows(sessionmaker, TelegramScheduleRun)
    assert run.status == "interrupted"


async def test_start_marks_runs_left_running_by_a_previous_process_as_interrupted(sessionmaker):
    await boot(sessionmaker)
    _, chat = await route(sessionmaker)
    schedule_id = await enabled_schedule(sessionmaker, "draft", chat.id)
    async with transaction(sessionmaker) as session:
        await session.execute(func.now())
        session.add(TelegramScheduleRun(schedule_id=schedule_id, due_at=await svc.clock(session), status="running"))
    runtime_ = await runtime(sessionmaker)
    await runtime_.start()
    assert [row.status for row in await rows(sessionmaker, TelegramScheduleRun)] == ["interrupted"]
    await runtime_.aclose()
    await runtime_.aclose()  # повторное закрытие безопасно
    assert runtime_.closing is True


async def test_a_tick_with_all_switches_off_does_nothing_but_the_worker_and_a_restore_counts_as_pause(sessionmaker):
    await boot(sessionmaker)
    bot, _ = await route(sessionmaker)
    await store(sessionmaker, bot, update(1, "@swarmbot привет"))
    runtime_ = await runtime(sessionmaker)  # все флаги выключены
    await runtime_.tick()
    assert [row.state for row in await rows(sessionmaker, TelegramInbox)] == ["pending"] and runtime_.worker.transport.calls == []
    async with transaction(sessionmaker) as session:
        (await session.get(SystemControl, 1)).restore_id = uuid.uuid4()
    await runtime_.tick()  # восстановление: опрос и расписания не работают
    assert await rows(sessionmaker, TelegramScheduleRun) == []
    await runtime_.aclose()


async def test_the_run_loop_swallows_a_refused_tick_and_stops_when_closed(sessionmaker):
    runtime_ = await runtime(sessionmaker)
    ticks = []

    async def tick():
        ticks.append(1)
        if len(ticks) == 1:
            raise SwarmError(ErrorCode.system_paused)
        runtime_.closing = True

    runtime_.tick = tick
    await asyncio.wait_for(runtime_.run(), timeout=10)
    assert len(ticks) == 2 and runtime_._closed is True
