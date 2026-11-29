"""Рабочий цикл оркестратора: лидерство, сверка после запуска, диспетчер, watchdog, алерты, остановка и освобождение.

Один проход (`tick`) безопасен к повторам и конкурентным процессам: действует только текущий лидер (эпоха проверяется в
транзакциях). Нет готовности сети/пауза/нет метрик — ничего не запускается (сам диспетчер проверяет гейты)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.runtime.actuator import InProcessActuator
from swarmdeck.runtime.composite import CompositeActuator
from swarmdeck.runtime.local_host import LocalHost
from swarmdeck.runtime.stop_participant import RuntimeStopParticipant
from swarmdeck.services import (
    orchestrator,
    paid_calls,
    preemption,
    recovery,
    resources,
    scheduler,
    watchdog,
)
from swarmdeck.services.browser import BrowserService
from swarmdeck.services.orchestrator import LaunchPlanner, Leadership
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.worker")
EXPIRED_CHECK_EVERY = 20.0  # как часто искать запуски с истёкшим lease и без исполнителя
BROWSER_SWEEP_EVERY = 30.0  # как часто закрывать браузерные сессии с истёкшим сроком
ORPHAN_CHECK_EVERY = 60.0  # секунд между разборами осиротевших платных вызовов
RELEASING_CHECK_EVERY = 60.0  # секунд между подтверждением releasing-lease'ов завершённых run'ов


@dataclass
class TickReport:
    leader: bool = False
    started: int = 0
    stopped: int = 0
    released: int = 0
    hung: int = 0
    timed_out: int = 0
    alerts: int = 0
    jobs: int = 0
    notes: list[str] = field(default_factory=list)


class Worker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        planner: LaunchPlanner,
        actuator: InProcessActuator | CompositeActuator,
        *,
        holder_id: uuid.UUID | None = None,
        interval_seconds: float = 2.0,
        jobs: Mapping[str, scheduler.JobSpec] | None = None,
        local_host: LocalHost | None = None,
        browser: BrowserService | None = None,
    ) -> None:
        self._sm, self._planner, self._actuator = sessionmaker, planner, actuator
        self.holder_id = holder_id or uuid.uuid4()
        self._interval = interval_seconds
        self._jobs = dict(jobs or {})
        self._local_host = local_host
        self._browser = browser
        self._browser_swept = float("-inf")
        self._leadership: Leadership | None = None
        self._lead_lock = asyncio.Lock()
        self._renew_lock = asyncio.Lock()
        self._recovered = False
        self._expired_checked = 0.0
        self._orphans_checked = float("-inf")
        self._releasing_checked = float("-inf")
        self._stop = asyncio.Event()
        self.stop_participant = RuntimeStopParticipant(
            sessionmaker, actuator, leadership=lambda: self._leadership, local_sandbox_actuator=local_host is not None,
            sandbox=actuator.sandbox if isinstance(actuator, CompositeActuator) else None,
        )

    async def _lead(self) -> Leadership | None:
        async with self._lead_lock:
            try:
                async with transaction(self._sm) as session:
                    if self._leadership is None:
                        self._leadership = await orchestrator.acquire_leadership(session, self.holder_id)
                    else:
                        self._leadership = await orchestrator.renew_leadership(session, self.holder_id, self._leadership.leader_epoch)
            except SwarmError as exc:
                if exc.code is not ErrorCode.authority_unavailable:
                    raise
                self._leadership = None  # лидер — другой процесс (или мы потеряли lease): ждём
            return self._leadership

    async def _keep_leadership(self) -> None:
        """Продлевать лидерский lease независимо от длинного tick/dispatch.

        Раньше продление жило только внутри `tick`: если проход надолго задерживался на
        планировщике, lease истекал и heartbeat каждого уже запущенного run получал
        `stale_run`; run'ы закрывались как lost, хотя процесс был жив. Отдельная задача
        держит lease живым и не даёт длинному dispatch убить уже начатую работу.
        """
        interval = max(0.5, min(float(self._interval), 5.0))
        while not self._stop.is_set():
            try:
                await self._lead()
            except asyncio.CancelledError:
                raise
            except SwarmError as exc:
                log.warning("лидерский lease не продлён: %s", exc.code.value)
            except Exception as exc:  # noqa: BLE001 — keeper не должен умирать молча
                log.warning("лидерский lease: сбой %s", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), interval)

    async def _renew_resources(self) -> int:
        """Один сериализованный проход продления resource lease.

        `tick` может надолго застрять в dispatch; без отдельного keeper'а срок
        lease'ов ресурсов истекает, они становятся `orphaned`, и живой процесс
        выглядит как потерянный. Блокировка не даёт тику и keeper'у продлевать
        одни и те же строки одновременно.
        """
        async with self._renew_lock:
            return await self._actuator.renew()

    async def _keep_resources(self) -> None:
        interval = max(0.5, min(float(self._interval), 5.0))
        while not self._stop.is_set():
            try:
                await self._renew_resources()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — keeper не должен умирать молча
                log.warning("resource lease keeper: сбой %s", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), interval)

    async def tick(self) -> TickReport:
        report = TickReport()
        lead = await self._lead()
        if lead is None:
            return report
        report.leader = True
        if not self._recovered:
            rec = await recovery.recover_after_boot(self._sm, lead, self._actuator)
            self._recovered = rec.skipped_reason is None
            report.notes.append(f"recovery: requeued={len(rec.requeued)} waiting={len(rec.waiting_reconcile)}")
        if self._recovered and time.monotonic() - self._expired_checked >= EXPIRED_CHECK_EVERY:
            self._expired_checked = time.monotonic()
            rec = await recovery.recover_expired(self._sm, lead, self._actuator)
            if rec.requeued or rec.waiting_reconcile:
                report.notes.append(f"recovery(expired): requeued={len(rec.requeued)} waiting={len(rec.waiting_reconcile)}")
        if self._local_host is not None:
            await self._local_host.tick()
        released = await recovery.release_reconciled(self._sm, lead)
        if released:
            report.notes.append(f"reconciled: released={len(released)}")
        if self._recovered and time.monotonic() - self._releasing_checked >= RELEASING_CHECK_EVERY:
            self._releasing_checked = time.monotonic()
            finished_leases = await recovery.release_finished_leases(self._sm, lead, self._actuator)
            if finished_leases:
                report.notes.append(f"releasing: confirmed={len(finished_leases)}")
        reaped = await self._actuator.reap()
        report.stopped, report.released = len(reaped["stopped"]), len(reaped["released"])
        await self._renew_resources()
        async with transaction(self._sm) as session:
            await resources.sweep_expired(session)
        await self._sweep_browser(report)
        dispatched = await orchestrator.dispatch_cycle(self._sm, lead, self._planner, self._actuator)
        report.started = len(dispatched.started)
        if dispatched.stopped is not None:
            report.notes.append(f"dispatch: {dispatched.stopped}")
        dog = await watchdog.scan(self._sm)
        report.hung, report.timed_out = len(dog.hung), len(dog.timed_out)
        report.alerts = len(await preemption.alert_starving(self._sm))
        await self._recover_orphaned_calls(report)
        if self._jobs:
            ran = await scheduler.tick(self._sm, self._jobs)
            report.jobs = len(ran.succeeded) + len(ran.failed)
        return report

    async def _sweep_browser(self, report: TickReport) -> None:
        now = time.monotonic()
        if self._browser is None or now - self._browser_swept < BROWSER_SWEEP_EVERY:
            return
        self._browser_swept = now
        try:
            closed = await self._browser.sweep_expired()
        except Exception as exc:  # noqa: BLE001 — сбой закрытия сессий не должен останавливать рабочий цикл
            log.error("истёкшие браузерные сессии: сбой закрытия: %s", type(exc).__name__)
            return
        if closed:
            report.notes.append(f"browser sessions expired: {closed}")

    async def _recover_orphaned_calls(self, report: TickReport) -> None:
        """Раз в минуту: платные вызовы без итога от упавшего процесса или восстановленной копии становятся «неопределёнными» для сверки."""
        now = time.monotonic()
        if now - self._orphans_checked < ORPHAN_CHECK_EVERY:
            return
        self._orphans_checked = now
        try:
            orphans = await paid_calls.recover_orphaned_dispatches(
                self._sm, non_llm_after=timedelta(hours=24)
            )
        except Exception as exc:  # noqa: BLE001 — сбой разбора не должен останавливать рабочий цикл
            log.error("осиротевшие платные вызовы: сбой разбора: %s", type(exc).__name__)
            return
        if orphans:
            report.notes.append(f"orphaned paid calls: {len(orphans)}")

    async def run(self) -> None:
        log.info("рабочий цикл запущен (holder=%s)", self.holder_id)
        await self.stop_participant.start()
        leader_keeper = asyncio.create_task(self._keep_leadership(), name="swarmdeck-leader-keeper")
        resource_keeper = asyncio.create_task(self._keep_resources(), name="swarmdeck-resource-keeper")
        try:
            while not self._stop.is_set():
                try:
                    await self.tick()
                except SwarmError as exc:
                    log.warning("проход не удался: %s", exc.code.value)
                except Exception as exc:  # noqa: BLE001 — цикл не должен умирать молча; детали без значений
                    log.error("проход упал: %s", type(exc).__name__)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), self._interval)
        finally:
            leader_keeper.cancel()
            resource_keeper.cancel()
            await asyncio.gather(leader_keeper, resource_keeper, return_exceptions=True)
            await self.stop_participant.aclose()
            await self._actuator.shutdown()
            if self._leadership is not None:
                async with transaction(self._sm) as session:
                    await orchestrator.release_leadership(session, self.holder_id, self._leadership.leader_epoch)

    def stop(self) -> None:
        self._stop.set()
