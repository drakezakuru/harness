"""Шаги 3b/3c: режим сессии и разрешения владельца «раз/всегда/нет».

Режим живёт на `chat_sessions.mode` и определяет, что агенту разрешено без вопроса:

* ``read_only`` — только чтение (fetch/search/browser read); любые действия наружу,
  запись, деньги и запуск подзадач запрещены;
* ``plan_only`` — чтение и формирование плана/итога; исполнение запрещено;
* ``full_access`` — разрешено всё, но опасное (публикация, деньги, подзадачи,
  интерактивные действия браузера) требует явного решения владельца, если на сессию
  ещё нет разрешения.

Разрешение хранится строкой `session_permission_requests`: `scope='always'` действует
до смены режима, `scope='once'` расходуется первым использованием. Отказ хранится
тоже строкой — следующий такой же запрос не переспрашивает владельца до нового решения.

Модуль не печатает значения путей/ключей: только вид действия и краткое описание.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

MODES = ("read_only", "plan_only", "full_access")
DEFAULT_MODE = "read_only"
REQUEST_TTL = timedelta(minutes=15)

READ_ACTIONS = frozenset({"Fetch", "Search", "FeedRead", "BrowserNavigate", "BrowserExtract", "BrowserScreenshot", "JevAsk", "ReportUpdate", "Finish", "Ask"})
INTERACT_ACTIONS = frozenset({"BrowserClick", "BrowserType", "BrowserDownload"})
KINDS = ("read", "interact", "publish", "money", "spawn", "other")
DANGEROUS_KINDS = frozenset({"interact", "publish", "money", "spawn", "other"})


def validate_mode(value: object) -> str:
    if not isinstance(value, str) or value not in MODES:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="mode", code="invalid_mode")])
    return value


def kind_for(action_name: str) -> str:
    """Вид действия по имени класса действия агента (без импорта agents.actions)."""
    if action_name in READ_ACTIONS:
        return "read"
    if action_name in INTERACT_ACTIONS:
        return "interact"
    if action_name == "TelegramAction":
        return "publish"
    if action_name == "ToolCall":
        return "money"
    if action_name == "Spawn":
        return "spawn"
    return "other"


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str
    ask: bool = False


def mode_verdict(mode: str, kind: str, *, dangerous: bool = False) -> Verdict:
    """Решение только по режиму: allow/deny/ask (ask — спросить владельца)."""
    if mode == "read_only":
        return Verdict(True, "чтение разрешено в режиме read_only") if kind == "read" else Verdict(False, f"режим read_only запрещает {kind}")
    if mode == "plan_only":
        return Verdict(True, "чтение/план разрешены в plan_only") if kind == "read" else Verdict(False, f"режим plan_only запрещает исполнение ({kind})")
    if kind == "read":
        return Verdict(True, "чтение разрешено")
    if dangerous or kind in DANGEROUS_KINDS:
        return Verdict(False, f"full_access: {kind} требует разрешения владельца", ask=True)
    return Verdict(True, "full_access разрешает безопасное действие")


async def get_mode(session: AsyncSession, session_id: uuid.UUID) -> str:
    row = (await session.execute(text("SELECT mode FROM chat_sessions WHERE id = :i"), {"i": session_id})).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return str(row.mode)


async def set_mode(session: AsyncSession, session_id: uuid.UUID, mode: object) -> str:
    value = validate_mode(mode)
    changed = (await session.execute(
        text("UPDATE chat_sessions SET mode = :m WHERE id = :i RETURNING mode"), {"m": value, "i": session_id}
    )).one_or_none()
    if changed is None:
        raise SwarmError(ErrorCode.not_found)
    return str(changed.mode)


async def _latest(session: AsyncSession, session_id: uuid.UUID, kind: str) -> object | None:
    return (await session.execute(
        text(
            "SELECT id, status, scope, consumed_at, created_at FROM session_permission_requests "
            "WHERE session_id = :s AND action_kind = :k ORDER BY created_at DESC LIMIT 1"
        ),
        {"s": session_id, "k": kind},
    )).one_or_none()


async def check(session: AsyncSession, session_id: uuid.UUID, kind: str) -> Verdict:
    """Разрешение уже есть? `ask=True` — нужно спросить владельца."""
    row = await _latest(session, session_id, kind)
    if row is None:
        return Verdict(False, f"нет разрешения на {kind}", ask=True)
    if row.status == "denied":
        return Verdict(False, f"владелец запретил {kind} в этой сессии")
    if row.status == "pending":
        return Verdict(False, f"запрос на {kind} уже ждёт решения", ask=True)
    if row.status == "approved":
        if row.scope == "always":
            return Verdict(True, f"разрешено всегда ({kind})")
        if row.consumed_at is None:
            await session.execute(
                text("UPDATE session_permission_requests SET consumed_at = now() WHERE id = :i AND consumed_at IS NULL"),
                {"i": row.id},
            )
            return Verdict(True, f"разрешено один раз ({kind})")
    return Verdict(False, f"разрешение на {kind} исчерпано", ask=True)


async def request_permission(
    session: AsyncSession, session_id: uuid.UUID, kind: str, *, reason: str = "", summary: str = "",
) -> uuid.UUID:
    """Создать (или вернуть существующий) запрос владельцу. Дедуп по pending того же вида."""
    if kind not in KINDS:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="action_kind", code="invalid_kind")])
    existing = (await session.execute(
        text(
            "SELECT id FROM session_permission_requests WHERE session_id = :s AND action_kind = :k "
            "AND status = 'pending' ORDER BY created_at DESC LIMIT 1"
        ),
        {"s": session_id, "k": kind},
    )).one_or_none()
    if existing is not None:
        return existing.id
    request_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO session_permission_requests (id, session_id, action_kind, reason, summary) "
            "VALUES (:i, :s, :k, :r, :m)"
        ),
        {"i": request_id, "s": session_id, "k": kind, "r": reason[:500], "m": summary[:500]},
    )
    return request_id


async def decide(
    session: AsyncSession, request_id: uuid.UUID, *, decision: str, actor_id: uuid.UUID | None = None,
) -> dict[str, object]:
    """Решение владельца: once/always/no. Идемпотентно по уже принятому решению."""
    if decision not in ("once", "always", "no"):
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="decision", code="invalid_decision")])
    row = (await session.execute(
        text("SELECT id, status FROM session_permission_requests WHERE id = :i FOR UPDATE"), {"i": request_id}
    )).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if row.status != "pending":
        return {"id": str(row.id), "status": str(row.status)}
    status, scope = ("denied", None) if decision == "no" else ("approved", decision)
    await session.execute(
        text(
            "UPDATE session_permission_requests SET status = :st, scope = :sc, decided_by = :a, decided_at = now() "
            "WHERE id = :i"
        ),
        {"st": status, "sc": scope, "a": actor_id, "i": request_id},
    )
    return {"id": str(request_id), "status": status, "scope": scope}


async def pending(session: AsyncSession, session_id: uuid.UUID) -> list[dict[str, object]]:
    rows = (await session.execute(
        text(
            "SELECT id, action_kind, reason, summary, created_at FROM session_permission_requests "
            "WHERE session_id = :s AND status = 'pending' ORDER BY created_at"
        ),
        {"s": session_id},
    )).all()
    return [
        {"id": str(r.id), "action_kind": r.action_kind, "reason": r.reason, "summary": r.summary}
        for r in rows
    ]


async def expire_request(session: AsyncSession, request_id: uuid.UUID) -> None:
    await session.execute(
        text("UPDATE session_permission_requests SET status = 'expired' WHERE id = :i AND status = 'pending'"),
        {"i": request_id},
    )


async def expire_stale(session: AsyncSession, *, now: datetime | None = None) -> int:
    moment = now or datetime.now(UTC)
    result = await session.execute(
        text(
            "UPDATE session_permission_requests SET status = 'expired' "
            "WHERE status = 'pending' AND created_at < :cut"
        ),
        {"cut": moment - REQUEST_TTL},
    )
    return int(result.rowcount or 0)


async def remove_grants(session: AsyncSession, session_id: uuid.UUID) -> int:
    """Смена режима сбрасывает «всегда»-разрешения: они относились к прежнему режиму."""
    result = await session.execute(
        text("DELETE FROM session_permission_requests WHERE session_id = :s AND scope = 'always'"),
        {"s": session_id},
    )
    return int(result.rowcount or 0)


__all__ = [
    "DEFAULT_MODE", "KINDS", "MODES", "REQUEST_TTL", "Verdict",
    "check", "decide", "expire_request", "expire_stale", "get_mode", "kind_for", "mode_verdict",
    "pending", "remove_grants", "request_permission", "set_mode", "validate_mode",
]
