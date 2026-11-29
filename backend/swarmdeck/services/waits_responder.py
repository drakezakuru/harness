"""Автоответчик ожиданий владельца: типовые блокеры решаются без участия человека.

Зачем: агенты ставят задачи в `waiting` с `reason='owner'`, а владелец спит. Вопросы про недоступный
браузер и неизвестный исход внешнего действия не требуют его решения — их можно закрыть политикой.
Деньги, аккаунты, пароли и всё незнакомое остаются человеку.

Политика:
- `browser` — ресурс браузера занят/недоступен: пока ожидание младше `give_up_seconds`, выбираем вариант
  «перезапустить/освободить/повторить»; дальше — «закрыть partial», если такой вариант есть, иначе текст.
- `unknown_outcome` — «итог внешнего действия неизвестен»: отвечаем текстом «зафиксируй partial, не повторяй».
- `owner_only` — деньги, карты, аккаунты, ключи, пароли, всё незнакомое: пропускаем, владельцу.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import Task, TaskWait
from swarmdeck.services.common import db_now
from swarmdeck.wire.types import int_to_rev

log = logging.getLogger("swarmdeck.waits")

BROWSER_MARKERS = ("resource_wait", "ресурс занят", "браузер", "browser_navigate", "browser_context", "browser_extract")
UNKNOWN_MARKERS = ("итог внешнего действия неизвестен", "outcome unknown", "неизвестен итог")
OWNER_ONLY_MARKERS = (
    "деньг", "оплат", "платёж", "платеж", "карта", "карту", "счёт", "счет", "баланс",
    "пароль", "аккаунт", "ключ", "2fa", "код подтверждения", "slack", "teams", "workspace",
)
RESTART_MARKERS = ("перезапуст", "освобод", "выделит", "разблокир", "повтор", "retry", "restart")
PARTIAL_MARKERS = ("partial", "закрыть", "зафиксир", "прекрат", "не повтор")
NO_TOOL_MARKERS = ("нет инструмента", "не выдан", "инструмент недоступен", "не могу открыть", "нет доступа к браузеру")

PARTIAL_TEXT = "Закрой задачу как partial: зафиксируй причину и доказательства, действие не повторяй."
RESTART_TEXT = "Освободи/перезапусти браузерный ресурс и повтори шаги один раз; если снова отказ — partial."
STOP_TEXT = "Остановись и верни partial: причина уже зафиксирована в доказательствах. Повторять шаги не нужно."
NO_TOOL_TEXT = "Partial: инструмент недоступен, обход другим каналом запрещён. Зафиксируй причину и остановись."

# Вопросы, где агент уже сам сказал «не смог / нет инструмента»: повтор бессмысленен, нужен partial.
GIVE_UP_MARKERS = (
    "не смог", "не могу", "невозможно", "инструмент недоступен", "нет инструмента",
    "не выдан", "запрещено", "блокирует", "не удалось",
)


def classify(question: str | None) -> str:
    text = (question or "").casefold()
    # Деньги и аккаунты — только человеку, даже если рядом упомянут браузер.
    if any(marker in text for marker in OWNER_ONLY_MARKERS):
        return "owner_only"
    if any(marker in text for marker in NO_TOOL_MARKERS):
        return "no_tool"
    if any(marker in text for marker in BROWSER_MARKERS):
        return "browser"
    if any(marker in text for marker in UNKNOWN_MARKERS):
        return "unknown_outcome"
    return "owner_only"


def _pick(choices: list[dict], markers: tuple[str, ...]) -> str | None:
    for choice in choices:
        label = str(choice.get("label") or "").casefold()
        if any(marker in label for marker in markers):
            value = choice.get("choice_id")
            return None if value is None else str(value)
    return None


def decide(
    *, question: str | None, choices: list[dict], age_seconds: float, give_up_seconds: float
) -> tuple[str, str | None, str | None, str]:
    """Вернуть (действие, choice_id, text, причина). Действие: restart / partial / skip."""
    kind = classify(question)
    if kind == "owner_only":
        return "skip", None, None, "owner_only"
    if kind == "no_tool":
        choice = _pick(choices, PARTIAL_MARKERS)
        return "partial", choice, None if choice is not None else NO_TOOL_TEXT, "no_tool_partial"
    if kind == "unknown_outcome":
        return "partial", None, PARTIAL_TEXT, "unknown_outcome"
    text_lower = (question or "").casefold()
    if any(marker in text_lower for marker in GIVE_UP_MARKERS) and age_seconds >= give_up_seconds / 2:
        choice = _pick(choices, PARTIAL_MARKERS)
        if choice is not None:
            return "partial", choice, None, "gave_up_partial"
        return "partial", None, STOP_TEXT, "gave_up_text"
    aged = age_seconds >= give_up_seconds
    if aged:
        choice = _pick(choices, PARTIAL_MARKERS)
        if choice is not None:
            return "partial", choice, None, "browser_aged_partial"
        return "partial", None, PARTIAL_TEXT, "browser_aged_text"
    choice = _pick(choices, RESTART_MARKERS)
    if choice is not None:
        return "restart", choice, None, "browser_restart"
    return "restart", None, RESTART_TEXT, "browser_restart_text"


async def sweep(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    min_age_seconds: float = 300,
    give_up_seconds: float = 1800,
    limit: int = 20,
) -> dict[str, object]:
    moment = now or await db_now(session)
    from swarmdeck.services import (
        tasks,  # локально: политика (`decide`) проверяется без полного стека сервисов
    )
    rows = (
        await session.execute(
            select(TaskWait, Task)
            .join(Task, Task.id == TaskWait.task_id)
            .where(
                TaskWait.reason == "owner",
                TaskWait.satisfied.is_(False),
                TaskWait.question_id.is_not(None),
                Task.state == "waiting",
                TaskWait.created_at <= moment - timedelta(seconds=min_age_seconds),
            )
            .order_by(TaskWait.created_at)
            .limit(limit)
        )
    ).all()
    stats: dict[str, object] = {
        "checked": len(rows),
        "answered": 0,
        "restarted": 0,
        "partial": 0,
        "skipped": 0,
        "failed": 0,
        "reasons": {},
    }
    reasons: dict[str, int] = {}
    for wait_row, task in rows:
        age = max((moment - wait_row.created_at).total_seconds(), 0.0)
        choices = [dict(item) for item in (wait_row.choices or []) if isinstance(item, dict)]
        action, choice_id, text, reason = decide(
            question=wait_row.question, choices=choices, age_seconds=age, give_up_seconds=give_up_seconds
        )
        reasons[reason] = reasons.get(reason, 0) + 1
        if action == "skip":
            stats["skipped"] = int(stats["skipped"]) + 1
            continue
        try:
            await tasks.answer_owner(
                session,
                task.id,
                expected_revision=int_to_rev(task.revision),
                question_id=wait_row.question_id,
                choice_id=None if choice_id is None else uuid.UUID(choice_id),
                text=text,
                correlation_id=uuid.uuid4(),
                by=f"auto:{reason}",
            )
        except Exception as exc:  # noqa: BLE001 — один конфликт не останавливает обход, причина видна в логе
            log.warning("waits: задача %s не получила автоответ (%s)", task.id, type(exc).__name__)
            stats["failed"] = int(stats["failed"]) + 1
            continue
        stats["answered"] = int(stats["answered"]) + 1
        if action == "restart":
            stats["restarted"] = int(stats["restarted"]) + 1
        else:
            stats["partial"] = int(stats["partial"]) + 1
    stats["reasons"] = reasons
    return stats
