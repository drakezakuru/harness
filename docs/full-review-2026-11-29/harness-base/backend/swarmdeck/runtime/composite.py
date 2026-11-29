"""Один actuator для worker'а: роль `coder` — в песочнице (через службу хоста), остальные роли — в процессе.

F-06 (ревью 2026-10-17): право `sandbox.exec` есть у восьми ролей, а изолированный исполнитель умеет запускать
только coder (`sandbox.entry` принимает лишь эту роль). Раньше остальные роли с `sandbox.exec` молча уезжали
в процесс хоста — теперь это fail-closed: если роли нужна изоляция, а песочница её не исполняет (не умеет
или не подключена), запуск отклоняется (`not_started`), а не подменяется хостом. Роли без `sandbox.exec`
работают в процессе по-прежнему.
"""

from __future__ import annotations

import logging

from swarmdeck.runtime.actuator import InProcessActuator
from swarmdeck.runtime.harness import PREFIX as HARNESS_PREFIX
from swarmdeck.runtime.harness import HarnessActuator
from swarmdeck.runtime.sandbox import SandboxActuator
from swarmdeck.services.capabilities import ROLE_CAPABILITIES
from swarmdeck.services.orchestrator import Candidate, LaunchOutcome
from swarmdeck.services.recovery import ContainerInfo
from swarmdeck.wire.c01_lease import StartedTaskRun

log = logging.getLogger("swarmdeck.composite")

# Роли, которые песочница реально исполняет (sandbox entry принимает только coder).
SANDBOX_ROLES = frozenset({"coder"})
# F-06: роли, которым выдано `sandbox.exec`, — им запуск в процессе хоста запрещён.
SANDBOX_REQUIRED_ROLES = frozenset(
    role for role, caps in ROLE_CAPABILITIES.items() if "sandbox.exec" in caps
)


class CompositeActuator:
    def __init__(
        self, in_process: InProcessActuator, sandbox: SandboxActuator | None, harness: HarnessActuator | None = None
    ) -> None:
        self.in_process, self.sandbox, self.harness = in_process, sandbox, harness

    @property
    def supports_harness(self) -> bool:
        return self.harness is not None

    async def launch(self, started: StartedTaskRun, candidate: Candidate) -> LaunchOutcome:
        if getattr(candidate, "execution", "default") == "harness":
            # Выбор исполнителя — по сохранённому execution-контексту, а не по роли: harness никогда не уходит в loop/sandbox.
            if self.harness is None:
                return LaunchOutcome("not_started", "harness adapter unavailable")
            return await self.harness.launch(started, candidate)
        if candidate.role in SANDBOX_ROLES and self.sandbox is not None:
            return await self.sandbox.launch(started, candidate)
        if candidate.role in SANDBOX_REQUIRED_ROLES:
            # F-06 fail-closed: роли нужна изоляция, а исполнить её в песочнице нельзя — не запускаем на хосте.
            log.warning(
                "запуск %s отклонён: роль %s требует изоляции (sandbox.exec), песочница её не исполняет",
                started.run_id, candidate.role,
            )
            return LaunchOutcome(
                "not_started", f"роль {candidate.role} требует изоляции: песочница недоступна или роль не поддержана"
            )
        return await self.in_process.launch(started, candidate)

    async def reap(self) -> dict[str, list[str]]:
        merged: dict[str, list[str]] = {"stopped": [], "released": [], "finished": []}
        # harness — первым: его поток должен дойти до остановки ДО того, как in-process часть подтвердит `confirm_run_stopped`.
        parts = []
        blocked = False
        if self.harness is not None:
            parts.append(await self.harness.reap())
            blocked = bool(await self.harness.pending_stop())
        if blocked:
            log.warning("harness-поток ещё не остановлен: подтверждение остановки in-process отложено до следующего прохода")
        else:
            parts.append(await self.in_process.reap())
        if self.sandbox is not None:
            parts.append(await self.sandbox.reap())
        for part in parts:
            for key, values in part.items():
                merged.setdefault(key, []).extend(values)
        return merged

    async def renew(self) -> int:
        renewed = await self.in_process.renew() + (await self.harness.renew() if self.harness is not None else 0)
        return renewed + (await self.sandbox.renew() if self.sandbox is not None else 0)

    def live_run_ids(self) -> list[str]:
        """Циклы в процессе (участник `agent_runtime`); контейнеры подтверждает участник `sandbox_actuator`."""
        live = self.in_process.live_run_ids()
        return sorted({*live, *(self.harness.live_run_ids() if self.harness is not None else [])})

    async def shutdown(self) -> None:
        """При остановке процесса отменяются только его циклы: контейнеры переживают перезапуск и сверяются заново."""
        await self.in_process.shutdown()
        if self.harness is not None:
            await self.harness.shutdown()

    async def list_containers(self) -> list[ContainerInfo]:
        listed = [*await self.in_process.list_containers()]
        if self.harness is not None:
            listed.extend(await self.harness.list_containers())
        if self.sandbox is not None:
            listed.extend(await self.sandbox.list_containers())
        return listed

    async def kill(self, physical_ref: str) -> bool:
        if physical_ref.startswith(HARNESS_PREFIX):
            return self.harness is not None and await self.harness.kill(physical_ref)
        target = self.in_process if physical_ref.startswith("inproc:") else self.sandbox
        if target is None:
            return False  # F-06: без песочницы контейнеров быть не может — доказанный отказ
        return await target.kill(physical_ref)
