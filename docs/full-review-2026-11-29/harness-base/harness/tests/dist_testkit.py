"""Shared helpers for the distributed-orchestration tests (not a test module)."""

from __future__ import annotations

from harness.distributed.model import ExecutionResult, NodeObservation, TaskContext

DEFAULT_ROLES = frozenset({"coder", "lead"})


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def obs(
    node_id: str = "node-a",
    *,
    now: float,
    ram_free_mb: int = 4096,
    max_agents: int = 4,
    roles: frozenset[str] = DEFAULT_ROLES,
    zone: str = "zone-a",
    ram_total_mb: int = 8192,
    load1: float = 0.0,
    cpu_count: int = 4,
    running_agents: int = 0,
    budget_usd_remaining: float | None = None,
) -> NodeObservation:
    return NodeObservation(
        node_id=node_id, observed_at=now, cpu_count=cpu_count, load1=load1,
        ram_total_mb=ram_total_mb, ram_free_mb=ram_free_mb, roles=roles, zone=zone,
        max_agents=max_agents, running_agents=running_agents, budget_usd_remaining=budget_usd_remaining,
    )


def ok_runner(_ctx: TaskContext) -> ExecutionResult:
    return ExecutionResult(True, "ok")


def fail_runner(_ctx: TaskContext) -> ExecutionResult:
    return ExecutionResult(False, "boom")
