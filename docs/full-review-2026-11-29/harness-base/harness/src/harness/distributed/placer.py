"""Capacity/role/zone/dependency placement with aging fairness.

Placement is a pure function over the durable task list and the *fresh* node
observations. It reserves resources as it goes, so two tasks cannot both be told
about the same free megabytes. Ordering is age-fair: a task that has waited a full
aging window earns a priority boost. By default it spans the whole priority
range so even the lowest static priority can overtake newly submitted work.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from harness.distributed.admission import AdmissionController
from harness.distributed.errors import PlanError
from harness.distributed.model import (
    MAX_PRIORITY,
    UNSUCCESSFUL_STATES,
    NodeObservation,
    Placement,
    PlacementPlan,
    RejectReason,
    Rejection,
    TaskSpec,
    TaskState,
    TaskView,
    report_reason,
)

DEFAULT_AGING_WINDOW_S = 60.0


@dataclass(frozen=True)
class PendingTask:
    """Read-only projection used for dependency decisions."""

    spec: TaskSpec
    state: TaskState


def dependency_state(task: TaskSpec, views: Mapping[str, TaskView]) -> str:
    """ready | pending | failed. A forward reference counts as pending, not failed."""
    pending = False
    for dep_id in task.depends_on:
        dep = views.get(dep_id)
        if dep is None:
            pending = True
            continue
        if dep.state in UNSUCCESSFUL_STATES:
            return "failed"
        if not dep.terminal:
            pending = True
    return "pending" if pending else "ready"


def age_fair_score(task: TaskSpec, *, now: float, aging_window_s: float, age_boost: float) -> float:
    age = max(0.0, now - task.created_at)
    return float(task.priority) + min(age / aging_window_s, 1.0) * age_boost


class Placer:
    def __init__(
        self,
        admission: AdmissionController | None = None,
        *,
        aging_window_s: float = DEFAULT_AGING_WINDOW_S,
        age_boost: float = 2 * MAX_PRIORITY + 1,
    ) -> None:
        if type(aging_window_s) not in (int, float) or not math.isfinite(aging_window_s) or aging_window_s <= 0:
            raise PlanError("aging_window_s:invalid")
        if type(age_boost) not in (int, float) or not math.isfinite(age_boost) or age_boost < 0:
            raise PlanError("age_boost:invalid")
        self.admission = admission or AdmissionController()
        self.aging_window_s = float(aging_window_s)
        self.age_boost = float(age_boost)

    def score(self, task: TaskSpec, *, now: float) -> float:
        return age_fair_score(task, now=now, aging_window_s=self.aging_window_s, age_boost=self.age_boost)

    def plan(
        self,
        tasks: Sequence[TaskView],
        observations: Mapping[str, NodeObservation],
        *,
        now: float,
        reserved_ram: Mapping[str, int] | None = None,
        reserved_cpu: Mapping[str, int] | None = None,
        reserved_slots: Mapping[str, int] | None = None,
        slot_caps: Mapping[str, int] | None = None,
        budget_remaining_usd: float | None = None,
        reserved_budget: Mapping[str, float] | None = None,
        stale_nodes: frozenset[str] = frozenset(),
    ) -> PlacementPlan:
        views = {view.task_id: view for view in tasks}
        reserved_ram = dict(reserved_ram or {})
        reserved_cpu = dict(reserved_cpu or {})
        reserved_slots = dict(reserved_slots or {})
        slot_caps = dict(slot_caps or {})
        reserved_budget = dict(reserved_budget or {})
        candidates = sorted(observations)
        placements: list[Placement] = []
        rejections: list[Rejection] = []

        pending = [view for view in tasks if view.state == TaskState.PENDING]
        ordered = sorted(
            pending,
            key=lambda view: (-self.score(view.spec, now=now), view.spec.created_at, view.spec.task_id),
        )

        for view in ordered:
            task = view.spec
            status = dependency_state(task, views)
            if status == "failed":
                rejections.append(Rejection(task.task_id, RejectReason.DEPENDENCY_FAILED,
                                            "a dependency failed, was cancelled or is blocked"))
                continue
            if status == "pending":
                rejections.append(Rejection(task.task_id, RejectReason.DEPENDENCY_PENDING,
                                            "dependencies are not terminal yet"))
                continue
            if view.attempts >= task.max_attempts:
                # Exhausted attempts are terminalized by the orchestrator, not silently re-run.
                rejections.append(Rejection(task.task_id, RejectReason.ATTEMPTS_EXHAUSTED,
                                            f"attempts exhausted ({view.attempts}/{task.max_attempts})"))
                continue

            if not candidates:
                reason = RejectReason.STALE_NODE if stale_nodes else RejectReason.NO_NODES
                detail = ("all known nodes are stale" if stale_nodes else "no nodes have reported a heartbeat")
                rejections.append(Rejection(task.task_id, reason, detail))
                continue

            best: tuple[tuple[float, float, float, str], str] | None = None
            failures: list[tuple[RejectReason, str]] = []
            for node_id in candidates:
                observation = observations[node_id]
                cap = slot_caps.get(node_id, observation.max_agents)
                available = budget_remaining_usd
                if observation.budget_usd_remaining is not None:
                    local_budget = max(0.0, observation.budget_usd_remaining - reserved_budget.get(node_id, 0.0))
                    available = local_budget if available is None else min(local_budget, available)
                decision = self.admission.evaluate(
                    task,
                    observation,
                    reserved_ram_mb=reserved_ram.get(node_id, 0),
                    reserved_slots=reserved_slots.get(node_id, 0),
                    slot_cap=cap,
                    budget_remaining_usd=available,
                    reserved_cpu_millicores=reserved_cpu.get(node_id, 0),
                )
                if not decision.granted:
                    assert decision.reason is not None
                    failures.append((decision.reason, decision.detail))
                    continue
                zone_rank = 0.0 if (task.zone is not None and observation.zone == task.zone) else 1.0
                free_after = observation.ram_free_mb - reserved_ram.get(node_id, 0)
                key = (zone_rank, observation.load_ratio, -float(free_after), node_id)
                if best is None or key < best[0]:
                    best = (key, node_id)
            if best is not None:
                # Reservations are keyed by the observation mapping key, so the
                # same identity must be used for scoring, caps and accounting.
                node_id = best[1]
                placements.append(Placement(task.task_id, node_id, task.role, task.ram_mb, task.zone))
                reserved_ram[node_id] = reserved_ram.get(node_id, 0) + task.ram_mb
                reserved_cpu[node_id] = reserved_cpu.get(node_id, 0) + task.cpu_millicores
                reserved_slots[node_id] = reserved_slots.get(node_id, 0) + 1
                reserved_budget[node_id] = reserved_budget.get(node_id, 0.0) + task.est_usd
                if budget_remaining_usd is not None:
                    budget_remaining_usd = max(0.0, budget_remaining_usd - task.est_usd)
                continue

            reasons = {reason for reason, _ in failures}
            reason = report_reason(reasons)
            detail = f"{len(failures)} node(s) rejected"
            if failures:
                first_reason, first_detail = sorted(failures, key=lambda item: (item[0].value, item[1]))[0]
                if first_reason == reason:
                    detail = first_detail
            rejections.append(Rejection(task.task_id, reason, detail))

        return PlacementPlan(tuple(placements), tuple(rejections))
