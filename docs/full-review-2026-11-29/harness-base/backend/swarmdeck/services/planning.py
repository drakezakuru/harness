"""Планировщик запуска (`LaunchPlanner`): роль задачи → pinned bundle промптов и capabilities (AGENT-02/03).

* Задача, которую уже запускали и у которой есть чекпоинт, продолжается с тем же bundle и адаптером (pin; resume не читает
  «самую новую» версию). Новая задача берёт текущие версии.
* Права — матрица роли ∩ потолок родителя (`params.capability_ceiling`); `llm.paid` только «важной» задаче.
* Промпт роли не опубликован, роль `claim`/`verify` или неизвестная подроль — `None`: задача остаётся в очереди, а не
  запускается с догадкой.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentCheckpoint, AgentRun, Task
from swarmdeck.services import capabilities, prompts
from swarmdeck.services.orchestrator import Candidate, LaunchSpec
from swarmdeck.services.runtime_roles import role_supported
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.planning")


class RolePlanner:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        adapter_digest: str,
        policy_revision: int = 1,
        supported_roles: frozenset[str] | None = None,
        harness_adapter_digest: str | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._adapter_digest = adapter_digest
        self._policy_revision = policy_revision
        self._supported = supported_roles  # роли, которые умеет исполнить подключённый actuator (None — все)
        self._harness_digest = harness_adapter_digest  # None — production harness adapter не подключён (задачи остаются в очереди)

    async def plan(self, candidate: Candidate) -> LaunchSpec | None:
        async with transaction(self._sessionmaker) as session:
            task = await session.get(Task, _uuid(candidate.task_id))
            if task is None:
                return None
            from swarmdeck.services.harness_context import is_harness
            if is_harness(task.params):
                return await self._plan_harness(session, task)
            if not role_supported(task.role, self._supported):
                return None  # исполнить нечем (нет песочницы/браузера): задача ждёт в очереди
            params = task.params or {}
            subrole = params.get("subrole")
            try:
                caps = capabilities.grant_for(
                    task.role, subrole=subrole, important=task.important, parent_capabilities=params.get("capability_ceiling"),
                    # F-07: browser.act — по доверенному источнику задачи (claim-конвейер / явный флаг), не по роли
                    allow_browser_act=capabilities.browser_act_trusted(params),
                )
            except SwarmError as exc:
                log.warning("задача %s: права не выданы (%s)", candidate.task_id, exc.code.value)
                return None
            pinned = await self._pinned(session, task)
            if pinned is not None:
                return LaunchSpec(pinned[0], pinned[1], caps, self._policy_revision)
            role = capabilities.resolve_role(task.role)
            try:
                bundle = await prompts.resolve_bundle(session, role=role, subrole=subrole, policy_revision=self._policy_revision)
            except SwarmError as exc:
                if exc.code is ErrorCode.not_found:
                    log.warning("задача %s: промпты роли %s не опубликованы", candidate.task_id, role)
                    return None
                raise
            return LaunchSpec(_uuid(bundle.bundle_id), self._adapter_digest, caps, self._policy_revision)

    async def _plan_harness(self, session: AsyncSession, task: Task) -> LaunchSpec | None:
        """Harness-задача: только подключённый адаптер, только исполнимая роль, права без spawn/sandbox; иначе остаётся в очереди."""
        if self._harness_digest is None:
            return None
        from swarmdeck.services import harness_runtime

        params = task.params if isinstance(task.params, dict) else {}
        caps = harness_runtime.harness_capabilities(task.role, important=task.important, ceiling=params.get("capability_ceiling"))
        if caps is None:
            log.warning("задача %s: harness-роль или права не исполнимы", task.id)
            return None
        if await harness_runtime.has_unreconciled_run(session, task.id):
            return None  # прежний запуск мог войти в runtime и ещё не подтверждён как остановленный: ждём сверки, новых run не создаём
        role = capabilities.resolve_role(task.role)
        pinned = await self._pinned(session, task)
        if pinned is not None and pinned[1] == self._harness_digest:
            return LaunchSpec(pinned[0], pinned[1], caps, self._policy_revision, execution="harness")
        try:
            bundle = await prompts.resolve_bundle(session, role=role, policy_revision=self._policy_revision)
        except SwarmError as exc:
            if exc.code is ErrorCode.not_found:
                return None
            raise
        return LaunchSpec(_uuid(bundle.bundle_id), self._harness_digest, caps, self._policy_revision, execution="harness")

    @staticmethod
    async def _pinned(session: AsyncSession, task: Task):
        row = (
            await session.execute(
                select(AgentCheckpoint.prompt_bundle_id, AgentCheckpoint.adapter_digest)
                .join(AgentRun, AgentRun.run_id == AgentCheckpoint.run_id)
                .where(AgentCheckpoint.task_id == task.id)
                .order_by(AgentRun.attempt_no.desc(), AgentCheckpoint.step_seq.desc())
                .limit(1)
            )
        ).first()
        return None if row is None else (row.prompt_bundle_id, row.adapter_digest)


def _uuid(value):
    import uuid

    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


__all__ = ["RolePlanner"]
