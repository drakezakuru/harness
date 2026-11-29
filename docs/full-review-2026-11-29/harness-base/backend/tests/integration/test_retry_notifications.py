"""Real task lifecycle -> transactional outbox -> mock Telegram; no external sends."""

import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.bot.delivery import DeliveryWorker, render
from swarmdeck.bot.transport import TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.services import events, leases, outbox, reviews, tasks
from swarmdeck.testing.factories import digest
from swarmdeck.testing.runs import start_run
from swarmdeck.testing.telegram import OWNER_CHAT, TOKEN, Telegram
from swarmdeck.wire.c08_outbox import Consumer

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=71)


def worker_for(sessionmaker, telegram):
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    return DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=OWNER)


async def finish(sessionmaker, task_id, run_id, token, *, outcome="failed"):
    async with transaction(sessionmaker) as session:
        snapshot = await tasks.get_task_snapshot(session, task_id)
        return await tasks.finish_task(
            session, task_id, run_id=run_id, run_token=token, expected_revision=snapshot.revision,
            outcome=outcome, summary="Синтетический отказ" if outcome == "failed" else "Частично: нет разрешённого бесплатного источника",
            reason="synthetic_error" if outcome == "failed" else None,
            limitations=[] if outcome == "failed" else ["forbidden"],
        )


async def rows(owner_sessionmaker, task_id, revision):
    async with transaction(owner_sessionmaker) as session:
        return (await session.execute(text(
            "SELECT e.event_id, e.type, d.consumer, d.state, d.remote_message_ref "
            "FROM outbox_events e JOIN outbox_deliveries d USING(event_id) "
            "WHERE e.entity_type='task' AND e.entity_id=:id AND e.entity_revision=:rev "
            "ORDER BY e.occurred_at,e.event_id,d.consumer"
        ), {"id": uuid.UUID(task_id), "rev": int(revision)})).all()


@pytest.mark.parametrize("outcome", ["failed", "partial"])
async def test_retry_retains_original_audit_without_resending_original_result(sessionmaker, owner_sessionmaker, outcome):
    run = await start_run(sessionmaker, owner_id=OWNER)
    original = await finish(sessionmaker, run.task_id, run.run_id, run.run_token)
    telegram = Telegram()
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 1

    # Deliberately restart the worker: no in-memory dedupe can hide the original bug.
    async with transaction(sessionmaker) as session:
        retry = await tasks.retry_task(session, original.task_id, expected_revision=original.revision)
        unchanged = await tasks.get_task_snapshot(session, original.task_id)
        result = await tasks.get_task_result(session, original.task_id)
    assert unchanged == original and result.reason == "synthetic_error"
    assert retry.retry_of == original.task_id and retry.active_run_id is None
    original_rows = await rows(owner_sessionmaker, original.task_id, original.revision)
    # state_changed + finished still have both consumers. retry_created remains JSONL-only.
    assert sum(row.consumer == "telegram" for row in original_rows) == 2
    assert sum(row.consumer == "jsonl" for row in original_rows) == 3
    assert {row.type for row in original_rows} == {"task.changed"}  # C08 unchanged
    async with transaction(owner_sessionmaker) as session:
        feed = (await session.execute(text(
            "SELECT entity_revision, payload FROM feed_events WHERE entity_id=:id ORDER BY seq"
        ), {"id": uuid.UUID(original.task_id)})).all()
    assert feed[-1].entity_revision == int(original.revision)
    assert feed[-1].payload == {"invalidate": True, "reason": "changed"}
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
    assert len(telegram.sent("sendMessage")) == 1

    async with transaction(sessionmaker) as session:
        started = await leases.start_task(
            session, retry.task_id, expected_revision=retry.revision, holder_id=run.holder_id,
            prompt_bundle_id=uuid.uuid4(), adapter_digest=digest("retry-notification-test"), capabilities=[],
        )
        await leases.heartbeat(session, started.run_token)
    settled = await finish(sessionmaker, retry.task_id, started.run_id, started.run_token, outcome=outcome)
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 1
    messages = telegram.sent("sendMessage")
    assert len(messages) == 2
    assert original.task_id[:8] in messages[0]["text"] and "не удалась" in messages[0]["text"]
    assert retry.task_id[:8] in messages[1]["text"]
    assert ("не удалась" if outcome == "failed" else "готово частично") in messages[1]["text"]
    assert settled.result_outcome.value == outcome
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0


async def test_delayed_failure_sibling_is_deduped_after_restart_and_retry_creation(sessionmaker, owner_sessionmaker, monkeypatch):
    from swarmdeck.bot import delivery

    run = await start_run(sessionmaker, owner_id=OWNER)
    telegram = Telegram()
    await worker_for(sessionmaker, telegram).tick()  # earlier queued/running events acknowledged, not sent
    assert telegram.sent("sendMessage") == []
    original = await finish(sessionmaker, run.task_id, run.run_id, run.run_token)
    monkeypatch.setattr(delivery, "BATCH", 1)
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 1
    async with transaction(sessionmaker) as session:
        await tasks.retry_task(session, original.task_id, expected_revision=original.revision)
    # The second real finish event was never claimed before this new worker.
    for _ in range(3):
        assert (await worker_for(sessionmaker, telegram).tick()).sent == 0
    assert len(telegram.sent("sendMessage")) == 1
    original_rows = await rows(owner_sessionmaker, original.task_id, original.revision)
    refs = [row.remote_message_ref for row in original_rows if row.consumer == "telegram"]
    assert len(refs) == 2 and refs.count("skipped") == 1
    assert all(row.state == "delivered" for row in original_rows if row.consumer == "telegram")


async def test_failed_send_is_not_a_dedupe_receipt_and_delivery_retry_survives_restart(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    original = await finish(sessionmaker, run.task_id, run.run_id, run.run_token)
    telegram = Telegram()
    telegram.fail["sendMessage"] = httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 3}})
    report = await worker_for(sessionmaker, telegram).tick()
    assert report.sent == 0 and report.failed == 2
    original_rows = await rows(owner_sessionmaker, original.task_id, original.revision)
    assert all(row.remote_message_ref is None for row in original_rows)
    async with transaction(sessionmaker) as session:
        await tasks.retry_task(session, original.task_id, expected_revision=original.revision)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE outbox_deliveries SET available_at=now()-interval '1 second' WHERE state='pending'"))
    telegram.fail.clear()
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 1
    # Creation of a retry must not suppress the original failure that was never delivered.
    assert original.task_id[:8] in telegram.sent("sendMessage")[-1]["text"]
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 0


@pytest.mark.parametrize("prior", ["skipped", "null", "inflight", "failed", "jsonl", "log"])
async def test_only_successful_telegram_state_delivery_suppresses_terminal_result(sessionmaker, owner_sessionmaker, prior):
    run = await start_run(sessionmaker, owner_id=OWNER)
    original = await finish(sessionmaker, run.task_id, run.run_id, run.run_token)
    if prior == "log":
        async with transaction(sessionmaker) as session:
            await events.emit(session, events.DomainEvent(
                event_type="log.appended", entity_type="task", entity_id=uuid.UUID(original.task_id),
                entity_revision=int(original.revision), correlation_id=uuid.uuid4(),
                payload={"level": "info", "message": "Синтетическая запись", "service": "test"},
            ))
    async with transaction(sessionmaker) as session:
        claims = await outbox.claim(session, Consumer.telegram)
    terminal = [c for c in claims if c.event.entity_ref.id == original.task_id and c.event.entity_revision == original.revision and c.event.event_type == "task.changed"]
    assert len(terminal) == 2
    candidate, earlier = terminal
    if prior == "log":
        earlier = next(c for c in claims if c.event.event_type == "log.appended")
    if prior == "jsonl":
        async with transaction(sessionmaker) as session:
            jsonl = await outbox.claim(session, Consumer.jsonl)
            earlier = next(c for c in jsonl if c.event.entity_revision == original.revision and c.event.entity_ref.id == original.task_id)
    if prior == "failed":
        async with transaction(sessionmaker) as session:
            await outbox.fail(session, earlier, error_code="dependency_unavailable")
    elif prior != "inflight":
        async with transaction(sessionmaker) as session:
            await outbox.ack(session, earlier, remote_message_ref="skipped" if prior == "skipped" else None if prior == "null" else f"{OWNER_CHAT}:123")
    if prior == "log":
        # A successfully delivered task-scoped log is not a terminal notification receipt.
        async with transaction(sessionmaker) as session:
            assert await render(session, earlier.event, owner_id=OWNER) is None
    async with transaction(sessionmaker) as session:
        rendered = await render(session, candidate.event, owner_id=OWNER)
    assert rendered is not None and "не удалась" in rendered.text


async def test_same_task_new_terminal_revision_is_not_suppressed_by_prior_receipt_or_memory(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    original = await finish(sessionmaker, run.task_id, run.run_id, run.run_token)
    telegram = Telegram()
    worker = worker_for(sessionmaker, telegram)
    assert (await worker.tick()).sent == 1
    # Review decisions legitimately touch a terminal task without changing its state.
    async with transaction(sessionmaker) as session:
        task = await session.get(Task, uuid.UUID(original.task_id))
        await reviews._touch(session, task)
        assert task.state == "failed" and task.revision == int(original.revision) + 1
    assert (await worker.tick()).sent == 1
    assert len(telegram.sent("sendMessage")) == 2
    assert all(original.task_id[:8] in message["text"] for message in telegram.sent("sendMessage"))


async def test_task_log_does_not_render_terminal_result(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    original = await finish(sessionmaker, run.task_id, run.run_id, run.run_token)
    async with transaction(sessionmaker) as session:
        await events.emit(session, events.DomainEvent(
            event_type="log.appended", entity_type="task", entity_id=uuid.UUID(original.task_id),
            entity_revision=int(original.revision), correlation_id=uuid.uuid4(),
            payload={"level": "info", "message": "Синтетическая запись", "service": "test"},
        ))
    telegram = Telegram()
    assert (await worker_for(sessionmaker, telegram).tick()).sent == 1
    assert len(telegram.sent("sendMessage")) == 1
