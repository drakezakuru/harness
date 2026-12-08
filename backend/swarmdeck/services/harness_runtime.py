"""Серверная часть harness-runtime (B1): проверка запуска до эффекта, binding/begin, бюджет владельца, сверка квитанций.

Весь SQL и все решения «можно ли входить в runtime» — здесь; процессы, потоки и файлы — в `runtime/harness.py`.
Токен run нигде не хранится. Ошибки — короткие коды без путей и значений.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqwidix.limits import Limits, parse_physical_limits
from sqwidix.workspace_manifest import ManifestEntry, ManifestError, parse_canonical_bytes
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import harness_workspace as guard
from swarmdeck.agents.contracts import (
    AgentBootstrap,
    HarnessBootstrapContext,
    parse_bootstrap,
    verify_bootstrap,
)
from swarmdeck.core.models.core import AgentRun, SystemControl, Task
from swarmdeck.core.models.harness_workspace import HarnessWorkspaceRevision
from swarmdeck.services import (
    budget,
    budget_guard,
    capabilities,
    harness_bindings,
    prompts,
    roy_economy,
)
from swarmdeck.services.common import db_now
from swarmdeck.wire.c06_budget import BudgetScope
from swarmdeck.wire.enums import RunStatus
from swarmdeck.wire.errors import SwarmError
from swarmdeck.wire.types import int_to_rev

ADAPTER_VERSION = "1"
ADAPTER_DIGEST = "sha256:" + hashlib.sha256(b"swarmdeck-harness-adapter-" + ADAPTER_VERSION.encode()).hexdigest()
# Роли, которые harness исполняет на сервере. Корневая задача получает `children.spawn` (дети — настоящие задачи C01 через
# `tasks.spawn_child`, см. `harness_children`); у ребёнка потолок прав spawn не содержит, так что порождать он не может.
SERVER_ROLES = frozenset({"coder", "researcher", "reviewer", "implementer", "qa-engineer", "security-auditor", "finder"})
# Не выдаются harness-запуску: shell/песочницы в LocalPort нет (T-32), патчи идут другим путём.
WITHHELD = frozenset({"sandbox.exec", "patch.propose"})
_ENDED = (RunStatus.finished.value, RunStatus.failed.value, RunStatus.cancelled.value, RunStatus.lost.value)


class NotStarted(Exception):
    """Эффекта не было и повтор возможен позже (узел/ревизия/пауза/отзыв)."""


class InvalidLaunch(Exception):
    """Данные запуска не пройдут проверку и при повторе: честный провал."""


@dataclass(frozen=True)
class Prepared:
    binding: harness_bindings.Binding
    bootstrap: AgentBootstrap
    role: str
    goal: str
    important: bool
    owner_id: uuid.UUID
    node_id: uuid.UUID
    task_id: uuid.UUID
    run_id: uuid.UUID
    revision_ref: str
    input_digest: str  # голый hex manifest_sha256 ревизии
    manifest: tuple[ManifestEntry, ...]
    model_override: str | None
    limits: Limits = Limits()


def physical_limits(context: dict[str, Any]) -> Limits:
    """Parse persisted harness_v1 limits before binding or any model call."""
    if "limits" not in context:
        return Limits()
    try:
        return parse_physical_limits(context["limits"])
    except ValueError as exc:
        raise InvalidLaunch(str(exc)) from None


def has_physical_budget(limits: Limits) -> bool:
    return any(value is not None for value in (limits.tokens, limits.seconds, limits.cycles))


def require_supported_tree_budget(*tasks: Task) -> None:
    # Separate server runs cannot share the in-process Budget object. Until
    # admission has a durable shared reservation, independent caps would lie.
    for task in tasks:
        context = (task.params or {}).get("harness_v1")
        if isinstance(context, dict) and has_physical_budget(physical_limits(context)):
            raise InvalidLaunch("physical_tree_budget_unavailable")


_CAPABILITY_BASE_ROLE = {
    "implementer": "coder",
    "qa-engineer": "researcher",
    "security-auditor": "researcher",
    "finder": "researcher",
}


def harness_capabilities(role: str, *, important: bool, ceiling: Any) -> tuple[str, ...] | None:
    """Права harness-запуска: матрица роли ∩ потолок минус то, что на сервере недоступно. None — исполнить нечем."""
    resolved = capabilities.resolve_role(role)
    if resolved not in SERVER_ROLES:
        return None
    cap_role = _CAPABILITY_BASE_ROLE.get(resolved, resolved)
    try:
        caps = capabilities.grant_for(cap_role, important=important,
                                      parent_capabilities=ceiling if isinstance(ceiling, list) else None)
    except SwarmError:
        return None
    granted = tuple(sorted(set(caps) - WITHHELD))
    return granted if "task.control" in granted else None


def _context(task: Task) -> dict[str, Any]:
    params = task.params
    context = params.get("harness_v1") if isinstance(params, dict) else None
    if (not isinstance(context, dict) or context.get("execution") != "harness"
            or not all(isinstance(context.get(k), str) for k in ("server_id", "chat_session_id", "workspace_revision"))):
        raise InvalidLaunch("harness context missing")
    return context


async def prepare(session: AsyncSession, run_id: uuid.UUID, *, adapter_digest: str = ADAPTER_DIGEST,
                  adapter_version: str = ADAPTER_VERSION) -> Prepared:
    """Всё, что должно быть верно ДО binding и входа в runtime: владелец/узел/ревизия, адаптер, права, эпохи, роль."""
    run = await session.get(AgentRun, run_id, populate_existing=True)
    task = None if run is None else await session.get(Task, run.task_id, populate_existing=True)
    control = await session.get(SystemControl, 1, populate_existing=True)
    if run is None or task is None or control is None:
        raise NotStarted("run unavailable")
    if run.status not in (RunStatus.starting.value, RunStatus.running.value) or control.paused:
        raise NotStarted("run revoked or system paused")
    if (run.stop_epoch, run.restore_epoch) != (control.stop_epoch, control.restore_epoch):
        raise NotStarted("stale epochs")
    context = _context(task)
    limits = physical_limits(context)
    if task.parent_id is not None:
        root = await session.get(Task, task.root_id, populate_existing=True)
        parent = root if task.parent_id == task.root_id else await session.get(Task, task.parent_id, populate_existing=True)
        if root is None or parent is None:
            raise InvalidLaunch("physical_tree_parent_unavailable")
        require_supported_tree_budget(root, parent, task)
    if (run.adapter or {}).get("digest") != adapter_digest:
        raise NotStarted("adapter mismatch")
    role = capabilities.resolve_role(task.role)
    caps = set(run.capabilities or ())
    if role not in SERVER_ROLES or "task.control" not in caps or caps & WITHHELD or caps - capabilities.KNOWN_CAPABILITIES - {"task.control"}:
        raise InvalidLaunch("role or capabilities not executable")
    try:
        node_id, parsed = uuid.UUID(context["server_id"]), guard.parse_registry_ref(context["workspace_revision"])
    except ValueError:
        raise InvalidLaunch("bad server id") from None
    if parsed is None:
        raise InvalidLaunch("workspace revision is not a registry reference")
    revision = await session.scalar(select(HarnessWorkspaceRevision).where(
        HarnessWorkspaceRevision.revision_ref == context["workspace_revision"],
        HarnessWorkspaceRevision.owner_id == task.created_by, HarnessWorkspaceRevision.node_id == node_id))
    if revision is None:
        raise NotStarted("workspace revision unavailable")
    try:
        manifest = parse_canonical_bytes(bytes(revision.manifest))
    except ManifestError:
        raise InvalidLaunch("stored manifest invalid") from None
    input_digest = revision.manifest_sha256
    try:
        bundle_id = uuid.UUID(str((run.prompt_bundle or {})["prompt_bundle_id"]))
    except (KeyError, TypeError, ValueError):
        raise InvalidLaunch("invalid prompt bundle id") from None
    bundle = await prompts.get_bundle(session, bundle_id)
    expected = HarnessBootstrapContext(
        owner_id=str(task.created_by), server_id=str(node_id), chat_session_id=context["chat_session_id"],
        workspace_revision=context["workspace_revision"], input_digest="sha256:" + input_digest, run_id=str(run.run_id),
        run_epoch=int_to_rev(run.run_epoch), lease_epoch=int_to_rev(run.leader_epoch),
        stop_epoch=int_to_rev(run.stop_epoch), restore_epoch=int_to_rev(run.restore_epoch))
    try:
        bootstrap = parse_bootstrap({
            "schema_version": "0.2", "task_id": str(task.id), "run_id": str(run.run_id), "run_epoch": int_to_rev(run.run_epoch),
            "task_revision": int_to_rev(task.revision), "role": role, "subrole": None, "goal": task.goal,
            "workspace_ref": str(task.id), "prompt_bundle": bundle.model_dump(mode="json"),
            "adapter_ref": {"name": "harness", "version": adapter_version, "image_digest": adapter_digest},
            "capabilities": sorted(caps), "checkpoint_artifact_id": None, "execution": "harness",
            "harness_v1": expected.model_dump(mode="json")})
        verify_bootstrap(bootstrap, run_id=str(run.run_id), task_id=str(task.id), execution="harness", harness_context=expected)
    except SwarmError:
        raise InvalidLaunch("bootstrap rejected") from None
    binding = harness_bindings.Binding(
        owner_id=str(task.created_by), server_id=str(node_id), task_id=str(task.id), run_id=str(run.run_id),
        chat_session_id=context["chat_session_id"],
        runtime_session_id=str(uuid.uuid5(run.run_id, "harness-runtime-session")),
        workspace_ref=str(task.id), workspace_revision=context["workspace_revision"], attempt_no=run.attempt_no,
        run_epoch=run.run_epoch, lease_id=str(run.lease_id), stop_epoch=run.stop_epoch, restore_epoch=run.restore_epoch)
    override = (task.params or {}).get("model_override")
    return Prepared(binding, bootstrap, role, task.goal, bool(task.important), task.created_by, node_id, task.id, run.run_id,
                    context["workspace_revision"], input_digest, manifest, override if isinstance(override, str) else None,
                    limits)


async def begin(session: AsyncSession, prepared: Prepared, run_token: str) -> tuple[harness_bindings.Receipt, bool]:
    """bind + begin_execution одной транзакцией. Вызывающий ОБЯЗАН закоммитить до любого входа в runtime."""
    owner, server = str(prepared.owner_id), str(prepared.node_id)
    try:
        await harness_bindings.bind(session, prepared.binding, owner_id=owner, server_id=server, run_token=run_token,
                                    never_entered_ok=True)
        return await harness_bindings.begin_execution(
            session, prepared.binding, owner_id=owner, server_id=server, run_token=run_token)
    except harness_bindings.InvalidContextBinding as exc:
        raise InvalidLaunch(str(exc)) from None
    except harness_bindings.BindingError as exc:
        raise NotStarted(str(exc)) from None
    except SwarmError as exc:  # устаревший токен/эпохи/пауза: эффекта не было
        raise NotStarted(exc.code.value) from None


async def acknowledge_absent(session: AsyncSession, run_id: uuid.UUID) -> bool:
    """Доверенное наблюдение actuator: runtime этого запуска не исполняется (процесс его не держит). True — квитанция закрыта."""
    run = await session.get(AgentRun, run_id, populate_existing=True)
    data = None if run is None else (run.adapter or {}).get(harness_bindings.NAMESPACE)
    if data is None:
        return False
    receipt = harness_bindings.Receipt.model_validate(data)
    if receipt.receipt_id is None or receipt.state == "quiescent":
        return False
    b = receipt.binding
    await harness_bindings.acknowledge_quiescence(
        session, b, owner_id=b.owner_id, server_id=b.server_id, receipt_id=receipt.receipt_id,
        observation_id=str(uuid.uuid4()), exited=True, inventory=set())
    return True


async def unreconciled_ended_runs(session: AsyncSession, *, limit: int = 50) -> list[uuid.UUID]:
    """Завершённые запуски, чья квитанция ещё `execution_unknown`: без закрытия они блокируют новый bind задачи."""
    rows = (await session.scalars(
        select(AgentRun).where(AgentRun.adapter.has_key(harness_bindings.NAMESPACE), AgentRun.status.in_(_ENDED),
                               AgentRun.finished_at.is_not(None)).order_by(AgentRun.issued_at).limit(limit))).all()
    found = []
    for run in rows:
        data = (run.adapter or {}).get(harness_bindings.NAMESPACE) or {}
        if data.get("state") == "execution_unknown":
            found.append(run.run_id)
    return found


async def has_unreconciled_run(session: AsyncSession, task_id: uuid.UUID) -> bool:
    """Есть прежний запуск задачи с записанной квитанцией, чьё физическое отсутствие не подтверждено (bind блокируется до сверки)."""
    for run in (await session.scalars(select(AgentRun).where(AgentRun.task_id == task_id))).all():
        data = (run.adapter or {}).get(harness_bindings.NAMESPACE)
        if isinstance(data, dict) and data.get("state") != "quiescent":
            return True
    return False


async def owner_budget_gate(session: AsyncSession, owner_id: uuid.UUID) -> None:
    """Общий источник лимита владельца: `roy_settings.budget_limit_usd` (окно — оттуда же), расход — журнал шлюза (paid_global).

    Неизвестная стоимость части вызовов или неурегулированная граница — `budget_unknown`; превышение — `budget_exceeded`.
    Это предварительная проверка: атомарный резерв всё равно делает шлюз перед отправкой.
    """
    settings = await roy_economy.get_settings(session, owner_id)
    if not settings.cost_limits_enabled:
        return  # числовые лимиты отключены владельцем; учёт/резерв идут отдельно
    now = await db_now(session)
    since = now - timedelta(hours=settings.window_hours)
    known = await budget_guard.known_cost_in_scope(session, BudgetScope.paid_global, since=since, until=now)
    exposure = await budget.get_budget_exposure(session, BudgetScope.paid_global, at=now)
    pending: Decimal = exposure.unsettled_bounds_usd + exposure.held_bounds_usd
    roy_economy.assert_within_budget(known + pending, settings.daily_limit_usd, scope="владельца")
