"""Distributed self-orchestration: registry → scaling → placement → leases → resume.

One ``tick`` is deterministic and side-effect ordered:

1. expire overdue leases and return their tasks to ``pending`` (restart-safe);
2. collect executor completions and fence stale epochs;
3. renew heartbeats of live leases;
4. fail tasks that exhausted attempts;
5. recompute auto-scaling targets from measured RAM/budget and apply spawn/reap;
6. place age-fair, dependency-aware work into the scaled slots;
7. start placements under a fresh fenced lease and a pool worker.

``cancel`` walks the durable parent/child tree, revokes every lease, releases the
pool slots and marks descendants cancelled — children never outlive a cancelled
parent. Children are independent tasks here, so one child's failure becomes a
``blocked`` dependent (with an explicit reason) instead of a stalled scheduler.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from harness.distributed.errors import LeaseError, StoreError, ValidationError
from harness.distributed.executor import Executor, Submission
from harness.distributed.leases import LeaseManager, LeasePolicy
from harness.distributed.model import (
    TERMINAL_STATES,
    ExecutionResult,
    NodeObservation,
    Placement,
    RejectReason,
    Rejection,
    ScalingReport,
    TaskContext,
    TaskSpec,
    TaskState,
    TaskView,
)
from harness.distributed.placer import Placer
from harness.distributed.registry import NodeRegistry
from harness.distributed.scaling import AutoScaleConfig, AutoScaler, WorkerPool
from harness.distributed.store import SqliteStore
from harness.distributed.worktree import WorktreeManager


@dataclass
class Running:
    handle: str
    executor: Executor
    worker_id: str
    lease_id: str
    epoch: int


@dataclass
class TickReport:
    at: float
    placed: list[Placement] = field(default_factory=list)
    rejections: list[Rejection] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    completed: list[tuple[str, TaskState]] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    scaling: ScalingReport | None = None
    running: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def rejected_reasons(self) -> dict[str, str]:
        return {item.task_id: item.reason.value for item in self.rejections}


@dataclass
class RunResult:
    ticks: int
    stalled: bool
    reports: list[TickReport]
    remaining: list[TaskView]

    @property
    def terminal(self) -> bool:
        return not self.remaining


class DistributedOrchestrator:
    def __init__(
        self,
        *,
        store: SqliteStore,
        registry: NodeRegistry,
        node_id: str,
        worktree_root: str | Path,
        executor: Executor,
        node_executors: Mapping[str, Executor] | None = None,
        node_worktrees: Mapping[str, WorktreeManager] | None = None,
        git_repository: str | Path | None = None,
        clock: Callable[[], float] = time.time,
        lease_policy: LeasePolicy | None = None,
        placer: Placer | None = None,
        autoscaler: AutoScaler | None = None,
        autoscale_config: AutoScaleConfig | None = None,
        pool: WorkerPool | None = None,
        budget_usd: float | None = None,
    ) -> None:
        if not isinstance(store, SqliteStore):
            raise StoreError("store:invalid")
        self.store = store
        self.registry = registry
        self.node_id = node_id
        self._clock = clock
        self.leases = LeaseManager(store, clock=clock, policy=lease_policy)
        self.placer = placer or Placer()
        self.autoscaler = autoscaler or AutoScaler(autoscale_config)
        self.pool = pool or WorkerPool()
        self.worktrees = WorktreeManager(store, worktree_root, node_id=node_id, git_repository=git_repository)
        self._worktrees = dict(node_worktrees or {})
        self._worktrees[node_id] = self.worktrees
        self.executor = executor
        self._executors = {node_id: executor, **(node_executors or {})}
        if self._executors[node_id] is not executor or len({id(e) for e in self._executors.values()}) != len(self._executors):
            raise ValueError("executor:one_distinct_instance_per_node_required")
        if budget_usd is not None and (type(budget_usd) not in (int, float) or budget_usd < 0):
            raise ValueError("budget_usd:invalid")
        self._budget_usd = None if budget_usd is None else float(budget_usd)
        self._running: dict[str, Running] = {}
        self._lock = threading.RLock()

    # ---- public lifecycle ------------------------------------------------------
    def heartbeat(self, observation: NodeObservation) -> bool:
        return self.registry.heartbeat(observation)

    def submit(self, spec: TaskSpec, *, now: float | None = None) -> TaskView:
        stamp = self._now(now)
        with self.store.write_transaction():
            if isinstance(spec, TaskSpec) and spec.parent_id is not None:
                self.store.require_task(spec.parent_id)
            view = self.store.create_task(spec, now=stamp)
            if view.state == TaskState.PENDING and self.store.subtree_cancelled(view.task_id):
                return self.store.finish_task(view.task_id, TaskState.CANCELLED,
                                              reason="ancestor_cancelled", now=stamp)
            return view

    def get(self, task_id: str) -> TaskView | None:
        return self.store.get_task(task_id)

    def cancel(self, task_id: str, *, reason: str = "cancelled", now: float | None = None) -> list[str]:
        stamp = self._now(now)
        with self._lock, self.store.write_transaction():
            self.store.require_task(task_id)
            self.store.mark_subtree_cancelled(task_id)
            targets = [task_id] + self.store.descendants(task_id)
            cancelled: list[str] = []
            for candidate in targets:
                view = self.store.get_task(candidate)
                if view is None or view.terminal:
                    continue
                running = self._running.pop(candidate, None)
                if running is not None:
                    running.executor.cancel(running.handle)
                    self.pool.release(running.worker_id, at=stamp)
                    try:
                        self.leases.revoke(running.lease_id, now=stamp)
                    except LeaseError:
                        self.store.append_event(
                            "lease.revoke_skipped", task_id=candidate,
                            detail={"lease_id": running.lease_id, "why": "already_inactive"}, now=stamp,
                        )
                lease = self.leases.active(candidate)
                if lease is not None:
                    try:
                        self.leases.revoke(lease.lease_id, now=stamp)
                    except LeaseError:
                        self.store.append_event(
                            "lease.revoke_skipped", task_id=candidate,
                            detail={"lease_id": lease.lease_id, "why": "already_inactive"}, now=stamp,
                        )
                self.store.finish_task(candidate, TaskState.CANCELLED, reason=reason, now=stamp)
                cancelled.append(candidate)
            return cancelled

    def is_cancelled(self, task_id: str) -> bool:
        view = self.store.get_task(task_id)
        return view is not None and view.state == TaskState.CANCELLED

    # ---- context helpers used by runners --------------------------------------
    def owns_lease(self, context: TaskContext) -> bool:
        view = self.store.get_task(context.task.task_id)
        return (
            view is not None and view.state == TaskState.RUNNING
            and view.lease_id == context.lease_id and view.lease_epoch == context.lease_epoch
            and self.leases.verify(view.task_id, context.lease_id, context.lease_epoch)
        )

    @contextmanager
    def fenced(self, context: TaskContext):
        with self.store.write_transaction():
            if not self.owns_lease(context):
                raise LeaseError("lease:fenced")
            yield

    def claim_effect(self, task_id: str, step_id: str) -> bool:
        return self.store.claim_effect(task_id, step_id, now=self._now(None))

    def save_checkpoint(self, task_id: str, step: int, payload: dict | None = None,
                        *, context: TaskContext | None = None) -> None:
        stamp = self._now(None)
        durable_step = self.store.save_checkpoint(task_id, step, payload or {}, now=stamp)
        durable_payload = self.store.read_checkpoint(task_id) or {"step": durable_step, "payload": payload or {}}
        self.write_worktree_file(
            task_id, "checkpoint.json",
            json.dumps(durable_payload, sort_keys=True, ensure_ascii=False),
            context=context,
        )

    def write_worktree_file(self, task_id: str, rel_path: str, content: str | bytes,
                            *, context: TaskContext | None = None) -> str:
        manager = self._worktrees.get(context.node_id, self.worktrees) if context else self.worktrees
        return manager.write_file(task_id, rel_path, content, now=self._now(None),
                                  workspace=context.worktree_path if context else None)

    def read_worktree_file(self, task_id: str, rel_path: str) -> bytes:
        return self.worktrees.read_file(task_id, rel_path)

    def renew_lease(self, lease_id: str, epoch: int) -> bool:
        try:
            self.leases.renew(lease_id, epoch=epoch, now=self._now(None))
            return True
        except LeaseError:
            return False

    def add_usd(self, task_id: str, amount: float) -> None:
        self.store.add_usd(task_id, amount, now=self._now(None))

    def budget_remaining_usd(self) -> float | None:
        if self._budget_usd is None:
            return None
        return max(0.0, self._budget_usd - self.store.total_usd())

    # ---- one scheduling cycle -------------------------------------------------
    def tick(self, *, now: float | None = None) -> TickReport:
        stamp = self._now(now)
        report = TickReport(at=stamp)
        with self._lock:
            with self.store.write_transaction():
                plan = self._plan_tick(stamp, report)
                reserved = []
                try:
                    for placement in plan.placements:
                        allocation = self._reserve(placement, stamp, report)
                        if allocation is not None:
                            reserved.append((placement, *allocation))
                except BaseException:
                    for _, worker_id, _ in reserved:
                        self.pool.release(worker_id, at=stamp)
                    raise
            for placement, worker_id, context in reserved:
                self._dispatch(placement, worker_id, context, stamp, report)
            report.running = len(self._running)
        return report

    def _plan_tick(self, stamp: float, report: TickReport):
            self._recover_expired(stamp, report)
            self._collect(stamp, report)
            self._renew_running(stamp)
            self._fail_exhausted(stamp, report)

            observations = self.registry.fresh_observations(now=stamp)
            unavailable = observations.keys() - self._executors.keys()
            if unavailable:
                report.notes.append(f"no executor for node(s): {', '.join(sorted(unavailable))}")
            known = {observation.node_id for observation in self.registry.all()}
            stale = frozenset(known - set(observations))
            observations = {key: obs for key, obs in observations.items() if key in self._executors}
            tasks = self.store.list_tasks()
            reserved_ram = self.leases.reserved_ram(now=stamp)
            reserved_slots = self.leases.active_slots(now=stamp)
            occupied = {key: max(obs.running_agents, reserved_slots.get(key, 0))
                        for key, obs in observations.items()}
            budget = self.budget_remaining_usd()
            specs = {view.task_id: view.spec for view in tasks}
            reserved_budget: dict[str, float] = {}
            reserved_cpu: dict[str, int] = {}
            for lease in self.store.active_leases():
                if lease.expires_at > stamp and lease.task_id in specs:
                    reserved_budget[lease.node_id] = (
                        reserved_budget.get(lease.node_id, 0.0) + specs[lease.task_id].est_usd
                    )
                    reserved_cpu[lease.node_id] = (
                        reserved_cpu.get(lease.node_id, 0) + specs[lease.task_id].cpu_millicores
                    )
            if budget is not None:
                budget = max(0.0, budget - sum(reserved_budget.values()))
            slot_caps = {
                node_id: self.autoscaler.desired(
                    obs, demand=0, reserved_ram_mb=reserved_ram.get(node_id, 0),
                    budget_remaining_usd=budget,
                ).cap
                for node_id, obs in observations.items()
            }
            plan = self.placer.plan(
                tasks, observations,
                now=stamp,
                reserved_ram=reserved_ram,
                reserved_cpu=reserved_cpu,
                reserved_slots=occupied,
                slot_caps=slot_caps,
                budget_remaining_usd=budget,
                reserved_budget=reserved_budget,
                stale_nodes=stale,
            )
            demand = dict(occupied)
            for placement in plan.placements:
                demand[placement.node_id] = demand.get(placement.node_id, 0) + 1
            report.scaling = self.pool.apply_nodes(
                self.autoscaler, observations, demand,
                reserved_ram=reserved_ram, budget_remaining_usd=budget, at=stamp,
            )
            report.rejections = list(plan.rejections)
            for rejection in plan.rejections:
                if rejection.reason == RejectReason.DEPENDENCY_FAILED:
                    view = self.store.get_task(rejection.task_id)
                    if view is not None and view.state == TaskState.PENDING:
                        self.store.finish_task(
                            rejection.task_id, TaskState.BLOCKED,
                            reason=RejectReason.DEPENDENCY_FAILED.value, now=stamp,
                        )
                        report.blocked.append(rejection.task_id)

            return plan

    def run_until_idle(self, *, max_ticks: int = 200, now_step: float | None = None,
                       wait_timeout: float = 0.0) -> RunResult:
        """Drive ticks until every task is terminal or the scheduler provably stalls.

        With a ``ManualExecutor`` queued submissions are executed between ticks.
        With a ``ThreadedExecutor`` the caller may pass ``wait_timeout`` to wait for
        completion; otherwise a genuine stall (no work in flight) is reported.
        """
        reports: list[TickReport] = []
        idle_streak = 0
        stamp = None
        for index in range(int(max_ticks)):
            for executor in self._executors.values():
                if index > 0 and hasattr(executor, "run_pending"):
                    executor.run_pending()
                if wait_timeout and hasattr(executor, "wait"):
                    executor.wait(timeout=wait_timeout)
            stamp = self._now(stamp if now_step is None else (stamp or self._now(None)) + now_step)
            report = self.tick(now=stamp)
            reports.append(report)
            remaining = [view for view in self.store.list_tasks() if view.state not in TERMINAL_STATES]
            if not remaining:
                return RunResult(index + 1, False, reports, [])
            progressed = (
                bool(report.placed or report.completed or report.recovered or report.blocked)
                or report.running > 0
                or (report.scaling is not None and (report.scaling.spawned_total or report.scaling.reaped_total))
            )
            idle_streak = 0 if progressed else idle_streak + 1
            if idle_streak >= 3:
                return RunResult(index + 1, True, reports, remaining)
        remaining = [view for view in self.store.list_tasks() if view.state not in TERMINAL_STATES]
        return RunResult(int(max_ticks), bool(remaining), reports, remaining)

    # ---- internal: recovery / collect ----------------------------------------
    def _recover_expired(self, now: float, report: TickReport) -> None:
        for lease in self.leases.sweep(now=now):
            view = self.store.get_task(lease.task_id)
            if view is None or view.state != TaskState.RUNNING or view.lease_id != lease.lease_id:
                continue
            self._drop_running(lease.task_id, now)
            self.store.reset_to_pending(lease.task_id, reason="lease_expired", now=now)
            report.recovered.append(lease.task_id)
        # Defensive: a running row whose lease row is already gone/inactive must not wedge.
        for view in self.store.list_tasks({TaskState.RUNNING}):
            if self.leases.active(view.task_id) is None:
                self._drop_running(view.task_id, now)
                self.store.reset_to_pending(view.task_id, reason="lease_missing", now=now)
                report.recovered.append(view.task_id)

    def _collect(self, now: float, report: TickReport) -> None:
        for executor in self._executors.values():
            for submission in executor.poll():
                self._complete(executor, submission, now, report)

    def _complete(self, executor: Executor, submission: Submission, now: float, report: TickReport) -> None:
        task_id = submission.context.task.task_id
        running = self._running.get(task_id)
        if running is None or running.executor is not executor or running.handle != submission.handle:
            report.notes.append(f"ignored completion for {task_id}: no matching in-flight handle")
            return
        self._running.pop(task_id, None)
        self.pool.release(running.worker_id, at=now)
        if submission.state == "persisted":
            report.completed.append((task_id, self.store.require_task(task_id).state))
            return
        if not self.leases.verify(task_id, running.lease_id, running.epoch, now=now):
            report.notes.append(f"fenced stale completion for {task_id}")
            return
        view = self.store.get_task(task_id)
        if view is None or view.state != TaskState.RUNNING or view.lease_id != running.lease_id:
            report.notes.append(f"fenced completion for {task_id}: task is no longer leased")
            return
        if submission.state == "cancelled":
            try:
                self.leases.release(running.lease_id, now=now)
            except LeaseError:
                report.notes.append(f"cancel completion lease {running.lease_id} already inactive")
            return
        if submission.state == "crashed":
            # Leave the lease for expiry: an unexpected crash is recovered only when
            # the fence times out, never by trusting the crashed process.
            self.store.append_event(
                "task.interrupted", task_id=task_id, node_id=running.lease_id and submission.context.node_id,
                detail={"error": type(submission.error).__name__ if submission.error else "unknown"}, now=now,
            )
            report.notes.append(f"interrupted {task_id}; awaiting lease expiry")
            return
        result = submission.result or ExecutionResult(False, "no result")
        if result.success:
            self.store.finish_task(task_id, TaskState.DONE, reason=result.detail or None, now=now)
            report.completed.append((task_id, TaskState.DONE))
        else:
            self.store.finish_task(task_id, TaskState.FAILED, reason=result.detail or "execution_failed", now=now)
            report.completed.append((task_id, TaskState.FAILED))
        try:
            self.leases.release(running.lease_id, now=now)
        except LeaseError:
            report.notes.append(f"completed task {task_id} lease already inactive")

    def _renew_running(self, now: float) -> None:
        for task_id, running in list(self._running.items()):
            if getattr(running.executor, "worker_renews", False):
                continue
            try:
                self.leases.renew(running.lease_id, epoch=running.epoch, now=now)
            except LeaseError:
                self._drop_running(task_id, now)

    def _fail_exhausted(self, now: float, report: TickReport) -> None:
        for view in self.store.list_tasks({TaskState.PENDING}):
            if view.attempts >= view.spec.max_attempts:
                self.store.finish_task(view.task_id, TaskState.FAILED, reason="attempts_exhausted", now=now)
                report.completed.append((view.task_id, TaskState.FAILED))

    # ---- internal: demand + start --------------------------------------------
    def _reserve(self, placement: Placement, now: float, report: TickReport) -> tuple[str, TaskContext] | None:
        executor = self._executors[placement.node_id]
        worker_id = self.pool.acquire(placement.node_id)
        if worker_id is None:
            report.notes.append(f"no pool slot for {placement.task_id} on {placement.node_id}")
            return
        try:
            lease = self.leases.acquire(placement.task_id, placement.node_id, ram_mb=placement.ram_mb, now=now)
        except LeaseError as exc:
            self.pool.release(worker_id, at=now)
            report.notes.append(f"lease refused for {placement.task_id}: {exc}")
            return
        try:
            resume_from = self.store.checkpoint_step(placement.task_id)
            view = self.store.mark_running(
                placement.task_id, node_id=placement.node_id, lease_id=lease.lease_id,
                lease_epoch=lease.epoch, resume_from=resume_from, now=now,
            )
            manager = self._worktrees.get(placement.node_id, self.worktrees)
            path = (None if getattr(executor, "worker_materializes", False) else
                    manager.materialize(placement.task_id, now=now, epoch=lease.epoch))
        except (StoreError, ValidationError, OSError) as exc:
            self.pool.release(worker_id, at=now)
            self.leases.release(lease.lease_id, now=now)
            reason = "worktree:io_failure" if isinstance(exc, OSError) else str(exc)
            self.store.finish_task(placement.task_id, TaskState.FAILED, reason=reason, now=now)
            report.completed.append((placement.task_id, TaskState.FAILED))
            return
        context = TaskContext(
            task=view.spec,
            node_id=placement.node_id,
            lease_id=lease.lease_id,
            lease_epoch=lease.epoch,
            attempt=view.attempts,
            worktree_path=path,
            resume_from=resume_from,
            orchestrator=self,
        )
        return worker_id, context

    def _dispatch(self, placement: Placement, worker_id: str, context: TaskContext,
                  now: float, report: TickReport) -> None:
        executor = self._executors[placement.node_id]
        # The reservation is already committed. Serialize the final fence
        # with cancellation/recovery on other coordinator connections.
        try:
            with self.fenced(context):
                handle = executor.submit(context)
        except Exception as exc:
            self.pool.release(worker_id, at=now)
            with self.store.write_transaction():
                view = self.store.require_task(placement.task_id)
                if view.state == TaskState.RUNNING and view.lease_id == context.lease_id:
                    self.leases.release(context.lease_id, now=now)
                    self.store.reset_to_pending(placement.task_id, reason="dispatch_failed", now=now)
            report.notes.append(f"dispatch failed for {placement.task_id}: {type(exc).__name__}")
            return
        self._running[placement.task_id] = Running(handle, executor, worker_id, context.lease_id, context.lease_epoch)
        report.placed.append(placement)

    def _drop_running(self, task_id: str, now: float) -> None:
        running = self._running.pop(task_id, None)
        if running is not None:
            running.executor.cancel(running.handle)
            self.pool.release(running.worker_id, at=now)

    def _now(self, now: float | None) -> float:
        return self._clock() if now is None else float(now)

    # ---- inspection -----------------------------------------------------------
    def snapshot(self) -> dict[str, object]:
        tasks = self.store.list_tasks()
        counts: dict[str, int] = {}
        for view in tasks:
            counts[view.state.value] = counts.get(view.state.value, 0) + 1
        return {
            "node_id": self.node_id,
            "tasks": counts,
            "running": len(self._running),
            "pool": self.pool.snapshot(),
            "leases": len(self.store.active_leases()),
        }
