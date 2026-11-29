"""Почтальон (postman): дедуп по времени, приоритеты, тихие часы vs инциденты, список «ждёт владельца», ночной дайджест.

Отправка Telegram замокана (`FakeSender`). Таблица `postman_messages` создаётся фикстурой тем же DDL,
что передан сборщику в отчёте (после миграции `CREATE TABLE IF NOT EXISTS` станет холостым).
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text as sql_text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task, TaskWait
from swarmdeck.db.roles import RUNTIME
from swarmdeck.services import approvals, postman, tasks
from swarmdeck.services.owner_settings import NotificationSettings
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=72)
T0 = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)

DDL = (
    """
    CREATE TABLE IF NOT EXISTS postman_messages (
        message_id uuid PRIMARY KEY,
        source text NOT NULL,
        priority text NOT NULL CHECK (priority IN ('alert', 'digest', 'info')),
        incident boolean NOT NULL,
        text text NOT NULL,
        buttons jsonb NOT NULL DEFAULT '[]'::jsonb,
        dedupe_key text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        not_before timestamptz NOT NULL DEFAULT clock_timestamp(),
        sent_at timestamptz,
        sent_ref text,
        attempts integer NOT NULL DEFAULT 0,
        last_error text
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_postman_due ON postman_messages (not_before, created_at) WHERE sent_at IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_postman_dedupe ON postman_messages (source, dedupe_key, created_at DESC)",
    f"GRANT SELECT, INSERT, UPDATE ON postman_messages TO {RUNTIME}",
)


@pytest.fixture
async def postman_schema(owner_engine):
    async with owner_engine.begin() as conn:
        for stmt in DDL:
            await conn.execute(sql_text(stmt))


class FakeSender:
    """Мок отправки TG: журналирует сообщения; первые `fail_times` вызовов падают."""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.sent: list[dict] = []
        self.fail_times = fail_times

    async def __call__(self, text, buttons):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("boom")
        self.sent.append({"text": text, "buttons": buttons})
        return 100 + len(self.sent)


def quiet_settings(start: int | None = 22 * 60, end: int | None = 8 * 60) -> NotificationSettings:
    return NotificationSettings(
        quiet_start_utc_minute=start,
        quiet_end_utc_minute=end,
        owner_utc_offset_minutes=0,
        digest_enabled=False,
        revision=1,
        updated_at="2026-10-17T00:00:00+00:00",
    )


def provider(settings: NotificationSettings):
    async def get(session):
        return settings

    return get


# ---- Чистые функции: тихие часы и формат ---------------------------------------------------------------------


def test_quiet_hours_pure():
    night = datetime(2026, 10, 17, 23, 30, tzinfo=UTC)
    day = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)
    assert postman.quiet_hours_active(22 * 60, 8 * 60, night)
    assert postman.quiet_hours_active(22 * 60, 8 * 60, datetime(2026, 10, 17, 7, 59, tzinfo=UTC))  # через полуночь
    assert not postman.quiet_hours_active(22 * 60, 8 * 60, day)
    assert not postman.quiet_hours_active(None, None, night)
    assert not postman.quiet_hours_active(60, 60, night)  # start == end — «без тихих часов»
    assert postman.quiet_hours_end(8 * 60, night) == datetime(2026, 10, 18, 8, 0, tzinfo=UTC)


def test_format_night_digest_pure():
    stats = postman.NightStats(
        day="2026-10-17", tasks_created=5, tasks_done=3, tasks_failed=1,
        waiting_owner=2, findings_new=4, alerts_sent=1, cost_usd=Decimal("1.23"),
    )
    text = postman.format_night_digest(stats)
    assert "Ночной дайджест · 2026-10-17" in text
    assert "создано 5" in text and "готово 3" in text and "провалено 1" in text
    assert "ждут вас: 2" in text and "находок: 4" in text and "Алертов ушло: 1" in text
    assert "$1.23" in text


# ---- Очередь: дедуп, приоритеты, гигиена ---------------------------------------------------------------------


async def test_dedup_same_alert_within_window(sessionmaker, postman_schema):
    async with transaction(sessionmaker) as session:
        r1 = await postman.enqueue(session, source="sentinel", priority="alert", text="Секрет в логе X", at=T0)
        r2 = await postman.enqueue(
            session, source="sentinel", priority="alert", text="Секрет в логе X", at=T0 + timedelta(minutes=10)
        )
        r3 = await postman.enqueue(
            session, source="sentinel", priority="alert", text="Секрет в логе X", at=T0 + timedelta(minutes=31)
        )
        r4 = await postman.enqueue(  # другой источник — свой счётчик дедупа
            session, source="overseer", priority="alert", text="Секрет в логе X", at=T0 + timedelta(minutes=10)
        )
        r5 = await postman.enqueue(  # другой текст — другой ключ
            session, source="sentinel", priority="alert", text="Другая беда", at=T0 + timedelta(minutes=10)
        )
        r6 = await postman.enqueue(  # окно настраивается: 10 минут вместо 30
            session, source="sentinel", priority="alert", text="Секрет в логе X",
            at=T0 + timedelta(minutes=45), dedup_window=timedelta(minutes=10),
        )
        count = await session.scalar(sql_text("SELECT count(*) FROM postman_messages"))
    assert r1.accepted and r3.accepted and r4.accepted and r5.accepted and r6.accepted
    assert not r2.accepted and r2.duplicate_of == r1.message_id and r2.next_allowed_at is not None
    assert count == 5


async def test_priorities_alert_digest_info(sessionmaker, postman_schema):
    sender = FakeSender()
    worker = postman.PostmanWorker(sessionmaker, sender, settings_provider=provider(quiet_settings(None, None)))
    async with transaction(sessionmaker) as session:
        await postman.enqueue(session, source="s", priority="info", text="инфо", at=T0)
        await postman.enqueue(session, source="s", priority="digest", text="дайджест", at=T0)
        await postman.enqueue(session, source="s", priority="alert", text="алерт", at=T0)
    report = await worker.tick(now=T0 + timedelta(seconds=1))
    assert (report.sent, report.failed) == (3, 0)
    assert [m["text"] for m in sender.sent] == ["алерт", "дайджест", "инфо"]
    async with transaction(sessionmaker) as session:
        left = await session.scalar(sql_text("SELECT count(*) FROM postman_messages WHERE sent_at IS NULL"))
        refs = await session.scalar(sql_text("SELECT count(*) FROM postman_messages WHERE sent_ref IS NOT NULL"))
    assert left == 0 and refs == 3


async def test_quiet_hours_hold_regular_but_incident_goes(sessionmaker, postman_schema):
    sender = FakeSender()
    worker = postman.PostmanWorker(sessionmaker, sender, settings_provider=provider(quiet_settings()))
    async with transaction(sessionmaker) as session:
        await postman.enqueue(session, source="uptime", priority="alert", text="прод лёг", at=T0)  # инцидент по умолчанию
        await postman.enqueue(session, source="s", priority="info", text="тихое", at=T0)
        await postman.enqueue(session, source="s", priority="digest", text="дайджест", at=T0)
        await postman.enqueue(session, source="s", priority="alert", text="важное, но не инцидент", at=T0, incident=False)
    night = datetime(2026, 10, 17, 23, 0, tzinfo=UTC)
    morning = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)
    report = await worker.tick(now=night)
    assert (report.sent, report.deferred_quiet, report.failed) == (1, 3, 0)
    assert [m["text"] for m in sender.sent] == ["прод лёг"]  # ПД-2: инцидент летит без тихих часов
    report = await worker.tick(now=night + timedelta(minutes=30))
    assert report.sent == 0 and report.deferred_quiet == 0  # уже отложены к концу тишины, дёргать нечего
    async with transaction(sessionmaker) as session:
        pending = await session.scalar(sql_text("SELECT count(*) FROM postman_messages WHERE sent_at IS NULL AND not_before = :morning"), {"morning": morning})
    assert pending == 3
    report = await worker.tick(now=morning)
    assert report.sent == 3
    assert {m["text"] for m in sender.sent[1:]} == {"тихое", "дайджест", "важное, но не инцидент"}


async def test_failed_send_retries_with_backoff(sessionmaker, postman_schema):
    sender = FakeSender(fail_times=1)
    worker = postman.PostmanWorker(sessionmaker, sender, settings_provider=provider(quiet_settings(None, None)))
    async with transaction(sessionmaker) as session:
        await postman.enqueue(session, source="s", priority="info", text="дойди", at=T0)
    report = await worker.tick(now=T0 + timedelta(seconds=1))
    assert (report.sent, report.failed) == (0, 1)
    async with transaction(sessionmaker) as session:
        row = (await session.execute(sql_text("SELECT attempts, last_error, not_before FROM postman_messages"))).one()
    assert row.attempts == 1 and row.last_error == "RuntimeError"
    assert row.not_before == T0 + timedelta(seconds=31)  # первая ступень backoff — 30 с
    report = await worker.tick(now=T0 + timedelta(seconds=10))
    assert report.sent == 0  # backoff ещё не вышел
    report = await worker.tick(now=T0 + timedelta(seconds=31))
    assert report.sent == 1 and sender.sent[0]["text"] == "дойди"


async def test_secret_like_fragments_are_cut(sessionmaker, postman_schema):
    key = "sk-proj-" + "a1" * 15
    sender = FakeSender()
    worker = postman.PostmanWorker(sessionmaker, sender, settings_provider=provider(quiet_settings(None, None)))
    async with transaction(sessionmaker) as session:
        await postman.enqueue(session, source="sentinel", priority="alert", text=f"Ключ в логе: {key} — конец", at=T0)
    report = await worker.tick(now=T0 + timedelta(seconds=1))
    assert report.sent == 1
    out = sender.sent[0]["text"]
    assert key not in out and "redacted" in out and "вырезано" in out


async def test_validation_rejects_bad_input(sessionmaker, postman_schema):
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError):
            await postman.enqueue(session, source="bad source!", priority="info", text="x")
        with pytest.raises(SwarmError):
            await postman.enqueue(session, source="s", priority="loud", text="x")
        with pytest.raises(SwarmError):
            await postman.enqueue(session, source="s", priority="info", text="")
        with pytest.raises(SwarmError):  # кнопка без действия
            await postman.enqueue(session, source="s", priority="info", text="x", buttons=[[postman.PostmanButton("t")]])
        with pytest.raises(SwarmError):  # небезопасная ссылка
            await postman.enqueue(
                session, source="s", priority="info", text="x",
                buttons=[[postman.PostmanButton("t", url="javascript:alert(1)")]],
            )


# ---- «Ждёт владельца» и ночной дайджест ----------------------------------------------------------------------


async def test_waiting_list_collect_format_enqueue(sessionmaker, postman_schema):
    async with transaction(sessionmaker) as session:
        snap = await tasks.create_task(session, goal="Исследовать бесплатные модели", created_by=OWNER, role="coder")
        task = await session.get(Task, uuid.UUID(snap.task_id))
        wait_id = uuid.uuid4()
        session.add(
            TaskWait(
                wait_id=wait_id, task_id=task.id, generation=1, reason="owner", question_id=uuid.uuid4(),
                question="Какую СУБД выбрать?",
                choices=[{"choice_id": str(uuid.uuid4()), "label": "Postgres"}, {"choice_id": str(uuid.uuid4()), "label": "SQLite"}],
            )
        )
        task.state = "waiting"
        task.wait_id = wait_id
        task.wait_generation = 1
        await approvals.create_approval(
            session, owner_id=OWNER,
            target=approvals.ActionTarget(ApprovalKind.deploy, uuid.uuid4(), 1, "sha256:" + "ab" * 32),
            ttl=timedelta(hours=1),
        )
        await session.execute(
            sql_text(
                "INSERT INTO claim_attempts (claim_id, owner_id, finding_id, route, state, reasons)"
                " VALUES (:id, :o, :f, 'owner_only', 'waiting_owner', ARRAY['капча'])"
            ),
            {"id": uuid.uuid4(), "o": OWNER, "f": uuid.uuid4()},
        )
        items = await postman.collect_waiting_owner(session)
        assert [i.kind for i in items] == ["question", "approval", "claim"]
        assert items[0].choices == ("Postgres", "SQLite")
        res = await postman.enqueue_waiting_list(session, at=T0)
        again = await postman.enqueue_waiting_list(session, at=T0 + timedelta(hours=1))  # тот же день — дедуп
    assert res.accepted and not again.accepted
    sender = FakeSender()
    worker = postman.PostmanWorker(sessionmaker, sender, settings_provider=provider(quiet_settings(None, None)))
    report = await worker.tick(now=T0 + timedelta(seconds=1))
    assert report.sent == 1
    message = sender.sent[0]
    assert "Ждёт вас: 3" in message["text"]
    assert "Какую СУБД выбрать?" in message["text"] and "выкладка" in message["text"] and "капча" in message["text"]
    buttons = message["buttons"]
    assert [b.text for b in buttons[0]] == ["Postgres", "SQLite"]
    assert buttons[0][0].callback_data.startswith("postman:q:")
    assert buttons[1][0].callback_data.startswith("postman:open:approval:")
    assert buttons[2][0].callback_data.startswith("postman:open:claim:")


async def test_waiting_list_empty_is_not_sent(sessionmaker, postman_schema):
    async with transaction(sessionmaker) as session:
        res = await postman.enqueue_waiting_list(session, at=T0)
    assert not res.accepted and res.message_id is None


async def test_night_digest_collect_format_send(sessionmaker, postman_schema):
    today = datetime.now(UTC).date()
    async with transaction(sessionmaker) as session:
        one = await tasks.create_task(session, goal="Первая задача", created_by=OWNER)
        await tasks.create_task(session, goal="Вторая задача", created_by=OWNER)
        done_task = await session.get(Task, uuid.UUID(one.task_id))
        done_task.state = "done"
        done_task.result_outcome = "completed"  # ck_tasks_terminal: терминальное состояние требует исход
        await session.execute(
            sql_text("INSERT INTO swarm_alerts (id, kind, key, text, sent_at) VALUES (:id, 'k', 'k', 'текст', clock_timestamp())"),
            {"id": uuid.uuid4()},
        )
        stats = await postman.collect_night_stats(session, day=today)
        assert stats.tasks_created == 2 and stats.tasks_done == 1 and stats.tasks_failed == 0
        assert stats.alerts_sent == 1 and stats.findings_new == 0 and stats.cost_usd == 0
        res = await postman.enqueue_night_digest(session, day=today, at=T0)
        again = await postman.enqueue_night_digest(session, day=today, at=T0 + timedelta(hours=1))
    assert res.accepted and not again.accepted  # один дайджест на сутки
    sender = FakeSender()
    worker = postman.PostmanWorker(sessionmaker, sender, settings_provider=provider(quiet_settings(None, None)))
    report = await worker.tick(now=T0 + timedelta(seconds=1))
    assert report.sent == 1
    out = sender.sent[0]["text"]
    assert f"Ночной дайджест · {today.isoformat()}" in out
    assert "создано 2" in out and "готово 1" in out and "Алертов ушло: 1" in out
