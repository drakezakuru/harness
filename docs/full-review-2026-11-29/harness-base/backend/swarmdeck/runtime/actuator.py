"""Actuator «в процессе» (adapter `loop`): запускает цикл агента задачей asyncio, подтверждает остановку и освобождение ресурса.

Подходит только ролям без песочницы и браузера (исследователь, искатель): изоляции у процесса нет, поэтому `coder`/`browser`
сюда не попадают (планировщик получает `supported_roles`). Процесс перезапущен — все задачи пропали: сверка после запуска
(`services/recovery.py`) закроет такие запуски как `lost` и вернёт задачи в очередь.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.agents.contracts import AgentBootstrap, parse_bootstrap, verify_bootstrap
from swarmdeck.agents.loop import (
    DEFAULT_MAX_STEPS,
    Advisor,
    AgentPort,
    JevAsker,
    PermissionAsker,
    RunStopped,
    Screener,
    run_agent,
)
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, SystemControl, Task
from swarmdeck.services import leases, prompts, resources, session_guard
from swarmdeck.services import projects as projects_service
from swarmdeck.services.action_judge import JudgeAsker
from swarmdeck.services.capabilities import resolve_role
from swarmdeck.services.orchestrator import Candidate, LaunchOutcome
from swarmdeck.services.recovery import ContainerInfo
from swarmdeck.wire.c01_lease import StartedTaskRun
from swarmdeck.wire.enums import RunStatus
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

ROLE_MAX_SECONDS: dict[str, int] = {"browser": 900}  # страница или действие в браузере не должны занимать больше 15 минут
PERMISSION_WAIT_SEC = 180.0  # сколько цикл ждёт решения владельца по разрешению сессии


def chat_session_of(task: Task) -> uuid.UUID | None:
    """Сессия чата задачи: лежит в params.harness_v1 (у обычных задач связи с чатом нет)."""
    params = task.params if isinstance(task.params, dict) else {}
    context = params.get("harness_v1")
    raw = context.get("chat_session_id") if isinstance(context, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None

log = logging.getLogger("swarmdeck.actuator")
PortFactory = Callable[[StartedTaskRun, Task, AgentBootstrap], AgentPort]  # токен run — только у actuator'а, в памяти
_ENDED = (RunStatus.finished.value, RunStatus.failed.value, RunStatus.cancelled.value, RunStatus.lost.value)


class InProcessActuator:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        port_factory: PortFactory,
        *,
        adapter_version: str = "1",
        max_steps: int = DEFAULT_MAX_STEPS,
        closing: Callable[[], bool] = lambda: False,
        advisor: Advisor | None = None,
        screener: Screener | None = None,
        steps_provider: Callable[[], Awaitable[int]] | None = None,
        jev_ask: JevAsker | None = None,
        judge: JudgeAsker | None = None,
        workspace: str | None = None,
    ) -> None:
        self._steps_provider = steps_provider
        self._sm, self._port_factory = sessionmaker, port_factory
        self._closing = closing
        self._advisor = advisor
        self._screener = screener
        self._jev_ask = jev_ask
        self._judge = judge
        # Рабочая папка запуска для гейта «запись вне рабочей папки»: у in-process ролей её нет
        # (они не пишут файлов напрямую), поэтому по умолчанию граница — любая абсолютная вне известных корней.
        self._workspace = workspace
        self._adapter_version, self._max_steps = adapter_version, max_steps
        self._live: dict[str, asyncio.Task[None]] = {}
        self._launching: set[str] = set()  # запуск готовится, цикла ещё нет: СТОП не должен принять его за «живых нет»
        # Только запуски, физически начатые этим actuator'ом: reaper не вправе
        # подтверждать остановку/освобождение работы другого процесса.
        self._owned: set[str] = set()

    # ---- Launcher ---------------------------------------------------------------------------------------------------

    async def launch(self, started: StartedTaskRun, candidate: Candidate) -> LaunchOutcome:
        self._launching.add(started.run_id)
        try:
            return await self._launch(started, candidate)
        finally:
            self._launching.discard(started.run_id)

    async def _launch(self, started: StartedTaskRun, candidate: Candidate) -> LaunchOutcome:
        try:
            async with transaction(self._sm) as session:
                run = await session.get(AgentRun, uuid.UUID(started.run_id), populate_existing=True)
                task = await session.get(Task, uuid.UUID(started.task_id), populate_existing=True)
                assert run is not None and task is not None
                control = await session.get(SystemControl, 1, populate_existing=True)
                if run.status not in (RunStatus.starting.value, RunStatus.running.value) or (control is not None and control.paused):
                    return LaunchOutcome("not_started", "запуск отозван или система на паузе")  # СТОП успел раньше нас
                bundle_id = uuid.UUID(str(run.prompt_bundle["prompt_bundle_id"]))
                bundle = await prompts.get_bundle(session, bundle_id)
                system_prompt = await prompts.render_bundle(session, bundle_id)
                for lease in await resources.list_leases(session, run_id=started.run_id):
                    if lease.state.value == "reserved":
                        await resources.activate(
                            session, lease.resource_lease_id, expected_revision=lease.revision, physical_ref=f"inproc:{started.run_id}"
                        )
                raw_bootstrap = {
                    "schema_version": "0.2", "task_id": started.task_id, "run_id": started.run_id, "run_epoch": started.run_epoch,
                    "task_revision": int_to_rev(task.revision), "role": resolve_role(task.role),
                    "subrole": (task.params or {}).get("subrole"), "goal": task.goal, "workspace_ref": started.task_id,
                    "prompt_bundle": bundle.model_dump(mode="json"),
                    "adapter_ref": {"name": "loop", "version": self._adapter_version, "image_digest": run.adapter["digest"]},
                    "capabilities": list(run.capabilities), "checkpoint_artifact_id": await self._latest_checkpoint(session, task),
                }
                try:
                    bootstrap = parse_bootstrap(raw_bootstrap)
                except SwarmError as exc:
                    if exc.code is not ErrorCode.validation_error:
                        raise
                    # данные задачи не проходят проверку и не пройдут при повторе: честный провал, а не вечный возврат в очередь
                    log.error("запуск %s: данные задачи не проходят проверку запуска", started.run_id)
                    return LaunchOutcome("failed", "данные задачи не проходят проверку запуска (например, цель слишком длинная)")
                try:
                    # T-17: сверка тела с аутентифицированным запуском — до создания порта и до первого шага цикла
                    verify_bootstrap(bootstrap, run_id=started.run_id, task_id=started.task_id)
                except SwarmError as exc:
                    log.error("запуск %s: bootstrap не прошёл сверку (%s)", started.run_id, exc.code.value)
                    return LaunchOutcome("failed", "bootstrap не прошёл сверку с запуском: роль, подроль или права не допускаются")
                port = self._port_factory(started, task, bootstrap)
                workspace, permission = self._workspace, None
                session_id = chat_session_of(task)
                if session_id is not None:
                    # Шаг 3b/3c: рабочая папка проекта — граница; режим сессии — гейт разрешений.
                    try:
                        ctx = await projects_service.session_context(session, session_id)
                    except SwarmError:
                        # Сессию удалили между постановкой и запуском: задача исполняется как обычно.
                        log.warning("запуск %s: сессия чата недоступна, режим не применяется", started.run_id)
                    else:
                        workspace = ctx["workdir"] or workspace
                        permission = self._permission_asker(session_id)
        except (SwarmError, KeyError, ValueError) as exc:
            log.warning("запуск %s не подготовлен: %s", started.run_id, type(exc).__name__)
            return LaunchOutcome("not_started", "не удалось подготовить запуск")
        self._live[started.run_id] = asyncio.create_task(
            self._run(started.run_id, bootstrap, system_prompt, port, workspace=workspace, permission=permission)
        )
        self._owned.add(started.run_id)
        return LaunchOutcome("started")

    @staticmethod
    async def _latest_checkpoint(session: AsyncSession, task: Task) -> str | None:
        """Ожидание, из которого задача вернулась, хранит артефакт чекпоинта: он и есть точка продолжения."""
        from swarmdeck.core.models.core import TaskWait

        wait = await session.scalar(
            select(TaskWait).where(TaskWait.task_id == task.id, TaskWait.satisfied.is_(True), TaskWait.checkpoint_artifact_id.is_not(None))
            .order_by(TaskWait.generation.desc()).limit(1)
        )
        return None if wait is None else str(wait.checkpoint_artifact_id)

    def _permission_asker(self, session_id: uuid.UUID) -> PermissionAsker:
        """Гейт режима сессии: read_only/plan_only решают сами, full_access спрашивает владельца."""

        async def ask(action_name: str, summary: str, danger: tuple[str, ...]) -> tuple[bool, str]:
            kind = session_guard.kind_for(action_name)
            async with transaction(self._sm) as session:
                mode = await session_guard.get_mode(session, session_id)
                verdict = session_guard.mode_verdict(mode, kind, dangerous=bool(danger))
                if not verdict.ask:
                    return verdict.allowed, verdict.reason
                grant = await session_guard.check(session, session_id, kind)
                if not grant.ask:
                    return grant.allowed, grant.reason
                request_id = await session_guard.request_permission(
                    session, session_id, kind, reason=", ".join(danger), summary=summary,
                )
            log.warning("разрешение сессии %s: ждёт владельца (%s, %s)", session_id, kind, request_id)
            deadline = time.monotonic() + PERMISSION_WAIT_SEC
            while time.monotonic() < deadline:
                await asyncio.sleep(2.0)
                async with transaction(self._sm) as session:
                    grant = await session_guard.check(session, session_id, kind)
                    if not grant.ask:
                        return grant.allowed, grant.reason
            async with transaction(self._sm) as session:
                await session_guard.expire_request(session, request_id)
            return False, "владелец не ответил за отведённое время — действие отклонено"

        return ask

    async def _run(
        self, run_id: str, bootstrap: AgentBootstrap, system_prompt: str, port: AgentPort, *,
        workspace: str | None = None, permission: PermissionAsker | None = None,
    ) -> None:
        try:
            max_steps = await self._steps_provider() if self._steps_provider is not None else self._max_steps
            limit = ROLE_MAX_SECONDS.get(bootstrap.role)
            try:
                async with asyncio.timeout(limit):
                    result = await run_agent(
                        bootstrap, system_prompt, port, max_steps=max_steps, advisor=self._advisor, screener=self._screener, jev_ask=self._jev_ask,
                        judge=self._judge, workspace=workspace if workspace is not None else self._workspace, permission=permission,
                    )
            except TimeoutError:  # зависший исполнитель не держит ветку рекрутера: честный провал, родитель продолжит с остальными
                log.warning("запуск %s: роль %s превысила %s с", run_id, bootstrap.role, limit)
                await port.finish("failed", f"Превышено время работы ({limit // 60} мин): задача остановлена.", ["timeout"], [])
                return
            log.info("запуск %s завершён: %s (%d шагов)", run_id, result.status, result.steps)
        except asyncio.CancelledError:
            raise
        except SwarmError as exc:
            if self._closing():
                log.warning("запуск %s: вызов прерван остановкой службы (%s); задача вернётся после рестарта", run_id, exc.code.value)
                return
            # Gateway/policy refusal is a typed unavailable result, not an executor crash.
            # No retry or capability change can turn a denied model call into an allowed one.
            try:
                await port.finish("partial", f"Вызов модели недоступен ({exc.code.value}).", [exc.code.value], [])
            except (RunStopped, SwarmError):
                pass
        except Exception as exc:  # noqa: BLE001 — сбой цикла: честный провал задачи, а не молчаливая потеря
            if self._closing():
                # процесс выходит и сам оборвал вызов: запуск остаётся в БД, после рестарта его вернёт восстановление (К13)
                log.warning("запуск %s: цикл прерван остановкой службы (%s); задача вернётся после рестарта", run_id, type(exc).__name__)
                return
            log.error("запуск %s: сбой цикла: %s", run_id, type(exc).__name__)
            try:
                await port.finish("failed", "Внутренняя ошибка исполнителя.", ["executor_error"], [])
            except (RunStopped, SwarmError, Exception):  # noqa: BLE001
                pass

    # ---- остановка и освобождение (то, что делал бы actuator контейнеров) --------------------------------------------

    async def reap(self) -> dict[str, list[str]]:
        """Отозванные запуски — отменить цикл и подтвердить остановку; завершённые — подтвердить освобождение ресурса."""
        report: dict[str, list[str]] = {"stopped": [], "released": []}
        async with transaction(self._sm) as session:
            stopping = [
                str(r) for r in await session.scalars(
                    select(AgentRun.run_id).where(AgentRun.status == RunStatus.stopping.value, AgentRun.finished_at.is_(None))
                )
                if str(r) in self._owned
            ]
        for run_id in stopping:
            await self._cancel(run_id)
            try:
                async with transaction(self._sm) as session:
                    await leases.confirm_run_stopped(session, run_id)
                report["stopped"].append(run_id)
            except SwarmError:
                continue  # задача ещё держит активный запуск: подтверждение придёт штатным путём
        async with transaction(self._sm) as session:
            all_leases = await resources.list_leases(session)
            releasing = [
                (lease.resource_lease_id, lease.run_id)
                for lease in all_leases
                if lease.state.value == "releasing" and lease.run_id is not None
                and str(lease.run_id) in self._owned
            ]
        for lease_id, run_id in releasing:
            if run_id is not None and run_id in self._live and not self._live[run_id].done():
                continue  # процесс ещё работает: отсутствие не доказано
            try:
                async with transaction(self._sm) as session:
                    await resources.confirm_released(session, lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)
                report["released"].append(str(lease_id))
            except SwarmError:
                continue
        for run_id in [r for r, t in self._live.items() if t.done()]:
            self._live.pop(run_id, None)
        occupied = {str(lease.run_id) for lease in all_leases if lease.run_id is not None}
        for run_id in [r for r in self._owned if r not in self._live and r not in occupied]:
            self._owned.discard(run_id)
        return report

    async def _cancel(self, run_id: str) -> bool:
        task = self._live.get(run_id)
        if task is None or task.done():
            return True
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True

    async def renew(self) -> int:
        """Живые запуски продлевают свои lease'ы ресурса (иначе срок истечёт и lease станет `orphaned`)."""
        renewed = 0
        for run_id, task in list(self._live.items()):
            if task.done():
                continue
            try:
                async with transaction(self._sm) as session:
                    for lease in await resources.list_leases(session, run_id=run_id):
                        if lease.state.value == "active":
                            await resources.renew(session, lease.resource_lease_id)
                            renewed += 1
            except SwarmError:
                continue
        return renewed

    def live_run_ids(self) -> list[str]:
        """Запуски, чей цикл в процессе ещё выполняется (для подтверждения СТОП)."""
        return sorted({*(run_id for run_id, task in self._live.items() if not task.done()), *self._launching})

    async def shutdown(self) -> None:
        for run_id in list(self._live):
            await self._cancel(run_id)

    # ---- ContainerInventory для сверки после перезапуска -------------------------------------------------------------

    async def list_containers(self) -> list[ContainerInfo]:
        return [ContainerInfo(f"inproc:{run_id}", run_id) for run_id, task in self._live.items() if not task.done()]

    async def kill(self, physical_ref: str) -> bool:
        run_id = physical_ref.removeprefix("inproc:")
        return await self._cancel(run_id)


__all__ = ["InProcessActuator", "PortFactory"]
