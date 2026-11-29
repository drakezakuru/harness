"""TG-06: доставка уведомлений из outbox в личку владельца: текст, пропуск ненужного, устаревшее, повтор при 429 (PostgreSQL)."""

import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.services import events, system, tasks
from swarmdeck.testing.telegram import OWNER_CHAT, TOKEN, Telegram

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=71)


def worker_for(sessionmaker, telegram):
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    return DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=OWNER)


async def states(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        rows = (await session.execute(text("SELECT state, remote_message_ref FROM outbox_deliveries WHERE consumer = 'telegram' ORDER BY event_id"))).all()
    return [tuple(r) for r in rows]


async def drain(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE outbox_deliveries SET state = 'delivered' WHERE consumer = 'telegram'"))


async def test_a_cancelled_task_is_announced_and_a_queued_one_is_not(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        queued = await tasks.create_task(session, goal="Синтетическая задача", created_by=OWNER)
    telegram = Telegram()
    worker = worker_for(sessionmaker, telegram)
    report = await worker.tick()
    assert (report.sent, report.skipped) == (0, 1) and telegram.sent("sendMessage") == []  # «в очереди» — не повод беспокоить

    async with transaction(sessionmaker) as session:
        await tasks.cancel_task(session, queued.task_id, expected_revision=(await tasks.get_task_snapshot(session, queued.task_id)).revision)
    report = await worker.tick()
    sent = telegram.sent("sendMessage")
    assert report.sent == 1 and len(sent) == 1 and sent[0]["chat_id"] == OWNER_CHAT and "отменена" in sent[0]["text"]
    assert queued.task_id[:8] in sent[0]["text"]
    assert {state for state, _ in await states(owner_sessionmaker)} == {"delivered"}


async def test_a_stale_pause_is_not_announced_but_a_current_one_is(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        paused = await system.pause_system(session, expected_revision=control.revision, reason="Остановка <владельцем>")
    async with transaction(sessionmaker) as session:
        await system.resume_system(session, expected_revision=paused.revision)
    telegram = Telegram()
    report = await worker_for(sessionmaker, telegram).tick()
    sent = telegram.sent("sendMessage")
    # пауза уже снята владельцем: событие устарело, писать нечего
    assert report.sent == 0 and report.skipped >= 1 and sent == []


async def test_a_current_pause_is_announced_with_its_reason(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="Остановка владельцем")
    telegram = Telegram()
    report = await worker_for(sessionmaker, telegram).tick()
    sent = telegram.sent("sendMessage")
    assert report.sent == 1 and "на паузе" in sent[0]["text"] and "Остановка владельцем" in sent[0]["text"]


async def test_markup_in_dynamic_text_is_escaped(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="<b>x</b> & <script>")
    telegram = Telegram()
    await worker_for(sessionmaker, telegram).tick()
    body = telegram.sent("sendMessage")[0]["text"]
    assert "&lt;b&gt;x&lt;/b&gt; &amp; &lt;script&gt;" in body and "<script>" not in body


async def test_rate_limit_keeps_the_event_for_a_later_retry_and_never_loses_it(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="стоп")
    telegram = Telegram()
    telegram.fail["sendMessage"] = httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 3}})
    worker = worker_for(sessionmaker, telegram)
    report = await worker.tick()
    assert report.failed == 1 and report.sent == 0
    rows = await states(owner_sessionmaker)
    assert rows and all(state == "pending" for state, _ in rows)
    assert (await worker.tick()).sent == 0  # backoff: сразу не повторяется

    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE outbox_deliveries SET available_at = now() - interval '1 second' WHERE state = 'pending'"))
    telegram.fail.clear()
    assert (await worker.tick()).sent == 1


async def test_an_event_for_a_vanished_entity_is_acknowledged_without_sending(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        await events.emit(
            session,
            events.DomainEvent(
                event_type="task.changed", entity_type="task", entity_id=uuid.uuid4(), entity_revision=1,
                correlation_id=uuid.uuid4(), payload={"invalidate": True, "reason": "changed"},
            ),
        )
    telegram = Telegram()
    report = await worker_for(sessionmaker, telegram).tick()
    assert (report.sent, report.skipped) == (0, 1) and telegram.sent("sendMessage") == []


async def test_a_task_stuck_in_the_queue_is_reported_with_a_coarse_reason(sessionmaker, owner_sessionmaker):
    from datetime import timedelta

    from swarmdeck.services import preemption

    async with transaction(sessionmaker) as session:
        queued = await tasks.create_task(session, goal="Синтетическая задача", created_by=OWNER)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE tasks SET queued_at = now() - interval '2 hours' WHERE id = :id"), {"id": uuid.UUID(queued.task_id)})
    telegram = Telegram()
    worker = worker_for(sessionmaker, telegram)
    await worker.tick()  # события создания: в очереди недавно, сообщать нечего
    assert telegram.sent("sendMessage") == []
    assert len(await preemption.alert_starving(sessionmaker, alert_after=timedelta(minutes=30))) == 1
    await worker.tick()
    sent = telegram.sent("sendMessage")
    assert len(sent) == 1 and "давно ждёт запуска" in sent[0]["text"] and queued.task_id[:8] in sent[0]["text"]



async def _quiet_now(sessionmaker):
    from datetime import UTC, datetime

    from swarmdeck.services import owner_settings

    minute = datetime.now(UTC).hour * 60 + datetime.now(UTC).minute
    async with transaction(sessionmaker) as session:
        current = await owner_settings.get_notifications(session)
        await owner_settings.set_notifications(
            session, quiet_start_utc_minute=(minute - 120) % 1440, quiet_end_utc_minute=(minute + 120) % 1440,
            owner_utc_offset_minutes=0, digest_enabled=False, expected_revision=int(current.revision), actor_id=OWNER,
        )


async def test_quiet_hours_hold_back_ordinary_messages_but_not_a_pause(sessionmaker, owner_sessionmaker):
    await _quiet_now(sessionmaker)
    async with transaction(sessionmaker) as session:
        created = await tasks.create_task(session, goal="Синтетическая задача", created_by=OWNER)
    async with transaction(sessionmaker) as session:
        await tasks.cancel_task(session, created.task_id, expected_revision=(await tasks.get_task_snapshot(session, created.task_id)).revision)
    telegram = Telegram()
    worker = worker_for(sessionmaker, telegram)
    await worker.tick()
    assert telegram.sent("sendMessage") == []  # «задача отменена» ждёт конца тихих часов

    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="СТОП ночью")
    await worker.tick()
    texts = [m["text"] for m in telegram.sent("sendMessage")]
    assert len(texts) == 1 and "на паузе" in texts[0] and "СТОП ночью" in texts[0]


async def test_spend_limit_alert_ignores_quiet_hours_and_repeats_only_after_the_state_changes(sessionmaker, owner_sessionmaker, monkeypatch):
    from swarmdeck.bot import delivery as delivery_module
    from swarmdeck.services import budget, budget_admin

    monkeypatch.setattr(delivery_module, "BUDGET_CHECK_EVERY", 0.0)
    await _quiet_now(sessionmaker)

    async def set_limit(limit):
        async with transaction(sessionmaker) as session:
            policy = await budget.get_budget_policy(session, "paid_global")
            await budget_admin.set_policy(session, "paid_global", expected_revision=int(policy.revision), limit_usd=limit, enabled=True)

    telegram = Telegram()
    worker = worker_for(sessionmaker, telegram)
    await set_limit("0")
    await worker.tick()
    await worker.tick()
    texts = [m["text"] for m in telegram.sent("sendMessage")]
    assert len(texts) == 1 and "Лимит расхода достигнут" in texts[0]

    await set_limit("5")
    await worker.tick()
    assert len(telegram.sent("sendMessage")) == 1  # лимит поднят: тишина
    await set_limit("0")
    await worker.tick()
    assert len(telegram.sent("sendMessage")) == 2  # снова исчерпан: новое сообщение


async def test_escalation_from_exhausted_to_blocked_is_announced_again(sessionmaker, owner_sessionmaker, monkeypatch):
    from swarmdeck.bot import delivery as delivery_module

    monkeypatch.setattr(delivery_module, "BUDGET_CHECK_EVERY", 0.0)
    async with transaction(sessionmaker) as session:
        from swarmdeck.services import budget, budget_admin

        policy = await budget.get_budget_policy(session, "paid_global")
        await budget_admin.set_policy(session, "paid_global", expected_revision=int(policy.revision), limit_usd="0", enabled=True)
    telegram = Telegram()
    worker = worker_for(sessionmaker, telegram)
    await worker.tick()
    assert [("потрачено" in m["text"]) for m in telegram.sent("sendMessage")] == [True]
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE budget_locks SET blocked = true WHERE scope = 'paid_global'"))
    await worker.tick()
    await worker.tick()
    texts = [m["text"] for m in telegram.sent("sendMessage")]
    assert len(texts) == 2 and "учёт заблокирован" in texts[1]


async def _several_finished_tasks(sessionmaker, count, goal="Синтетическая задача"):
    ids = []
    for _ in range(count):
        async with transaction(sessionmaker) as session:
            created = await tasks.create_task(session, goal=goal, created_by=OWNER)
        async with transaction(sessionmaker) as session:
            snap = await tasks.get_task_snapshot(session, created.task_id)
            await tasks.cancel_task(session, created.task_id, expected_revision=snap.revision)
        ids.append(created.task_id)
    return ids


async def test_a_digest_that_does_not_fit_one_message_carries_the_rest_over_instead_of_losing_it(sessionmaker, owner_sessionmaker, monkeypatch):
    from swarmdeck.bot import delivery as delivery_module

    monkeypatch.setattr(delivery_module, "DIGEST_LIMIT", 700)  # вместо 25 длинных уведомлений: тесный предел
    await _quiet_now(sessionmaker)
    await _several_finished_tasks(sessionmaker, 8)
    telegram = Telegram()
    worker = worker_for(sessionmaker, telegram)
    await worker.tick()  # тихие часы: всё отложено
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE owner_settings SET quiet_start_utc_minute = NULL, quiet_end_utc_minute = NULL, digest_enabled = true"))
        await session.execute(text("UPDATE outbox_deliveries SET available_at = now() - interval '1 minute' WHERE consumer = 'telegram'"))
    for _ in range(4):
        await worker.tick()
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("UPDATE outbox_deliveries SET available_at = now() - interval '1 minute' WHERE consumer = 'telegram' AND state <> 'delivered'"))
    shown = sum(m["text"].count("•") for m in telegram.sent("sendMessage"))
    assert shown == 8 and len(telegram.sent("sendMessage")) >= 2  # ни одно уведомление не потеряно, разбито на несколько сообщений
    assert all(len(m["text"]) <= 700 + 100 for m in telegram.sent("sendMessage"))
    assert {state for state, _ in await states(owner_sessionmaker)} == {"delivered"}
