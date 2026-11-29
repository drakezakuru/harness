"""Почтальон: единая точка исходящего Telegram от роя (РОЛИ-2026-10-17, тир 4; ПД-1, ПД-2).

Механика — кодом, без модели (ПД-1): очередь `postman_messages`, дедуп одинаковых сообщений
источника за окно (по умолчанию 30 минут), приоритеты alert > digest > info и тихие часы владельца,
которые НЕ действуют на инцидентные алерты (ПД-2: инцидент летит владельцу сразу). Раз в день —
список «ждёт владельца» одним сообщением с кнопками (вопросы задач, согласования, claim'ы);
ночью — дайджест дня из ведомостей и журнала.

Сервис сети не знает: доставку выполняет `PostmanWorker` через инжектируемый `sender` (в проде —
адаптер к `TelegramApi.send`, в тестах — мок). Тексты — HTML для Bot API; динамические куски
экранируются, а секретоподобные фрагменты вырезает `dontdo.guards.secrets.redact_text`
(B2/B6: значения секретов в чат не уезжают).

Существующий `outbox` (C08) сознательно не расширен: это событийный конвейер «сущность-ревизия»
со своим контрактом WIRE, а почтальону нужны свободный текст, кнопки, приоритет и оконный дедуп
по (source, dedupe_key) — другая форма. Своя узкая таблица держит общий контракт нетронутым.
Таблица заводится миграцией сборщика (DDL — в отчёте агента M); сервисы commit не делают.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from urllib.parse import urlsplit

from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.secrets import redact_text
from swarmdeck.core.db import transaction
from swarmdeck.services import owner_settings
from swarmdeck.services.owner_settings import NotificationSettings
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.postman")

DEFAULT_DEDUP_WINDOW = timedelta(minutes=30)  # «одинаковый алерт не чаще 30 минут»; настраивается параметром
MAX_ATTEMPTS = 8  # дальше сообщение остаётся неотправленным с last_error — видно для разбора, цикл не крутится
TEXT_LIMIT = 4032  # лимит Telegram 4096; запас под пометку о вырезанных фрагментах
LIST_LIMIT = 3900  # список/дайджест держим короче лимита, как в bot/delivery.py
MAX_BATCH = 100
BUTTON_ROWS_LIMIT = 8
BUTTONS_PER_ROW = 4
_BUTTON_TEXT_LIMIT = 64
_BUTTON_DATA_BYTES = 64  # жёсткий лимит Bot API
_BUTTON_URL_LIMIT = 512
_SOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}")
_BACKOFF = (
    timedelta(seconds=30),
    timedelta(minutes=2),
    timedelta(minutes=10),
    timedelta(minutes=30),
    timedelta(hours=2),
)

# Человекочитаемые подписи согласований (та же таблица, что в bot/delivery.py, — держать синхронно).
_APPROVAL_RU = {
    "claim": "забрать оффер",
    "verify_run": "проверка моделей",
    "patch_accept": "принять патч",
    "deploy": "выкладка",
    "secret_export": "выдача секрета",
    "restore_reconcile": "сверка после восстановления",
    "restore_resume": "возобновление после восстановления",
    "revert": "откат",
    "journal_export": "выгрузка журнала",
    "telegram_publish": "публикация поста",
    "telegram_configure": "настройка Telegram",
}


class Priority(StrEnum):
    """Приоритет очереди: alert > digest > info (ПД-1)."""

    alert = "alert"
    digest = "digest"
    info = "info"


@dataclass(frozen=True)
class PostmanButton:
    """Кнопка inline-клавиатуры: ровно одно из callback_data/url. Слой бота конвертирует в render.Button."""

    text: str
    callback_data: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class EnqueueResult:
    accepted: bool
    message_id: str | None
    duplicate_of: str | None = None  # message_id последнего такого же сообщения в окне дедупа
    next_allowed_at: str | None = None  # когда такое сообщение снова будет принято (ISO)


@dataclass(frozen=True)
class DueMessage:
    message_id: str
    source: str
    priority: Priority
    incident: bool
    text: str
    buttons: tuple[tuple[PostmanButton, ...], ...]
    attempts: int


@dataclass(frozen=True)
class WaitingItem:
    """Один пункт списка «ждёт владельца»: вопрос агента, согласование или claim с барьером."""

    kind: str  # "question" | "approval" | "claim"
    ref_id: str  # task_id / approval_id / claim_id
    title: str
    detail: str
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class NightStats:
    day: str  # YYYY-MM-DD (UTC)
    tasks_created: int
    tasks_done: int
    tasks_failed: int
    waiting_owner: int
    findings_new: int
    alerts_sent: int
    cost_usd: Decimal


@dataclass
class PostmanReport:
    sent: int = 0
    deferred_quiet: int = 0
    failed: int = 0
    empty: bool = False


def _invalid() -> SwarmError:
    return SwarmError(ErrorCode.validation_error)


def _esc(value: str) -> str:
    return html.escape(value, quote=False)


def _clip(value: str, limit: int) -> str:
    one = " ".join(value.split())
    return one if len(one) <= limit else one[: limit - 1] + "…"


def _validate_at(at: datetime | None) -> None:
    if at is not None and (at.tzinfo is None or at.utcoffset() is None):
        raise _invalid()


def _safe_url(url: str) -> bool:
    """Только http(s) с хостом и без учётных данных в адресе (как bot/render.safe_url, плюс запрет userinfo)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.hostname) and "@" not in parts.netloc


def _validate_buttons(buttons: list[list[PostmanButton]] | None) -> list[list[dict]]:
    if buttons is None:
        return []
    if len(buttons) > BUTTON_ROWS_LIMIT:
        raise _invalid()
    rows: list[list[dict]] = []
    for row in buttons:
        if not 1 <= len(row) <= BUTTONS_PER_ROW:
            raise _invalid()
        encoded = []
        for button in row:
            if (button.callback_data is None) == (button.url is None):
                raise _invalid()
            if not 1 <= len(button.text) <= _BUTTON_TEXT_LIMIT:
                raise _invalid()
            if button.callback_data is not None and not 1 <= len(button.callback_data.encode()) <= _BUTTON_DATA_BYTES:
                raise _invalid()
            if button.url is not None and (len(button.url) > _BUTTON_URL_LIMIT or not _safe_url(button.url)):
                raise _invalid()
            encoded.append({"text": button.text, "callback_data": button.callback_data, "url": button.url})
        rows.append(encoded)
    return rows


def _sanitize(body: str) -> str:
    """Секретоподобные фрагменты вырезаются до записи в очередь; пометка честно говорит, что текст урезан."""
    safe, kinds = redact_text(body)
    if kinds:
        safe = f"{safe}\n[⚠ вырезано фрагментов, похожих на секреты: {len(kinds)}]"
    return safe


def quiet_hours_active(start: int | None, end: int | None, now: datetime) -> bool:
    """Тихие часы по минутам UTC от полуночи; start == end означает «без тихих часов»."""
    if start is None or end is None or start == end:
        return False
    minute = now.hour * 60 + now.minute
    return start <= minute < end if start < end else minute >= start or minute < end


def quiet_hours_end(end: int, now: datetime) -> datetime:
    """Ближайший момент конца тихих часов, не раньше `now` (минута в минуту — как в bot/delivery.py)."""
    delta = (end - (now.hour * 60 + now.minute)) % 1440
    return now.replace(second=0, microsecond=0) + timedelta(minutes=delta or 1440)


async def enqueue(
    session: AsyncSession,
    *,
    source: str,
    priority: Priority | str,
    text: str,
    buttons: list[list[PostmanButton]] | None = None,
    dedupe_key: str | None = None,
    incident: bool | None = None,
    dedup_window: timedelta = DEFAULT_DEDUP_WINDOW,
    at: datetime | None = None,
) -> EnqueueResult:
    """Ставит исходящее сообщение в очередь.

    Дедуп: то же (source, dedupe_key) внутри `dedup_window` не принимается; ключ по умолчанию —
    хэш текста («одинаковый алерт от источника»). `incident` по умолчанию = (priority == alert):
    инцидентные алерты тихие часы не ждут (ПД-2).
    """
    _validate_at(at)
    if not isinstance(source, str) or not _SOURCE_RE.fullmatch(source):
        raise _invalid()
    try:
        priority = Priority(priority)
    except (TypeError, ValueError) as exc:
        raise _invalid() from exc
    if not isinstance(text, str) or not 1 <= len(text) <= TEXT_LIMIT:
        raise _invalid()
    if dedupe_key is not None and (not isinstance(dedupe_key, str) or not 1 <= len(dedupe_key) <= 128):
        raise _invalid()
    if dedup_window < timedelta(0) or dedup_window > timedelta(days=7):
        raise _invalid()
    if incident is None:
        incident = priority is Priority.alert
    if not isinstance(incident, bool):
        raise _invalid()
    rows = _validate_buttons(buttons)
    key = dedupe_key or "sha256:" + hashlib.sha256(text.encode()).hexdigest()[:32]

    last = (
        await session.execute(
            sql_text(
                """
                SELECT message_id, created_at FROM postman_messages
                WHERE source = :source AND dedupe_key = :key
                ORDER BY created_at DESC, message_id DESC
                LIMIT 1
                """
            ),
            {"source": source, "key": key},
        )
    ).one_or_none()
    now = at or datetime.now(UTC)
    if last is not None and last.created_at > now - dedup_window:
        return EnqueueResult(
            accepted=False,
            message_id=None,
            duplicate_of=str(last.message_id),
            next_allowed_at=(last.created_at + dedup_window).isoformat(),
        )

    message_id = uuid.uuid4()
    await session.execute(
        sql_text(
            """
            INSERT INTO postman_messages
                (message_id, source, priority, incident, text, buttons, dedupe_key, created_at, not_before)
            VALUES
                (:id, :source, :priority, :incident, :text, CAST(:buttons AS jsonb), :key,
                 COALESCE(CAST(:at AS timestamptz), clock_timestamp()),
                 COALESCE(CAST(:at AS timestamptz), clock_timestamp()))
            """
        ),
        {
            "id": message_id,
            "source": source,
            "priority": priority.value,
            "incident": incident,
            "text": _sanitize(text),
            "buttons": json.dumps(rows),
            "key": key,
            "at": at,
        },
    )
    return EnqueueResult(accepted=True, message_id=str(message_id))


async def due_messages(session: AsyncSession, *, now: datetime, limit: int = 25) -> list[DueMessage]:
    """К отправке: неотправленные, наступившие, с попытками в запасе; alert раньше digest раньше info."""
    _validate_at(now)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_BATCH:
        raise _invalid()
    rows = (
        await session.execute(
            sql_text(
                """
                SELECT message_id, source, priority, incident, text, buttons, attempts
                FROM postman_messages
                WHERE sent_at IS NULL AND attempts < :max_attempts AND not_before <= :now
                ORDER BY CASE priority WHEN 'alert' THEN 0 WHEN 'digest' THEN 1 ELSE 2 END,
                         created_at, message_id
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
                """
            ),
            {"now": now, "limit": limit, "max_attempts": MAX_ATTEMPTS},
        )
    ).mappings().all()
    return [
        DueMessage(
            message_id=str(row["message_id"]),
            source=row["source"],
            priority=Priority(row["priority"]),
            incident=row["incident"],
            text=row["text"],
            buttons=tuple(
                tuple(PostmanButton(text=b["text"], callback_data=b["callback_data"], url=b["url"]) for b in r)
                for r in row["buttons"]
            ),
            attempts=row["attempts"],
        )
        for row in rows
    ]


async def mark_sent(session: AsyncSession, message_id: uuid.UUID | str, *, at: datetime, ref: str | None = None) -> bool:
    _validate_at(at)
    result = await session.execute(
        sql_text(
            "UPDATE postman_messages SET sent_at = :at, sent_ref = :ref"
            " WHERE message_id = :id AND sent_at IS NULL RETURNING message_id"
        ),
        {"id": uuid.UUID(str(message_id)), "at": at, "ref": ref},
    )
    return result.scalar_one_or_none() is not None


async def mark_failed(session: AsyncSession, message_id: uuid.UUID | str, *, now: datetime, error: str) -> int:
    """Попытка не удалась: backoff по номеру попытки; возвращает новый номер попытки."""
    _validate_at(now)
    row = (
        await session.execute(
            sql_text(
                "UPDATE postman_messages SET attempts = attempts + 1, last_error = :error"
                " WHERE message_id = :id AND sent_at IS NULL RETURNING attempts"
            ),
            {"id": uuid.UUID(str(message_id)), "error": error[:120]},
        )
    ).one_or_none()
    if row is None:
        return 0
    delay = _BACKOFF[min(row.attempts, len(_BACKOFF)) - 1]
    await session.execute(
        sql_text("UPDATE postman_messages SET not_before = :retry_at WHERE message_id = :id"),
        {"id": uuid.UUID(str(message_id)), "retry_at": now + delay},
    )
    return row.attempts


async def defer_for_quiet(session: AsyncSession, *, now: datetime, quiet_end: datetime) -> int:
    """Тихие часы: неинцидентные ждут конца тишины (ПД-2 — инцидентные здесь не трогаются)."""
    _validate_at(now)
    _validate_at(quiet_end)
    result = await session.execute(
        sql_text(
            "UPDATE postman_messages SET not_before = :quiet_end"
            " WHERE sent_at IS NULL AND NOT incident AND not_before <= :now AND not_before < :quiet_end"
        ),
        {"now": now, "quiet_end": quiet_end},
    )
    return result.rowcount


# ---- Ежедневный список «ждёт владельца» ---------------------------------------------------------------------


async def collect_waiting_owner(session: AsyncSession, *, limit: int = 20) -> list[WaitingItem]:
    """Что сейчас ждёт владельца: открытые вопросы агентов, висящие согласования, claim'ы с барьером.

    Вопросы — `tasks` ⋈ `task_waits` (reason='owner', не satisfied); согласования —
    `owner_approvals` в pending; claim'ы — `claim_attempts` в waiting_owner (капча/телефон, ПД-2).
    Вопросы первыми: они держат агентов.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise _invalid()
    items: list[WaitingItem] = []
    questions = (
        await session.execute(
            sql_text(
                """
                SELECT t.id, t.role, t.goal, w.question, w.choices
                FROM tasks AS t JOIN task_waits AS w ON w.wait_id = t.wait_id
                WHERE t.state = 'waiting' AND w.reason = 'owner' AND NOT w.satisfied AND w.question_id IS NOT NULL
                ORDER BY w.created_at
                LIMIT :limit
                """
            ),
            {"limit": limit},
        )
    ).mappings().all()
    for row in questions:
        choices = tuple(str(c["label"]) for c in (row["choices"] or [])[:4])
        items.append(
            WaitingItem(
                kind="question",
                ref_id=str(row["id"]),
                title=f"{row['role']} · {str(row['id'])[:8]}",
                detail=row["question"] or "",
                choices=choices,
            )
        )
    approvals = (
        await session.execute(
            sql_text(
                """
                SELECT approval_id, action_kind FROM owner_approvals
                WHERE status = 'pending' AND expires_at > clock_timestamp()
                ORDER BY created_at
                LIMIT :limit
                """
            ),
            {"limit": limit},
        )
    ).mappings().all()
    for row in approvals:
        what = _APPROVAL_RU.get(row["action_kind"], row["action_kind"])
        items.append(
            WaitingItem(kind="approval", ref_id=str(row["approval_id"]), title="согласование", detail=what)
        )
    claims = (
        await session.execute(
            sql_text(
                """
                SELECT claim_id, reasons FROM claim_attempts
                WHERE state = 'waiting_owner'
                ORDER BY updated_at
                LIMIT :limit
                """
            ),
            {"limit": max(1, limit // 4)},
        )
    ).mappings().all()
    for row in claims:
        why = ", ".join(row["reasons"] or []) or "нужно ваше решение"
        items.append(
            WaitingItem(kind="claim", ref_id=str(row["claim_id"]), title="claim", detail=why)
        )
    return items[:limit]


def format_waiting_list(items: list[WaitingItem]) -> str:
    """Одно сообщение со всеми пунктами; хвост, не влезший в лимит Telegram, честно помечается числом."""
    marker = {"question": "❓", "approval": "✋", "claim": "💳"}
    lines = [f"<b>Ждёт вас: {len(items)}</b>"]
    size = len(lines[0])
    shown = 0
    for n, item in enumerate(items, 1):
        detail = _clip(_esc(item.detail), 160)
        line = f"{n}. {marker.get(item.kind, '•')} {_esc(item.title)}: {detail}"
        if shown and size + 1 + len(line) > LIST_LIMIT:
            break
        lines.append(line)
        size += 1 + len(line)
        shown += 1
    if shown < len(items):
        lines.append(f"…и ещё {len(items) - shown} — панель → Задачи/Согласования.")
    return "\n".join(lines)


def default_waiting_buttons(items: list[WaitingItem]) -> list[list[PostmanButton]]:
    """Кнопки по умолчанию: на вопрос — варианты ответа, на прочее — «Открыть».

    callback_data с префиксом `postman:` — точка сшивки с ботом: обработчик callback'ов маппит их
    на карточку задачи / согласование (см. отчёт агента M)."""
    rows: list[list[PostmanButton]] = []
    for n, item in enumerate(items[:BUTTON_ROWS_LIMIT], 1):
        if item.kind == "question" and item.choices:
            rows.append(
                [
                    PostmanButton(_clip(choice, 40), callback_data=f"postman:q:{item.ref_id[:8]}:{i}")
                    for i, choice in enumerate(item.choices[:BUTTONS_PER_ROW])
                ]
            )
        else:
            rows.append(
                [PostmanButton(f"Открыть #{n}", callback_data=f"postman:open:{item.kind}:{item.ref_id[:8]}")]
            )
    return rows


async def enqueue_waiting_list(
    session: AsyncSession,
    *,
    at: datetime | None = None,
    buttons_factory: Callable[[list[WaitingItem]], list[list[PostmanButton]]] | None = None,
    limit: int = 20,
) -> EnqueueResult:
    """Ежедневный список «ждёт владельца» одним сообщением; пустой список не беспокоит. Раз в сутки (дедуп по дате)."""
    _validate_at(at)
    items = await collect_waiting_owner(session, limit=limit)
    if not items:
        return EnqueueResult(accepted=False, message_id=None)
    now = at or datetime.now(UTC)
    factory = buttons_factory or default_waiting_buttons
    return await enqueue(
        session,
        source="postman",
        priority=Priority.digest,
        text=format_waiting_list(items),
        buttons=factory(items),
        dedupe_key=f"waiting_list:{now.date().isoformat()}",
        incident=False,
        dedup_window=timedelta(hours=20),
        at=at,
    )


# ---- Ночной дайджест -----------------------------------------------------------------------------------------


async def collect_night_stats(session: AsyncSession, *, day: date) -> NightStats:
    """Сводка суток UTC из ведомостей: задачи, находки, отправленные алерты, расход."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    end = start + timedelta(days=1)
    bounds = {"s": start, "e": end}
    states = dict(
        (await session.execute(
            sql_text("SELECT state, count(*) FROM tasks WHERE created_at >= :s AND created_at < :e GROUP BY state"),
            bounds,
        )).all()
    )
    waiting = int(await session.scalar(sql_text(
        "SELECT count(*) FROM tasks AS t JOIN task_waits AS w ON w.wait_id = t.wait_id"
        " WHERE t.state = 'waiting' AND w.reason = 'owner' AND NOT w.satisfied"
    )) or 0)
    findings_new = int(await session.scalar(sql_text(
        "SELECT count(*) FROM findings WHERE created_at >= :s AND created_at < :e"
    ), bounds) or 0)
    alerts_sent = int(await session.scalar(sql_text(
        "SELECT (SELECT count(*) FROM swarm_alerts WHERE sent_at >= :s AND sent_at < :e)"
        " + (SELECT count(*) FROM postman_messages WHERE sent_at >= :s AND sent_at < :e AND priority = 'alert')"
    ), bounds) or 0)
    cost = await session.scalar(sql_text(
        "SELECT coalesce(sum(effective_cost_usd), 0) FROM usage_settlements WHERE occurred_at >= :s AND occurred_at < :e"
    ), bounds)
    return NightStats(
        day=day.isoformat(),
        tasks_created=sum(states.values()),
        tasks_done=int(states.get("done", 0)),
        tasks_failed=int(states.get("failed", 0)),
        waiting_owner=waiting,
        findings_new=findings_new,
        alerts_sent=alerts_sent,
        cost_usd=Decimal(cost or 0),
    )


def format_night_digest(stats: NightStats) -> str:
    """Текст ночного дайджеста: только числа и дата, разметке нечему ломаться."""
    return (
        f"<b>Ночной дайджест · {stats.day}</b>\n"
        f"Задачи за сутки: создано {stats.tasks_created}, готово {stats.tasks_done}, "
        f"провалено {stats.tasks_failed}; сейчас ждут вас: {stats.waiting_owner}.\n"
        f"Новых находок: {stats.findings_new}. Алертов ушло: {stats.alerts_sent}. "
        f"Расход за сутки: ${stats.cost_usd:.2f}."
    )


async def enqueue_night_digest(session: AsyncSession, *, day: date, at: datetime | None = None) -> EnqueueResult:
    """Ночной дайджест одним сообщением; за день — один (дедуп по дате)."""
    _validate_at(at)
    stats = await collect_night_stats(session, day=day)
    return await enqueue(
        session,
        source="postman",
        priority=Priority.digest,
        text=format_night_digest(stats),
        dedupe_key=f"night_digest:{day.isoformat()}",
        incident=False,
        dedup_window=timedelta(hours=20),
        at=at,
    )


# ---- Рабочий цикл --------------------------------------------------------------------------------------------

Sender = Callable[[str, tuple[tuple[PostmanButton, ...], ...]], Awaitable[int | None]]
SettingsProvider = Callable[[AsyncSession], Awaitable[NotificationSettings]]


class PostmanWorker:
    """Тик доставки: тихие часы отодвигают неинцидентное, остальное уходит по приоритету через `sender`.

    Отправка и пометка — в одной транзакции прохода: «минимум один раз», как у bot/delivery.py
    (падение между отправкой и commit даёт повтор сообщения, но не потерю).
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        sender: Sender,
        *,
        settings_provider: SettingsProvider | None = None,
        batch: int = 25,
    ) -> None:
        if isinstance(batch, bool) or not isinstance(batch, int) or not 1 <= batch <= MAX_BATCH:
            raise _invalid()
        self._sm = sessionmaker
        self._sender = sender
        self._settings: SettingsProvider = settings_provider or owner_settings.get_notifications
        self._batch = batch
        self._stop = asyncio.Event()

    async def tick(self, *, now: datetime | None = None) -> PostmanReport:
        now = now or datetime.now(UTC)
        report = PostmanReport()
        async with transaction(self._sm) as session:
            settings = await self._settings(session)
            if quiet_hours_active(settings.quiet_start_utc_minute, settings.quiet_end_utc_minute, now):
                report.deferred_quiet = await defer_for_quiet(
                    session, now=now, quiet_end=quiet_hours_end(settings.quiet_end_utc_minute, now)
                )
            messages = await due_messages(session, now=now, limit=self._batch)
            report.empty = not messages
            for message in messages:
                try:
                    ref = await self._sender(message.text, message.buttons)
                except Exception as exc:  # noqa: BLE001 — одно сообщение не роняет проход; повтор по backoff
                    await mark_failed(session, message.message_id, now=now, error=type(exc).__name__)
                    report.failed += 1
                    continue
                await mark_sent(session, message.message_id, at=now, ref=None if ref is None else str(ref))
                report.sent += 1
        return report

    async def run(self, interval: float = 5.0) -> None:
        log.info("почтальон запущен")
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — цикл не умирает молча; значения в лог не идут
                log.error("почтальон: проход упал (%s)", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), interval)

    def stop(self) -> None:
        self._stop.set()
