"""Шаги агента: запись (seq, идемпотентно), чтение с докачкой и SSE-кадры; маскировка — только при показе."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import masking
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

KINDS = ("step", "tool", "output", "status", "error")
PAGE = 500
HEARTBEAT_SECONDS = 15.0


def enabled() -> bool:
    return os.environ.get("SWARMDECK_AGENT_EVENTS", "1") != "0"


async def next_seq(session: AsyncSession, task_id: uuid.UUID) -> int:
    row = (await session.execute(text("SELECT COALESCE(MAX(seq), 0) AS m FROM agent_events WHERE task_id = :t"), {"t": task_id})).one()
    return int(row.m) + 1


async def append(
    session: AsyncSession, *, task_id: uuid.UUID, seq: int, kind: str, run_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None, project_id: uuid.UUID | None = None, tool: str | None = None,
    file: str | None = None, summary: str = "", payload: dict[str, Any] | None = None,
) -> bool:
    """False — событие с таким (task_id, seq) уже есть: повтор не создаёт дубль."""
    if kind not in KINDS or seq < 1:
        raise SwarmError(ErrorCode.validation_error)
    result = await session.execute(text(
        "INSERT INTO agent_events (id, project_id, session_id, task_id, run_id, seq, kind, tool, file, summary, payload) "
        "VALUES (:id, :p, :s, :t, :r, :q, :k, :tool, :f, :sum, CAST(:pl AS jsonb)) "
        "ON CONFLICT (task_id, seq) DO NOTHING"
    ), {
        "id": uuid.uuid4(), "p": project_id, "s": session_id, "t": task_id, "r": run_id, "q": seq, "k": kind,
        "tool": tool, "f": file, "sum": summary, "pl": json.dumps(payload or {}, ensure_ascii=False),
    })
    return result.rowcount == 1


def project_view(row: Any, patterns: list[str], *, full: bool) -> dict[str, Any]:
    """full=False — проекция чужого: заголовок и статус без payload и вывода."""
    view = {
        "seq": row.seq, "kind": row.kind, "tool": row.tool, "created_at": format_time(row.created_at),
        "task_id": str(row.task_id),
    }
    if full:
        view["file"] = row.file
        view["summary"] = masking.mask_value(row.summary, patterns)
        view["payload"] = masking.mask_value(row.payload, patterns)
    return view


async def list_after(session: AsyncSession, task_id: uuid.UUID, after: int, limit: int = PAGE) -> list[Any]:
    return list((await session.execute(text(
        "SELECT task_id, seq, kind, tool, file, summary, payload, created_at FROM agent_events "
        "WHERE task_id = :t AND seq > :a ORDER BY seq LIMIT :n"
    ), {"t": task_id, "a": max(after, 0), "n": min(max(limit, 1), PAGE)})).all())


def parse_after(value: str | None) -> int:
    if value is None or value == "":
        return 0
    if not value.isdigit() or len(value) > 12:
        raise SwarmError(ErrorCode.validation_error)
    return int(value)


def frame(view: dict[str, Any]) -> str:
    return f"id: {view['seq']}\nevent: {view['kind']}\ndata: {json.dumps(view, ensure_ascii=False)}\n\n"


async def stream(
    fetch: Callable[[int], Awaitable[list[dict[str, Any]]]], *, after: int, still_open: Callable[[], bool] = lambda: True,
    poll_seconds: float = 1.0, heartbeat_seconds: float = HEARTBEAT_SECONDS,
) -> AsyncIterator[str]:
    """Бэкфилл с `after`, затем опрос; seq строго возрастает, дублей при реконнекте нет."""
    cursor = after
    last_sent = time.monotonic()
    yield ": heartbeat\n\n"
    while still_open():
        batch = await fetch(cursor)
        for view in batch:
            if view["seq"] > cursor:
                cursor = view["seq"]
                yield frame(view)
                last_sent = time.monotonic()
        if batch:
            continue
        if time.monotonic() - last_sent >= heartbeat_seconds:
            yield ": heartbeat\n\n"
            last_sent = time.monotonic()
        await asyncio.sleep(poll_seconds)
