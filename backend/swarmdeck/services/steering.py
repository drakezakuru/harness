"""B3: живое управление. Владелец дописывает указание или меняет цель; агент забирает накопленное одним блоком перед шагом."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import Task
from swarmdeck.core.models.harness_control import HarnessOverrideEvidence
from swarmdeck.core.models.royal import TaskOverride
from swarmdeck.services import harness_context
from swarmdeck.wire.enums import TERMINAL_TASK_STATES
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

MAX_TEXT = 4000
HEADER = "[УКАЗАНИЯ ВЛАДЕЛЬЦА]"
_KINDS = ("steer", "goal")


async def add(session: AsyncSession, task_id: uuid.UUID, kind: str, text: str, *, owner_id=None,
              override_id: uuid.UUID | None = None) -> dict[str, Any]:
    """`override_id` — необязательный идемпотентный ключ клиента: повтор с тем же телом возвращает ту же запись, с другим — конфликт.
    Без него поведение прежнее (каждый POST — новое указание, ответ `{override_id, kind, pending}` без изменений)."""
    if owner_id is not None:
        from swarmdeck.services.tasks import require_owner
        await require_owner(session, task_id, owner_id)
    if kind not in _KINDS or not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="text", code="invalid")])
    task = await session.scalar(select(Task).where(Task.id == task_id).with_for_update())
    if task is None:
        raise SwarmError(ErrorCode.not_found)
    if task.state in {s.value for s in TERMINAL_TASK_STATES}:
        raise SwarmError(ErrorCode.state_conflict)
    if override_id is not None:
        prior = await session.scalar(select(TaskOverride).where(TaskOverride.id == override_id).with_for_update())
        if prior is not None:
            if (prior.task_id, prior.kind, prior.text) != (task_id, kind, text.strip()):
                raise SwarmError(ErrorCode.idempotency_conflict)
            return {"override_id": str(prior.id), "kind": prior.kind, "pending": prior.consumed_at is None}
    row = TaskOverride(id=override_id or uuid.uuid4(), task_id=task_id, kind=kind, text=text.strip())
    session.add(row)
    await session.flush()
    return {"override_id": str(row.id), "kind": kind, "pending": True}


async def list_for_task(session: AsyncSession, task_id: uuid.UUID, *, owner_id=None) -> list[dict[str, Any]]:
    if owner_id is not None:
        from swarmdeck.services.tasks import require_owner
        await require_owner(session, task_id, owner_id)
    rows = (await session.scalars(select(TaskOverride).where(TaskOverride.task_id == task_id).order_by(TaskOverride.created_at))).all()
    seen: dict[uuid.UUID, set[str]] = {}
    if rows:
        for oid, phase in (await session.execute(select(HarnessOverrideEvidence.override_id, HarnessOverrideEvidence.phase)
                                                  .where(HarnessOverrideEvidence.task_id == task_id))).all():
            seen.setdefault(oid, set()).add(phase)
    # `pending` прежний (consumed_at пуст); delivered/applied — отдельные доказательства harness, не его замена.
    return [{"override_id": str(r.id), "kind": r.kind, "text": r.text, "pending": r.consumed_at is None,
             "delivered": "delivered" in seen.get(r.id, ()), "applied": "applied" in seen.get(r.id, ())} for r in rows]


def merge(rows: list[TaskOverride]) -> str | None:
    """Несколько указаний подряд склеиваются в один блок; смена цели идёт отдельным абзацем и вытесняет прежний фокус."""
    if not rows:
        return None
    parts = [HEADER]
    for r in rows:
        if r.kind == "goal":
            parts.append(f"НОВАЯ ЦЕЛЬ (прежние попытки считай законченными, ориентируйся на неё): {r.text}")
        else:
            parts.append(f"- {r.text}")
    return "\n".join(parts)


async def take_pending(session: AsyncSession, task_id: uuid.UUID) -> str | None:
    """Забирает неотданные указания и помечает их выданными (ровно один агент читает и применяет)."""
    task = await session.get(Task, task_id)
    if task is not None and harness_context.is_harness(task.params):
        return None  # у harness своё доставка/применение (`harness_control`): чтение не равно применению, consumed_at не трогаем
    rows = list((await session.scalars(
        select(TaskOverride).where(TaskOverride.task_id == task_id, TaskOverride.consumed_at.is_(None))
        .order_by(TaskOverride.created_at).with_for_update(skip_locked=True)
    )).all())
    if not rows:
        return None
    await session.execute(update(TaskOverride).where(TaskOverride.id.in_([r.id for r in rows])).values(consumed_at=func.now()))
    return merge(rows)

