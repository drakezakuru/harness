"""Unique, stable display names for task agents."""

from __future__ import annotations

import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import AgentName
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

POOL = (
    "Трудяжка", "Милашка", "Залупашка", "Пирожок", "Бублик", "Шнырь", "Ворчун",
    "Хомяк", "Тихоня", "Бегемотик", "Колобок", "Тараканище", "Мурзилка", "Пончик",
    "Хрюндель", "Ёжик", "Кукурузина", "Бармалей", "Лапоть", "Снуппи",
    "Кренделёк", "Капустинка", "Квасик", "Пельмешек", "Котлета", "Шарлотка",
    "Карамелька", "Батончик", "Сухарик", "Ватрушка", "Кексик", "Чебурек",
    "Плюшка", "Горошина", "Кабачок", "Огурчик", "Редиска", "Свёкла", "Репка",
    "Картошечка", "Крошка", "Пуговка", "Кнопка", "Пружинка", "Шпунтик",
    "Фунтик", "Пузырёк", "Клякса", "Клямка", "Пыхтелка", "Шуршик", "Барабашка",
    "Бубенчик", "Зефирка", "Ириска", "Мармеладка", "Кукушечка", "Сорока",
    "Попрыгун", "Ухват", "Самоварчик", "Коврижка", "Тефтелька", "Леденец",
    "Бурундук", "Кротик", "Барсучок", "Филимон", "Топтыжка", "Мотылёк",
    "Кузнечик", "Пингвинчик", "Пушистик", "Лапушка", "Чижик", "Карапуз",
    "Шуршавчик", "Хрустик", "Мякиш", "Тумбочка", "Барбариска",
)
_LOCK_ID = 1_947_503_281


def _uuid(value: uuid.UUID | str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def _name(value: str) -> str:
    if not isinstance(value, str):
        raise SwarmError(ErrorCode.validation_error)
    result = value.strip()
    if not result or len(result) > 80 or any(ord(char) < 32 for char in result):
        raise SwarmError(ErrorCode.validation_error)
    return result


async def _lock_names(session: AsyncSession) -> None:
    await session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": _LOCK_ID})


async def _used_names(session: AsyncSession) -> set[str]:
    rows = (await session.execute(select(AgentName.name, AgentName.previous_names))).all()
    used: set[str] = set()
    for current, previous in rows:
        used.add(current)
        used.update(previous or ())
    return used


def _next_name(used: set[str]) -> str:
    candidate = next((entry for entry in POOL if entry not in used), None)
    if candidate is not None:
        return candidate
    suffix = 2
    while True:
        candidate = next((f"{entry}-{suffix}" for entry in POOL if f"{entry}-{suffix}" not in used), None)
        if candidate is not None:
            return candidate
        suffix += 1


async def assign(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    role: str,
    *,
    run_id: uuid.UUID | str | None = None,
) -> AgentName:
    """Assign once per task; optionally attach its first run."""
    parsed_task = _uuid(task_id)
    parsed_run = None if run_id is None else _uuid(run_id)
    current = await session.scalar(select(AgentName).where(AgentName.task_id == parsed_task))
    if current is not None:
        if current.role != role:
            current.role = role  # имя принадлежит задаче; роль в записи следует за ролью задачи
        if parsed_run is not None and current.run_id is None:
            current.run_id = parsed_run
        await session.flush()
        return current

    await _lock_names(session)
    current = await session.scalar(select(AgentName).where(AgentName.task_id == parsed_task))
    if current is not None:
        if current.role != role:
            current.role = role  # имя принадлежит задаче; роль в записи следует за ролью задачи
        if parsed_run is not None and current.run_id is None:
            current.run_id = parsed_run
        await session.flush()
        return current

    used = await _used_names(session)
    candidate = _next_name(used)
    row = AgentName(
        id=uuid.uuid4(), name=candidate, task_id=parsed_task, run_id=parsed_run,
        role=role, previous_names=[],
    )
    session.add(row)
    await session.flush()
    return row


async def get_for_task(session: AsyncSession, task_id: uuid.UUID | str) -> AgentName | None:
    return await session.scalar(select(AgentName).where(AgentName.task_id == _uuid(task_id)))


async def rename(
    session: AsyncSession,
    name_id: uuid.UUID | str,
    new_name: str,
    *,
    expected_revision: int,
    actor_id: uuid.UUID | str,
) -> AgentName:
    parsed_id = _uuid(name_id)
    parsed_actor = _uuid(actor_id)
    cleaned = _name(new_name)
    await _lock_names(session)
    row = await session.scalar(select(AgentName).where(AgentName.id == parsed_id).with_for_update())
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if row.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    if cleaned == row.name:
        return row

    used = await _used_names(session)
    if cleaned in used:
        raise SwarmError(ErrorCode.state_conflict)
    old_name = row.name
    row.previous_names = [*(row.previous_names or ()), old_name]
    row.name = cleaned
    row.revision += 1
    await session.flush()
    await roy_audit.append_legacy(
        session,
        actor_id=parsed_actor,
        action="agent_name.renamed",
        entity_type="agent_name",
        entity_id=row.id,
        before={"name": old_name},
        after={"name": row.name},
        revision=row.revision,
    )
    return row


def as_dict(row: AgentName) -> dict[str, object]:
    return {
        "id": str(row.id), "name": row.name, "task_id": str(row.task_id),
        "run_id": None if row.run_id is None else str(row.run_id), "role": row.role,
        "assigned_at": format_time(row.assigned_at), "revision": int_to_rev(row.revision),
    }
