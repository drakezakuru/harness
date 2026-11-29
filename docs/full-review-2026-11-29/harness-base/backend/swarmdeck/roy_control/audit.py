"""Append-only audit log роя с hash chain.

Каждая запись хранит хеш предыдущей и собственный sha256; `verify` пересчитывает цепочку.
Таблица доступна runtime только на SELECT/INSERT (миграция 0068), поэтому штатный код не
может подправить историю. Изменение/удаление строки делает цепочку невалидной.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.roy_control import RoyAuditLog
from swarmdeck.services.common import db_now
from swarmdeck.wire.errors import ErrorCode, SwarmError

GENESIS_HASH = "0" * 64
ACTOR_KINDS = ("owner", "operator", "node", "system")
_LOCK_KEY = 0x726F795F61756469  # "roy_audi" в hex, стабильный ключ advisory lock
MAX_ACTION = 128
MAX_TARGET = 512


def _canonical(
    *,
    at: datetime,
    actor_kind: str,
    actor_id: str | None,
    action: str,
    target: str,
    payload: dict[str, Any],
    prev_hash: str,
) -> str:
    body = {
        "at": at.isoformat(),
        "actor_kind": actor_kind,
        "actor_id": actor_id,
        "action": action,
        "target": target,
        "payload": payload,
        "prev_hash": prev_hash,
    }
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


async def append(
    session: AsyncSession,
    *,
    actor_kind: str,
    actor_id: uuid.UUID | None,
    action: str,
    target: str = "",
    payload: dict[str, Any] | None = None,
) -> RoyAuditLog:
    """Добавить запись. Advisory lock сериализует построение цепочки между процессами."""
    if actor_kind not in ACTOR_KINDS:
        raise SwarmError(ErrorCode.validation_error)
    if not action or len(action) > MAX_ACTION or len(target) > MAX_TARGET:
        raise SwarmError(ErrorCode.validation_error)
    body = dict(payload or {})
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})
    prev = (
        await session.scalar(select(RoyAuditLog.hash).order_by(RoyAuditLog.seq.desc()).limit(1))
    ) or GENESIS_HASH
    at = await db_now(session)
    row = RoyAuditLog(
        at=at,
        actor_kind=actor_kind,
        actor_id=actor_id,
        action=action,
        target=target,
        payload=body,
        prev_hash=prev,
        hash=_canonical(
            at=at,
            actor_kind=actor_kind,
            actor_id=None if actor_id is None else str(actor_id),
            action=action,
            target=target,
            payload=body,
            prev_hash=prev,
        ),
    )
    session.add(row)
    await session.flush()
    return row


async def append_legacy(
    session: AsyncSession,
    *,
    actor_id: uuid.UUID,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    before: dict[str, Any],
    after: dict[str, Any],
    revision: int,
    actor_kind: str = "owner",
    target: str | None = None,
) -> RoyAuditLog:
    """Запись в единый журнал в форме старого `audit_log` (writer'ы до перехода).

    Старые поля (`entity_type`, `entity_id`, `before_state`, `after_state`, `revision`)
    сохраняются внутри `payload`: совместимое представление `audit_log` (view) собирается
    из этой же записи, второй таблицы больше нет.
    """
    payload = {
        "audit_id": str(uuid.uuid4()),
        "actor_id": str(actor_id),
        "entity_type": entity_type,
        "entity_id": str(entity_id),
        "before_state": json.loads(json.dumps(before, default=str, ensure_ascii=False)),
        "after_state": json.loads(json.dumps(after, default=str, ensure_ascii=False)),
        "revision": int(revision),
    }
    return await append(
        session,
        actor_kind=actor_kind,
        actor_id=actor_id,
        action=action,
        target=target if target is not None else f"{entity_type}:{entity_id}",
        payload=payload,
    )


async def list_entries(session: AsyncSession, *, limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 1000))
    rows = (
        await session.scalars(
            select(RoyAuditLog).order_by(RoyAuditLog.seq.desc()).limit(limit)
        )
    ).all()
    return [
        {
            "seq": row.seq,
            "at": row.at.isoformat(),
            "actor_kind": row.actor_kind,
            "actor_id": None if row.actor_id is None else str(row.actor_id),
            "action": row.action,
            "target": row.target,
            "payload": row.payload,
            "prev_hash": row.prev_hash,
            "hash": row.hash,
        }
        for row in rows
    ]


async def verify(session: AsyncSession) -> dict[str, Any]:
    """Проверить цепочку целиком; при первом разрыве вернуть seq и причину."""
    rows = (await session.scalars(select(RoyAuditLog).order_by(RoyAuditLog.seq.asc()))).all()
    prev = GENESIS_HASH
    for row in rows:
        if row.prev_hash != prev:
            return {"ok": False, "checked": len(rows), "broken_at": row.seq, "reason": "prev_hash"}
        expected = _canonical(
            at=row.at,
            actor_kind=row.actor_kind,
            actor_id=None if row.actor_id is None else str(row.actor_id),
            action=row.action,
            target=row.target,
            payload=row.payload,
            prev_hash=row.prev_hash,
        )
        if expected != row.hash:
            return {"ok": False, "checked": len(rows), "broken_at": row.seq, "reason": "hash"}
        prev = row.hash
    return {"ok": True, "checked": len(rows), "broken_at": None, "reason": None}