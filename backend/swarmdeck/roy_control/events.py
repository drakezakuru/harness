"""События роя: разбор строк agent.log и чтение append-only потока для SSE."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.roy_control import RoyAgentEvent
from swarmdeck.wire.errors import ErrorCode, SwarmError

KINDS = ("step", "tool", "log", "error", "done")
MAX_LINE = 16_000
MAX_BATCH = 500


def classify_line(line: str) -> str:
    """Грубая, но стабильная классификация строки лога (без LLM и без секретов)."""
    low = line.lower()
    if any(token in low for token in ("traceback", "exception", " error", "error:", "failed", "panic")):
        return "error"
    if any(token in low for token in ("report.md", "готово", "заверш", " done", "done:", "success")):
        return "done"
    if any(token in low for token in ("tool", "tool_call", "bash(", "read(", "write(", "edit(")):
        return "tool"
    if any(token in low for token in ("step", "шаг ")):
        return "step"
    return "log"


def parse_lines(lines: list[str], *, source: str = "agent.log") -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for line in lines:
        text = line.rstrip("\n\r")[:MAX_LINE]
        if not text:
            continue
        result.append({"kind": classify_line(text), "payload": {"line": text, "source": source}})
    return result


def parse_log_file(path: str | Path, offset: int = 0, *, limit: int = 200) -> tuple[list[dict[str, Any]], int]:
    """Прочитать новые строки файла начиная с байтового offset (локально, на узле)."""
    target = Path(path)
    if offset < 0:
        raise SwarmError(ErrorCode.validation_error)
    try:
        size = target.stat().st_size
        with target.open("rb") as handle:
            handle.seek(0 if offset > size else offset)
            chunk = handle.read(1024 * 1024)
            new_offset = handle.tell()
    except OSError as exc:
        raise SwarmError(ErrorCode.not_found) from exc
    lines = chunk.decode("utf-8", errors="replace").splitlines()[-limit:]
    return parse_lines(lines, source=target.name), new_offset


async def ingest_lines(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    node_id: uuid.UUID,
    lines: list[str],
    offset: int = 0,
) -> int:
    """Записать события пачкой; `(job_id, offset:index)` защищает от повторной отправки."""
    if offset < 0 or len(lines) > MAX_BATCH:
        raise SwarmError(ErrorCode.validation_error)
    events = parse_lines(lines)
    inserted = 0
    for index, event in enumerate(events):
        dedup_key = f"{offset}:{index}"
        statement = (
            pg_insert(RoyAgentEvent)
            .values(
                job_id=job_id,
                node_id=node_id,
                kind=event["kind"],
                payload=event["payload"],
                dedup_key=dedup_key,
            )
            .on_conflict_do_nothing(
                index_elements=[RoyAgentEvent.job_id, RoyAgentEvent.dedup_key],
                index_where=RoyAgentEvent.dedup_key.is_not(None),
            )
        )
        result = await session.execute(statement)
        inserted += max(0, result.rowcount or 0)
    return inserted


async def list_since(
    session: AsyncSession,
    *,
    after: int = 0,
    job_id: uuid.UUID | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    stmt = select(RoyAgentEvent).where(RoyAgentEvent.event_id > max(0, int(after)))
    if job_id is not None:
        stmt = stmt.where(RoyAgentEvent.job_id == job_id)
    rows = (
        await session.scalars(stmt.order_by(RoyAgentEvent.event_id.asc()).limit(limit))
    ).all()
    return [
        {
            "event_id": row.event_id,
            "job_id": str(row.job_id),
            "node_id": str(row.node_id),
            "kind": row.kind,
            "payload": row.payload,
            "at": row.at.isoformat(),
        }
        for row in rows
    ]


def format_sse(event: dict[str, Any]) -> str:
    payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event['event_id']}\nevent: roy\ndata: {payload}\n\n"