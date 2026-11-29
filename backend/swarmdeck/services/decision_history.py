"""История решений: запись из approvals/asks/cancel, фильтры с курсором, CSV."""

from __future__ import annotations

import csv
import io
import json
import os
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import roles
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

SUBJECT_KINDS = ("approval", "ask", "claim", "task")
PAGE_MAX = 200
_CSV_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def enabled() -> bool:
    return os.environ.get("SWARMDECK_DECISION_HISTORY", "1") != "0"


async def record(
    session: AsyncSession, *, subject_kind: str, subject_id: uuid.UUID, action: str, actor_id: uuid.UUID | None,
    project_id: uuid.UUID | None = None, payload: dict[str, Any] | None = None,
) -> None:
    """Сбой записи истории не отменяет решение владельца: запись идёт в savepoint."""
    if not enabled():
        return
    try:
        async with session.begin_nested():
            await session.execute(text(
                "INSERT INTO decision_history (id, project_id, subject_kind, subject_id, action, actor_id, payload) "
                "VALUES (:i, :p, :k, :s, :a, :u, CAST(:pl AS jsonb))"
            ), {
                "i": uuid.uuid4(), "p": project_id, "k": subject_kind, "s": subject_id, "a": action, "u": actor_id,
                "pl": json.dumps(payload or {}, ensure_ascii=False),
            })
    except Exception:  # noqa: BLE001 — savepoint откатился, решение владельца остаётся
        return


def project_of(params: dict[str, Any] | None) -> uuid.UUID | None:
    try:
        value = (params or {}).get("project_id")
        return uuid.UUID(value) if value else None
    except (ValueError, TypeError, AttributeError):
        return None


def parse_cursor(value: str | None) -> tuple[datetime, uuid.UUID] | None:
    if not value:
        return None
    try:
        stamp, ident = value.split("|", 1)
        return datetime.fromisoformat(stamp), uuid.UUID(ident)
    except ValueError:
        raise SwarmError(ErrorCode.validation_error) from None


async def query(
    session: AsyncSession, *, kind: str | None, project_id: uuid.UUID | None, actor_id: uuid.UUID | None,
    since: datetime | None, until: datetime | None, cursor: str | None, limit: int = 50,
    viewer: uuid.UUID | None = None, project_ids: set[uuid.UUID] | None = None,
) -> dict[str, Any]:
    if kind is not None and kind not in SUBJECT_KINDS:
        raise SwarmError(ErrorCode.validation_error)
    limit = min(max(limit, 1), PAGE_MAX)
    after = parse_cursor(cursor)
    rows = (await session.execute(text(
        "SELECT id, project_id, subject_kind, subject_id, action, actor_id, payload, created_at FROM decision_history "
        "WHERE (CAST(:k AS text) IS NULL OR subject_kind = :k) AND (CAST(:p AS uuid) IS NULL OR project_id = :p) "
        "AND (CAST(:a AS uuid) IS NULL OR actor_id = :a) AND (CAST(:f AS timestamptz) IS NULL OR created_at >= :f) "
        "AND (CAST(:t AS timestamptz) IS NULL OR created_at <= :t) "
        "AND (CAST(:pids AS uuid[]) IS NULL OR project_id = ANY(CAST(:pids AS uuid[]))) "
        "AND (CAST(:cs AS timestamptz) IS NULL OR (created_at, id) < (:cs, CAST(:ci AS uuid))) "
        "ORDER BY created_at DESC, id DESC LIMIT :n"
    ), {
        "k": kind, "p": project_id, "a": actor_id, "f": since, "t": until,
        "pids": sorted(project_ids, key=str) if project_ids is not None else None, "cs": after[0] if after else None, "ci": str(after[1]) if after else None, "n": limit + 1,
    })).all()
    page = rows[:limit]
    items = [view(r) for r in page]
    if viewer is not None and roles.enabled():
        items = [i if i["actor_id"] == str(viewer) else {**i, "payload": {}, "foreign": True} for i in items]
    next_cursor = f"{page[-1].created_at.isoformat()}|{page[-1].id}" if len(rows) > limit else None
    return {"schema_version": "0.2", "items": items, "next_cursor": next_cursor}


def view(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id), "project_id": str(row.project_id) if row.project_id else None, "subject_kind": row.subject_kind,
        "subject_id": str(row.subject_id), "action": row.action, "actor_id": str(row.actor_id) if row.actor_id else None,
        "payload": row.payload, "created_at": format_time(row.created_at),
    }


def _cell(value: object) -> str:
    out = "" if value is None else str(value)
    return "'" + out if out.startswith(_CSV_FORMULA) else out


def to_csv(items: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["created_at", "subject_kind", "subject_id", "action", "actor_id", "project_id", "payload"])
    for item in items:
        writer.writerow([_cell(item[c]) for c in ("created_at", "subject_kind", "subject_id", "action", "actor_id", "project_id")]
                        + [_cell(json.dumps(item["payload"], ensure_ascii=False, sort_keys=True))])
    return buffer.getvalue()
