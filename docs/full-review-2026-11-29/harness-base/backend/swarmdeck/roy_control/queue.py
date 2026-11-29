"""Очередь роя поверх `tasks` + `roy_job_specs`.

Состояние задачи остаётся в `tasks` (один источник истины), спецификация роя — рядом.
`claim` берёт строку под `FOR UPDATE SKIP LOCKED`, поэтому два воркера не получают одну
задачу. `lease_epoch` — fencing: `complete` со старым epoch отклоняется. Падение воркера
возвращает задачу в очередь через 15 минут (`reap_stale`). Ошибка исполнителя даёт до двух
автоматических повторов с задержкой 1 и 2 минуты, затем задача терминально `failed`.

Зависимости плана (`roy_depends_on`) и требования к возможностям узла (`capabilities`)
проверяются до выдачи: задача не уходит, пока все зависимости не `done`, а набор требуемых
возможностей не является подмножеством возможностей узла.

Режим «мышления» (`reasoning`) приходит вьюхе задачи из настроек роли: воркер и лаунчер
живут в другом процессе и своих настроек владельца не видят, поэтому мастер обязан
передать вариант вместе с задачей.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, bindparam, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import Task
from swarmdeck.core.models.roy_control import RoyJobSpec, RoyNode
from swarmdeck.roy_control import budget as roy_budget
from swarmdeck.runtime.dense import (
    DEFAULT_LIGHT_KIND,
    LIGHT_KINDS,
    RUNTIME_IN_PROCESS,
    RUNTIME_PROCESS,
    RUNTIMES,
)
from swarmdeck.services.common import database_errors, db_now
from swarmdeck.services.task_metrics import record_task_metrics
from swarmdeck.wire.errors import ErrorCode, SwarmError

REQUEUE_AFTER_MINUTES = 15
MAX_RETRIES = 2
MAX_RETRY = MAX_RETRIES  # обратная совместимость для старых импортов
RETRY_DELAY_MINUTES = (1, 2)
MAX_PROMPT = 32 * 1024
MAX_TITLE = 200
MAX_ZONE = 64
MAX_ROLE = 64
MAX_IDEMPOTENCY = 200
MAX_LIGHT_SLOTS = 1024
ACTIVE_STATES = ("starting", "running")
TERMINAL_STATES = ("done", "failed", "cancelled")
ZERO_OWNER = uuid.UUID(int=0)


@dataclass(frozen=True)
class ClaimResult:
    job: dict[str, Any] | None
    reason: str


def _advisory(key: str) -> int:
    import hashlib

    digest = hashlib.sha256(key.encode("utf-8")).digest()[:8]
    return int.from_bytes(digest, "big", signed=True)


def _text(value: Any, *, limit: int, field: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SwarmError(ErrorCode.validation_error)
    value = value.strip()
    if (not value and not allow_empty) or len(value) > limit:
        raise SwarmError(ErrorCode.validation_error)
    if not all(ch.isprintable() or ch in "\n\r\t" for ch in value):
        raise SwarmError(ErrorCode.validation_error)
    return value


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _retry_delay_minutes(retry_count: int) -> int:
    """Задержка перед повтором: 1-я попытка — 1 минута, 2-я — 2 минуты."""
    index = max(0, min(retry_count, len(RETRY_DELAY_MINUTES) - 1))
    return RETRY_DELAY_MINUTES[index]


def _depends_on(task: Task) -> tuple[uuid.UUID, ...]:
    """ID задач-зависимостей из `params.roy_depends_on`; битое значение навсегда блокирует выдачу."""
    raw = task.params.get("roy_depends_on") if isinstance(task.params, dict) else None
    if not raw:
        return ()
    result: list[uuid.UUID] = []
    for value in raw:
        try:
            result.append(value if isinstance(value, uuid.UUID) else uuid.UUID(str(value)))
        except (TypeError, ValueError, AttributeError):
            result.append(uuid.UUID(int=0))  # несуществующая зависимость: задача не готова
    return tuple(result)


def _node_capabilities(node: RoyNode, capacity: dict[str, Any]) -> frozenset[str]:
    """Возможности узла: постоянные роли + то, что воркер сообщил в claim.

    Отдельной колонки `roy_nodes.capabilities` в схеме волны 1 нет; роли узла — устойчивый
    набор возможностей (swarmdeck/site/game/...), а воркер может добавить динамические
    (например, `gpu`) полем `capabilities` в теле claim.
    """
    reported = capacity.get("capabilities")
    dynamic = {cap for cap in reported if isinstance(cap, str)} if isinstance(reported, list) else set()
    return frozenset(set(node.roles or ()) | dynamic)


def _capabilities_fit(spec: RoyJobSpec, available: frozenset[str]) -> bool:
    required = {cap for cap in (spec.capabilities or ()) if isinstance(cap, str)}
    return required <= set(available)


async def _ready_dependencies(session: AsyncSession, rows: list[tuple[Task, RoyJobSpec]]) -> dict[uuid.UUID, bool]:
    """Для каждой задачи — все ли её зависимости в `done` (отсутствующая = не готова)."""
    deps: dict[uuid.UUID, tuple[uuid.UUID, ...]] = {}
    all_ids: set[uuid.UUID] = set()
    for task, _spec in rows:
        ids = _depends_on(task)
        if ids:
            deps[task.id] = ids
            all_ids.update(ids)
    states: dict[uuid.UUID, str] = {}
    if all_ids:
        states = {
            task_id: state
            for task_id, state in (
                await session.execute(select(Task.id, Task.state).where(Task.id.in_(all_ids)))
            ).all()
        }
    return {
        task_id: all(states.get(dep) == "done" for dep in ids)
        for task_id, ids in deps.items()
    }


def _schedule_retry(task: Task, spec: RoyJobSpec, *, now: datetime) -> int:
    """Вернуть задачу в очередь с задержкой; вернуть номер повтора (1 или 2)."""
    spec.retry_count += 1
    delay = _retry_delay_minutes(spec.retry_count - 1)
    task.state = "queued"
    task.result_outcome = None
    task.revision += 1
    task.queued_at = now
    task.run_now_at = now + timedelta(minutes=delay)
    task.updated_at = now
    spec.lease_epoch += 1
    spec.claimed_by_node_id = None
    spec.claimed_at = None
    spec.started_at = None
    spec.finished_at = None
    spec.last_heartbeat_at = None
    spec.updated_at = now
    return spec.retry_count


def _job_view(
    task: Task,
    spec: RoyJobSpec,
    *,
    agent_name: str | None = None,
    replayed: bool = False,
) -> dict[str, Any]:
    return {
        "job_id": str(task.id),
        "wave_id": None if spec.wave_id is None else str(spec.wave_id),
        "title": spec.title,
        "prompt": task.goal,
        "zone": spec.zone,
        "state": task.state,
        "runtime": spec.runtime,
        "light_kind": (
            task.params.get("light_kind", DEFAULT_LIGHT_KIND)
            if spec.runtime == RUNTIME_IN_PROCESS and isinstance(task.params, dict)
            else None
        ),
        "node_id": None
        if spec.claimed_by_node_id is None and spec.node_pin is None
        else str(spec.claimed_by_node_id or spec.node_pin),
        "claimed_by_node_id": None
        if spec.claimed_by_node_id is None
        else str(spec.claimed_by_node_id),
        "node_pin": None if spec.node_pin is None else str(spec.node_pin),
        "agent_name": agent_name,
        "role": spec.role,
        "model": spec.model,
        "bridge": spec.bridge,
        "budget_limit": None if spec.budget_limit is None else str(spec.budget_limit),
        "requires": spec.requires,
        "capabilities": list(spec.capabilities),
        "priority": task.priority,
        "lease_epoch": spec.lease_epoch,
        "stop_epoch": spec.stop_epoch,
        "retry_count": spec.retry_count,
        "depends_on": [str(dep) for dep in _depends_on(task)],
        "run_now_at": _iso(task.run_now_at),
        "idempotency_key": spec.idempotency_key,
        "result": task.result,
        "revision": str(task.revision),
        "created_at": _iso(spec.created_at),
        "queued_at": _iso(task.queued_at),
        "claimed_at": _iso(spec.claimed_at),
        "started_at": _iso(spec.started_at),
        "finished_at": _iso(spec.finished_at),
        "last_heartbeat_at": _iso(spec.last_heartbeat_at),
        "owner_id": None if spec.owner_id is None else str(spec.owner_id),
        "replayed": replayed,
    }


async def _locked(session: AsyncSession, job_id: uuid.UUID) -> tuple[Task, RoyJobSpec]:
    row = (
        await session.execute(
            select(Task, RoyJobSpec)
            .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
            .where(Task.id == job_id)
            .with_for_update(of=[Task, RoyJobSpec])
            .execution_options(populate_existing=True)
        )
    ).first()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row[0], row[1]


async def _lock_node(session: AsyncSession, node_id: uuid.UUID) -> RoyNode | None:
    return await session.scalar(
        select(RoyNode)
        .where(RoyNode.node_id == node_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _active_on_node(
    session: AsyncSession, node_id: uuid.UUID, *, runtime: str | None = None
) -> int:
    statement = (
        select(func.count())
        .select_from(RoyJobSpec)
        .join(Task, Task.id == RoyJobSpec.task_id)
        .where(
            RoyJobSpec.claimed_by_node_id == node_id,
            Task.state.in_(ACTIVE_STATES),
        )
    )
    if runtime is not None:
        statement = statement.where(RoyJobSpec.runtime == runtime)
    return int((await session.scalar(statement)) or 0)


async def _release_slot(session: AsyncSession, node_id: uuid.UUID) -> None:
    """Освободить слоты: счётчики приводятся к фактическому числу активных задач узла.

    `active_slots`/`active_light_slots` — резервы, взятые в claim, раздельно по рантайму
    (тяжёлые `process` и лёгкие `in-process`). Состояние задачи и счётчики меняются в одной
    транзакции, поэтому после завершения/отмены достаточно пересчитать активные строки:
    это ещё и лечит расхождение, оставшееся от старых версий или ручных правок.
    """
    node = await _lock_node(session, node_id)
    if node is None:
        return
    node.active_slots = await _active_on_node(session, node_id, runtime=RUNTIME_PROCESS)
    node.active_light_slots = await _active_on_node(session, node_id, runtime=RUNTIME_IN_PROCESS)
    node.updated_at = await db_now(session)


async def _subtree_ids(session: AsyncSession, task_id: uuid.UUID) -> set[uuid.UUID]:
    tree = select(Task.id, Task.parent_id).where(Task.id == task_id).cte(
        name="roy_cancel_subtree", recursive=True
    )
    tree = tree.union(
        select(Task.id, Task.parent_id).join(tree, Task.parent_id == tree.c.id)
    )
    return set((await session.scalars(select(tree.c.id))).all())


@database_errors
async def enqueue(
    session: AsyncSession,
    *,
    prompt: Any,
    title: Any = "",
    zone: Any = "swarmdeck",
    role: Any = "coder",
    runtime: Any = RUNTIME_PROCESS,
    model: str | None = None,
    bridge: str | None = None,
    budget_limit: Decimal | None = None,
    requires: dict[str, Any] | None = None,
    node_pin: uuid.UUID | None = None,
    capabilities: list[str] | None = None,
    depends_on: list[uuid.UUID | str] | None = None,
    idempotency_key: Any = None,
    priority: int = 0,
    owner_id: uuid.UUID | None = None,
    wave_id: uuid.UUID | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Поставить задачу. Повтор с тем же `idempotency_key` возвращает ту же задачу."""
    from swarmdeck.services.harness_context import is_harness
    if is_harness(params):
        raise SwarmError(ErrorCode.unsupported_feature)
    goal = _text(prompt, limit=MAX_PROMPT, field="prompt")
    job_title = _text(title, limit=MAX_TITLE, field="title", allow_empty=True) or goal.splitlines()[0][:MAX_TITLE]
    job_zone = _text(zone, limit=MAX_ZONE, field="zone")
    job_role = _text(role, limit=MAX_ROLE, field="role")
    if job_role == "auto":  # как tasks.create_task: в ck_tasks_role роли auto нет, базовая — researcher
        job_role = "researcher"
    if not isinstance(runtime, str) or runtime not in RUNTIMES:
        raise SwarmError(ErrorCode.validation_error)
    key = None if idempotency_key in (None, "") else _text(
        idempotency_key, limit=MAX_IDEMPOTENCY, field="idempotency_key"
    )
    if type(priority) is not int or not -1000 <= priority <= 1000:
        raise SwarmError(ErrorCode.validation_error)
    if requires is not None and not isinstance(requires, dict):
        raise SwarmError(ErrorCode.validation_error)
    caps = list(capabilities or [])
    if not all(isinstance(cap, str) and 0 < len(cap) <= 64 for cap in caps):
        raise SwarmError(ErrorCode.validation_error)
    if depends_on is not None and not isinstance(depends_on, list):
        raise SwarmError(ErrorCode.validation_error)
    dependency_ids: list[str] = []
    for value in depends_on or []:
        try:
            dependency_ids.append(str(value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))))
        except (TypeError, ValueError, AttributeError):
            raise SwarmError(ErrorCode.validation_error) from None
    if len(dependency_ids) != len(set(dependency_ids)):
        raise SwarmError(ErrorCode.validation_error)
    extra = dict(params or {})
    if "roy_depends_on" in extra:
        raise SwarmError(ErrorCode.validation_error)
    if runtime == RUNTIME_IN_PROCESS:
        kind = extra.get("light_kind", DEFAULT_LIGHT_KIND)
        if not isinstance(kind, str) or kind not in LIGHT_KINDS:
            raise SwarmError(ErrorCode.validation_error)
    elif "light_kind" in extra:
        raise SwarmError(ErrorCode.validation_error)
    task_params: dict[str, Any] = {**extra}
    if dependency_ids:
        task_params["roy_depends_on"] = dependency_ids

    if key is not None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _advisory(f"roy-enqueue:{key}")}
        )
        existing = (
            await session.execute(
                select(Task, RoyJobSpec)
                .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
                .where(RoyJobSpec.idempotency_key == key)
            )
        ).first()
        if existing is not None:
            task, spec = existing
            if (
                task.goal != goal
                or spec.zone != job_zone
                or spec.title != job_title
                or spec.role != job_role
                or spec.runtime != runtime
                or [str(dep) for dep in _depends_on(task)] != dependency_ids
                or {k: v for k, v in task.params.items() if k != "roy_depends_on"} != extra
            ):
                raise SwarmError(ErrorCode.idempotency_conflict)
            return _job_view(task, spec, replayed=True)

    now = await db_now(session)
    task_id = uuid.uuid4()
    task = Task(
        id=task_id,
        parent_id=None,
        root_id=task_id,
        retry_of=None,
        depth=0,
        role=job_role,
        source="owner",
        goal=goal,
        params=task_params,
        important=False,
        priority=priority,
        input_artifact_ids=[],
        created_by=owner_id or ZERO_OWNER,
        state="queued",
        revision=1,
        queued_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(task)
    spec = RoyJobSpec(
        task_id=task_id,
        wave_id=wave_id,
        title=job_title,
        zone=job_zone,
        role=job_role,
        runtime=runtime,
        model=model,
        bridge=bridge,
        budget_limit=budget_limit,
        requires=dict(requires or {}),
        node_pin=node_pin,
        capabilities=caps,
        idempotency_key=key,
        owner_id=owner_id,
        created_at=now,
        updated_at=now,
    )
    session.add(spec)
    await session.flush()
    return _job_view(task, spec)


def _capacity_fits(requires: dict[str, Any], capacity: dict[str, Any]) -> bool:
    pairs = (
        ("ram_mb", "free_ram_mb"),
        ("cpu", "free_cpu"),
        ("disk_gb", "disk_free_gb"),
    )
    for need_key, have_key in pairs:
        need = requires.get(need_key)
        if need is None:
            continue
        try:
            need_value = float(need)
        except (TypeError, ValueError):
            return False
        if have_key not in capacity or capacity[have_key] is None:
            continue  # воркер не сообщил ресурс — не выдумываем отказ
        try:
            if float(capacity[have_key]) < need_value:
                return False
        except (TypeError, ValueError):
            return False
    return True


@database_errors
async def claim(
    session: AsyncSession,
    *,
    node_id: uuid.UUID,
    capacity: dict[str, Any] | None = None,
    runtime: str | None = None,
) -> ClaimResult:
    """Взять одну задачу под `FOR UPDATE SKIP LOCKED`.

    Плотный режим: слоты раздельные по рантайму. Тяжёлые (`process`) занимают
    `max_agents`/`active_slots`, лёгкие (`in-process`) — объявленные узлом
    `max_light_agents`/`active_light_slots`. Задача не выдаётся узлу без свободного
    слота нужного типа. `capacity["light_slots"]` — declaration узла: воркер объявляет
    ёмкость лёгких слотов, и она сохраняется в реестре (`roy_nodes`).
    `runtime` в запросе — фильтр рантайма (воркер просит только лёгкие, когда тяжёлые
    слоты заняты).
    """
    capacity = dict(capacity or {})
    if runtime is not None and runtime not in RUNTIMES:
        raise SwarmError(ErrorCode.validation_error)
    node = await _lock_node(session, node_id)
    if node is None:
        raise SwarmError(ErrorCode.not_found)
    if not node.enabled or node.health_failures >= 3:
        return ClaimResult(None, "node_unavailable")
    if node.draining:
        return ClaimResult(None, "node_draining")

    declared_light = capacity.get("light_slots")
    if declared_light is not None:
        if type(declared_light) is not int or not 0 <= declared_light <= MAX_LIGHT_SLOTS:
            raise SwarmError(ErrorCode.validation_error)
        node.max_light_agents = declared_light

    active_heavy = await _active_on_node(session, node_id, runtime=RUNTIME_PROCESS)
    active_light = await _active_on_node(session, node_id, runtime=RUNTIME_IN_PROCESS)
    # Слот занимается здесь же, под блокировкой строки узла: два параллельных claim
    # не могут одновременно увидеть одно и то же число свободных слотов.
    heavy_free = max(0, node.max_agents - active_heavy)
    light_free = max(0, node.max_light_agents - active_light)
    if runtime == RUNTIME_PROCESS and heavy_free == 0:
        return ClaimResult(None, "node_at_capacity")
    if runtime == RUNTIME_IN_PROCESS and light_free == 0:
        return ClaimResult(None, "node_at_capacity")
    if heavy_free == 0 and light_free == 0:
        return ClaimResult(None, "node_at_capacity")

    zone_filter = or_(
        RoyJobSpec.node_pin == node_id,
        and_(RoyJobSpec.node_pin.is_(None), RoyJobSpec.zone.in_(list(node.roles))),
    )
    age_bonus = func.floor(func.extract("epoch", func.now() - Task.queued_at) / 600)
    statement = (
        select(Task, RoyJobSpec)
        .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
        .where(
            Task.state == "queued",
            ((func.jsonb_typeof(Task.params) == "object") & Task.params.has_key("harness_v1")).is_not(True),
            or_(Task.run_now_at.is_(None), Task.run_now_at <= func.now()),
            zone_filter,
        )
        .order_by((Task.priority + age_bonus).desc(), Task.queued_at.asc(), Task.id.asc())
        .limit(100)
        .with_for_update(skip_locked=True, of=Task)
        .execution_options(populate_existing=True)
    )
    if runtime is not None:
        statement = statement.where(RoyJobSpec.runtime == runtime)
    rows = (await session.execute(statement)).all()
    if not rows:
        return ClaimResult(None, "no_eligible_jobs")

    available = _node_capabilities(node, capacity)
    dependency_ready = await _ready_dependencies(session, rows)
    chosen: tuple[Task, RoyJobSpec] | None = None
    budget_blocked: str | None = None
    capability_blocked = 0
    dependency_blocked = 0
    slot_blocked = 0
    for task, spec in rows:
        if spec.runtime == RUNTIME_IN_PROCESS:
            if light_free == 0:
                slot_blocked += 1
                continue
        elif heavy_free == 0:
            slot_blocked += 1
            continue
        if not _capabilities_fit(spec, available):
            capability_blocked += 1
            continue
        if not dependency_ready.get(task.id, True):
            dependency_blocked += 1
            continue
        if not _capacity_fits(spec.requires or {}, capacity):
            continue
        reason = await roy_budget.claim_reason(session, spec)
        if reason is not None:
            budget_blocked = budget_blocked or reason
            continue
        chosen = (task, spec)
        break
    if chosen is None:
        if budget_blocked is not None:
            return ClaimResult(None, budget_blocked)
        if slot_blocked and not capability_blocked and not dependency_blocked:
            return ClaimResult(None, "node_at_capacity")
        if dependency_blocked and not capability_blocked:
            return ClaimResult(None, "dependencies_pending")
        if capability_blocked:
            return ClaimResult(None, "insufficient_capabilities")
        return ClaimResult(None, "insufficient_resources")

    task, spec = chosen
    # Настройки роли читаются один раз на выдачу: claim редкий, а кэш здесь не нужен.
    # Импорт локальный — `agent_model_settings` тянет события и аудит, рою они не нужны.
    from swarmdeck.services import agent_model_settings

    effort = await agent_model_settings.reasoning_effort_for_role(session, spec.role)
    now = await db_now(session)
    spec.claimed_by_node_id = node_id
    spec.claimed_at = now
    spec.last_heartbeat_at = now
    spec.lease_epoch += 1
    spec.updated_at = now
    task.state = "starting"
    task.revision += 1
    task.run_now_at = None
    task.updated_at = now
    node.last_seen_at = now
    if spec.runtime == RUNTIME_IN_PROCESS:
        node.active_light_slots = active_light + 1
    else:
        node.active_slots = active_heavy + 1
    await session.flush()
    job = _job_view(task, spec)
    job["reasoning"] = effort
    return ClaimResult(job, "claimed")


@database_errors
async def heartbeat(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    node_id: uuid.UUID,
    lease_epoch: int | None = None,
) -> dict[str, Any]:
    task, spec = await _locked(session, job_id)
    if spec.claimed_by_node_id != node_id:
        raise SwarmError(ErrorCode.forbidden)
    if task.state in TERMINAL_STATES:
        # Отмена уже зафиксирована: отдаём воркеру stop_epoch, чтобы он погасил группу
        # процессов, а не только забыл задачу. Для done/failed сохраняем прежний 409.
        if task.state == "cancelled":
            return _job_view(task, spec)
        raise SwarmError(ErrorCode.stale_run)
    if lease_epoch is not None and lease_epoch != spec.lease_epoch:
        raise SwarmError(ErrorCode.stale_run)
    now = await db_now(session)
    task.state = "running"
    task.revision += 1
    task.updated_at = now
    spec.started_at = spec.started_at or now
    spec.last_heartbeat_at = now
    spec.updated_at = now
    node = await session.scalar(select(RoyNode).where(RoyNode.node_id == node_id))
    if node is not None:
        node.last_seen_at = now
    await session.flush()
    return _job_view(task, spec)


@database_errors
async def lock_worker_result(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    node_id: uuid.UUID,
    lease_epoch: int,
    stop_epoch: int | None = None,
    owner_first: bool = False,
) -> tuple[Task, RoyJobSpec]:
    """Проверить аренду под блокировкой, сохраняемой до коммита результата."""
    task, spec = await _locked(session, job_id)
    is_owner = spec.claimed_by_node_id == node_id
    if owner_first and not is_owner:
        raise SwarmError(ErrorCode.forbidden)
    if lease_epoch != spec.lease_epoch:
        raise SwarmError(ErrorCode.stale_run, "stale_lease: версия аренды устарела.")
    if not is_owner:
        raise SwarmError(ErrorCode.forbidden)
    if stop_epoch is not None and stop_epoch != spec.stop_epoch:
        raise SwarmError(ErrorCode.stale_run, "stale_lease: версия остановки устарела.")
    return task, spec


@database_errors
async def complete(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    node_id: uuid.UUID,
    lease_epoch: int,
    state: str,
    result: dict[str, Any] | None = None,
    stop_epoch: int | None = None,
) -> dict[str, Any]:
    if state not in ("done", "failed"):
        raise SwarmError(ErrorCode.validation_error)
    task, spec = await lock_worker_result(
        session, job_id=job_id, node_id=node_id, lease_epoch=lease_epoch, stop_epoch=stop_epoch,
    )
    if task.state in TERMINAL_STATES:
        if task.state == state:
            return _job_view(task, spec)  # повтор того же complete
        raise SwarmError(ErrorCode.stale_run)
    payload = dict(result or {})
    now = await db_now(session)
    if state == "failed" and spec.retry_count < MAX_RETRIES:
        task.result = payload  # последняя ошибка видна до следующей попытки
        _schedule_retry(task, spec, now=now)
        await session.flush()
        return _job_view(task, spec)
    outcome = "failed" if state == "failed" else (
        "partial" if payload.get("outcome") == "partial" else "completed"
    )
    was_active = task.state in ACTIVE_STATES
    task.state = state
    task.result_outcome = outcome
    task.result = payload
    task.revision += 1
    task.updated_at = now
    spec.finished_at = now
    spec.last_heartbeat_at = now
    spec.updated_at = now
    await record_task_metrics(
        session, task, now=now, retries=spec.retry_count,
        run_started_at=spec.started_at or spec.claimed_at,
    )
    await session.flush()
    if was_active and spec.claimed_by_node_id is not None:
        await _release_slot(session, spec.claimed_by_node_id)
    return _job_view(task, spec)


@database_errors
async def cancel(
    session: AsyncSession, *, job_id: uuid.UUID, reason: str = "owner_cancel"
) -> dict[str, Any]:
    parent, parent_spec = await _locked(session, job_id)
    if parent.state in TERMINAL_STATES:
        return _job_view(parent, parent_spec)
    now = await db_now(session)
    ids = await _subtree_ids(session, job_id)
    tasks = (
        await session.scalars(
            select(Task).where(Task.id.in_(ids)).order_by(Task.id).with_for_update()
        )
    ).all()
    specs = (
        await session.scalars(
            select(RoyJobSpec).where(RoyJobSpec.task_id.in_(ids)).with_for_update()
        )
    ).all()
    by_task = {spec.task_id: spec for spec in specs}
    released: set[uuid.UUID] = set()
    children = 0
    for task in tasks:
        if task.state in TERMINAL_STATES:
            continue
        spec = by_task.get(task.id)
        if task.id != job_id:
            children += 1
        if spec is not None and task.state in ACTIVE_STATES and spec.claimed_by_node_id is not None:
            released.add(spec.claimed_by_node_id)
        task.state = "cancelled"
        task.result_outcome = "cancelled"
        task.result = {"reason": reason}
        task.revision += 1
        task.updated_at = now
        await record_task_metrics(
            session, task, now=now,
            retries=spec.retry_count if spec is not None else None,
            run_started_at=(spec.started_at or spec.claimed_at) if spec is not None else None,
        )
        if spec is not None:
            spec.stop_epoch += 1
            spec.finished_at = now
            spec.updated_at = now
    await session.flush()
    for node_id in sorted(released, key=str):
        await _release_slot(session, node_id)
    view = _job_view(parent, parent_spec)
    view["cancelled_children"] = children
    return view


@database_errors
async def retry(session: AsyncSession, *, job_id: uuid.UUID) -> dict[str, Any]:
    """Ручной повтор: те же лимиты 2 повтора и задержки 1/2 минуты, что у автоматических."""
    task, spec = await _locked(session, job_id)
    if task.state not in ("failed", "cancelled"):
        raise SwarmError(ErrorCode.state_conflict)
    if spec.retry_count >= MAX_RETRIES:
        raise SwarmError(ErrorCode.state_conflict)
    now = await db_now(session)
    task.result = None
    _schedule_retry(task, spec, now=now)
    await session.flush()
    return _job_view(task, spec)


@database_errors
async def reap_stale(session: AsyncSession, *, minutes: int = REQUEUE_AFTER_MINUTES) -> list[dict[str, Any]]:
    """Вернуть задачи без пульса: до двух повторов (1 и 2 минуты), дальше — failed.

    Старый epoch больше не сдаст результат.
    """
    if type(minutes) is not int or minutes <= 0:
        raise SwarmError(ErrorCode.validation_error)
    cutoff = func.now() - text("make_interval(mins => :m)").bindparams(bindparam("m", minutes))
    rows = (
        await session.execute(
            select(Task, RoyJobSpec)
            .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
            .where(
                Task.state.in_(ACTIVE_STATES),
                or_(
                    RoyJobSpec.last_heartbeat_at < cutoff,
                    and_(
                        RoyJobSpec.last_heartbeat_at.is_(None),
                        RoyJobSpec.claimed_at < cutoff,
                    ),
                ),
            )
            .order_by(Task.queued_at)
            .limit(500)
            .with_for_update(skip_locked=True, of=[Task, RoyJobSpec])
            .execution_options(populate_existing=True)
        )
    ).all()
    now = await db_now(session)
    report: list[dict[str, Any]] = []
    released: set[uuid.UUID] = set()
    for task, spec in rows:
        stale_epoch = spec.lease_epoch
        if spec.claimed_by_node_id is not None:
            released.add(spec.claimed_by_node_id)
        if spec.retry_count < MAX_RETRIES:
            task.state = "queued"
            task.result = None
            retry_count = _schedule_retry(task, spec, now=now)
            report.append({
                "job_id": str(task.id),
                "action": "requeued",
                "stale_epoch": stale_epoch,
                "retry_count": retry_count,
                "delay_minutes": _retry_delay_minutes(retry_count - 1),
            })
        else:
            task.state = "failed"
            task.result_outcome = "failed"
            task.result = {"reason": "stale_lease", "lease_epoch": stale_epoch}
            spec.lease_epoch += 1
            task.run_now_at = None
            task.revision += 1
            task.updated_at = now
            await record_task_metrics(
                session, task, now=now, retries=spec.retry_count,
                run_started_at=spec.started_at or spec.claimed_at,
            )
            spec.finished_at = now
            spec.updated_at = now
            report.append({"job_id": str(task.id), "action": "failed", "stale_epoch": stale_epoch})
    await session.flush()
    for node in sorted(released, key=str):
        await _release_slot(session, node)
    return report


@database_errors
async def stop_all(session: AsyncSession, *, node_id: uuid.UUID | None = None) -> int:
    """STOP ALL: отменить все незавершённые задачи (глобально или на узле)."""
    statement = (
        select(Task, RoyJobSpec)
        .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
        .where(Task.state.not_in(TERMINAL_STATES))
        .with_for_update(skip_locked=True, of=[Task, RoyJobSpec])
        .execution_options(populate_existing=True)
    )
    if node_id is not None:
        statement = statement.where(RoyJobSpec.claimed_by_node_id == node_id)
    rows = (await session.execute(statement.limit(5000))).all()
    now = await db_now(session)
    released: set[uuid.UUID] = set()
    for task, spec in rows:
        if task.state in ACTIVE_STATES and spec.claimed_by_node_id is not None:
            released.add(spec.claimed_by_node_id)
        task.state = "cancelled"
        task.result_outcome = "cancelled"
        task.result = {"reason": "stop_all"}
        task.revision += 1
        task.updated_at = now
        await record_task_metrics(
            session, task, now=now, retries=spec.retry_count,
            run_started_at=spec.started_at or spec.claimed_at,
        )
        spec.stop_epoch += 1
        spec.finished_at = now
        spec.updated_at = now
    await session.flush()
    for node in sorted(released, key=str):
        await _release_slot(session, node)
    return len(rows)


async def active_count(
    session: AsyncSession, node_id: uuid.UUID, *, runtime: str | None = None
) -> int:
    return await _active_on_node(session, node_id, runtime=runtime)


async def explain(
    session: AsyncSession, task: Task, spec: RoyJobSpec, node: RoyNode | None
) -> dict[str, Any]:
    """Почему задача ещё не взята (для узла из запроса или общая причина)."""
    if task.state != "queued":
        return {"ready": False, "reason": f"job_{task.state}"}
    if node is None:
        return {"ready": False, "reason": "no_node_selected"}
    reasons: list[str] = []
    if not node.enabled or node.health_failures >= 3:
        reasons.append("node_unavailable")
    if node.draining:
        reasons.append("node_draining")
    if spec.node_pin is not None and spec.node_pin != node.node_id:
        reasons.append("pinned_to_other_node")
    if spec.node_pin is None and spec.zone not in node.roles:
        reasons.append("zone_not_allowed")
    if spec.runtime == RUNTIME_IN_PROCESS:
        if node.max_light_agents <= 0:
            reasons.append("no_light_slots_declared")
        elif await active_count(session, node.node_id, runtime=RUNTIME_IN_PROCESS) >= node.max_light_agents:
            reasons.append("node_at_capacity")
    elif await active_count(session, node.node_id, runtime=RUNTIME_PROCESS) >= node.max_agents:
        reasons.append("node_at_capacity")
    if not _capabilities_fit(spec, _node_capabilities(node, {})):
        reasons.append("insufficient_capabilities")
    if task.run_now_at is not None:
        now = await db_now(session)
        if task.run_now_at > now:
            reasons.append("retry_delay")
    if _depends_on(task):
        ready = await _ready_dependencies(session, [(task, spec)])
        if not ready.get(task.id, False):
            reasons.append("dependencies_pending")
    return {"ready": not reasons, "reason": reasons[0] if reasons else "ready", "reasons": reasons}


async def list_jobs(
    session: AsyncSession,
    *,
    state: str | None = None,
    zone: str | None = None,
    node_id: uuid.UUID | None = None,
    limit: int = 100,
    explain_for: RoyNode | None = None,
) -> list[dict[str, Any]]:
    from swarmdeck.core.models.core import AgentName

    limit = max(1, min(int(limit), 500))
    stmt = (
        select(Task, RoyJobSpec, AgentName.name)
        .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
        .outerjoin(AgentName, AgentName.task_id == Task.id)
        .order_by(Task.created_at.desc())
        .limit(limit)
    )
    if state is not None:
        stmt = stmt.where(Task.state == state)
    if zone is not None:
        stmt = stmt.where(RoyJobSpec.zone == zone)
    if node_id is not None:
        stmt = stmt.where(
            or_(RoyJobSpec.claimed_by_node_id == node_id, RoyJobSpec.node_pin == node_id)
        )
    rows = (await session.execute(stmt)).all()
    items = []
    for task, spec, agent_name in rows:
        item = _job_view(task, spec, agent_name=agent_name)
        if explain_for is not None and task.state == "queued":
            item["explain"] = await explain(session, task, spec, explain_for)
        items.append(item)
    return items


async def get_job(session: AsyncSession, job_id: uuid.UUID) -> dict[str, Any]:
    from swarmdeck.core.models.core import AgentName

    row = (
        await session.execute(
            select(Task, RoyJobSpec, AgentName.name)
            .join(RoyJobSpec, RoyJobSpec.task_id == Task.id)
            .outerjoin(AgentName, AgentName.task_id == Task.id)
            .where(Task.id == job_id)
        )
    ).first()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    task, spec, agent_name = row
    return _job_view(task, spec, agent_name=agent_name)
