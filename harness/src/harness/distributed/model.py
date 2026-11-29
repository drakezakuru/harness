"""Domain values for distributed self-orchestration (H-DIST-ORCH).

These are harness-internal values, not backend WIRE DTOs. They generalize the
facts already tracked separately by autopilot (pending work + budget), the server
worker (leases/heartbeat), the agent registry (role/zone/identity) and node
observations (measured CPU/RAM/load). Everything is immutable and validated on
construction; unknown or stale facts are never treated as free capacity.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import Enum

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
MAX_PRIORITY = 1_000_000


def _id(value: object, name: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"{name}:invalid")
    return value


def _token(value: object, name: str) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError(f"{name}:invalid")
    return value


def _int(value: object, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name}:invalid")
    return value


def _float(value: object, name: str, low: float, high: float) -> float:
    if type(value) not in (int, float) or isinstance(value, bool):
        raise ValueError(f"{name}:invalid")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError(f"{name}:invalid")
    return number


class TaskState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"

    @property
    def terminal(self) -> bool:
        return self in {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED, TaskState.BLOCKED}


TERMINAL_STATES = frozenset({TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED, TaskState.BLOCKED})
UNSUCCESSFUL_STATES = frozenset({TaskState.FAILED, TaskState.CANCELLED, TaskState.BLOCKED})


class LeaseState(str, Enum):
    ACTIVE = "active"
    RELEASED = "released"
    EXPIRED = "expired"
    REVOKED = "revoked"


class RejectReason(str, Enum):
    """Why a pending task was not placed this tick. Every rejection carries one."""

    NO_NODES = "no_nodes"
    STALE_NODE = "stale_node"
    ROLE_MISMATCH = "role_mismatch"
    ZONE_MISMATCH = "zone_mismatch"
    DEPENDENCY_PENDING = "dependency_pending"
    DEPENDENCY_FAILED = "dependency_failed"
    INSUFFICIENT_RAM = "insufficient_ram"
    LOAD_HIGH = "load_high"
    AGENTS_CAP = "agents_cap"
    BUDGET_EXHAUSTED = "budget_exhausted"
    ATTEMPTS_EXHAUSTED = "attempts_exhausted"


# Deterministic reporting precedence when several nodes fail for different reasons.
_REASON_PRECEDENCE = (
    RejectReason.ROLE_MISMATCH,
    RejectReason.ZONE_MISMATCH,
    RejectReason.STALE_NODE,
    RejectReason.BUDGET_EXHAUSTED,
    RejectReason.AGENTS_CAP,
    RejectReason.INSUFFICIENT_RAM,
    RejectReason.LOAD_HIGH,
    RejectReason.ATTEMPTS_EXHAUSTED,
)


def report_reason(reasons: set[RejectReason]) -> RejectReason:
    if not reasons:
        return RejectReason.NO_NODES
    for reason in _REASON_PRECEDENCE:
        if reason in reasons:
            return reason
    return RejectReason.NO_NODES


@dataclass(frozen=True)
class NodeObservation:
    """One heartbeat snapshot of a node: measured resources, advertised roles, zone.

    ``ram_free_mb``/``load1`` are measured facts. They must be fresh (see
    ``NodeRegistry.fresh``); an absent or stale measurement is never capacity.
    """

    node_id: str
    observed_at: float
    cpu_count: int
    load1: float
    ram_total_mb: int
    ram_free_mb: int
    roles: frozenset[str]
    zone: str
    max_agents: int
    running_agents: int = 0
    budget_usd_remaining: float | None = None

    def __post_init__(self) -> None:
        _id(self.node_id, "node_id")
        _float(self.observed_at, "observed_at", 0.0, 1e12)
        _int(self.cpu_count, "cpu_count", 1, 4096)
        _float(self.load1, "load1", 0.0, 10_000.0)
        _int(self.ram_total_mb, "ram_total_mb", 1, 1 << 24)
        _int(self.ram_free_mb, "ram_free_mb", 0, self.ram_total_mb)
        _int(self.max_agents, "max_agents", 0, 1024)
        _int(self.running_agents, "running_agents", 0, self.max_agents)
        if not isinstance(self.roles, frozenset) or not self.roles:
            raise ValueError("roles:invalid")
        for role in self.roles:
            _token(role, "role")
        _token(self.zone, "zone")
        if self.budget_usd_remaining is not None:
            _float(self.budget_usd_remaining, "budget_usd_remaining", 0.0, 1e12)

    @property
    def load_ratio(self) -> float:
        """Load per CPU core; the admission controller compares it to a ceiling."""
        return self.load1 / self.cpu_count


@dataclass(frozen=True)
class TaskSpec:
    """A unit of work. Identity is stable across nodes and restarts."""

    task_id: str
    role: str
    ram_mb: int
    cpu_millicores: int = 1000
    zone: str | None = None
    depends_on: tuple[str, ...] = ()
    parent_id: str | None = None
    priority: int = 0
    created_at: float = 0.0
    est_usd: float = 0.0
    max_attempts: int = 3
    git_commit: str | None = None

    def __post_init__(self) -> None:
        _id(self.task_id, "task_id")
        _token(self.role, "role")
        _int(self.ram_mb, "ram_mb", 1, 1 << 24)
        _int(self.cpu_millicores, "cpu_millicores", 1, 1_000_000)
        if self.zone is not None:
            _token(self.zone, "zone")
        # JSON round-trips tuples as lists, so both shapes are accepted and canonicalized.
        if not isinstance(self.depends_on, (tuple, list)):
            raise ValueError("depends_on:invalid")
        depends_on = tuple(self.depends_on)
        for dep in depends_on:
            _id(dep, "depends_on")
        if self.task_id in depends_on:
            raise ValueError("depends_on:self")
        if len(set(depends_on)) != len(depends_on):
            raise ValueError("depends_on:duplicate")
        object.__setattr__(self, "depends_on", depends_on)
        if self.parent_id is not None:
            _id(self.parent_id, "parent_id")
            if self.parent_id == self.task_id:
                raise ValueError("parent_id:self")
        _int(self.priority, "priority", -MAX_PRIORITY, MAX_PRIORITY)
        _float(self.created_at, "created_at", 0.0, 1e12)
        _float(self.est_usd, "est_usd", 0.0, 1e12)
        _int(self.max_attempts, "max_attempts", 1, 100)
        if self.git_commit is not None and (
            not isinstance(self.git_commit, str)
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.git_commit)
        ):
            raise ValueError("git_commit:full_object_id_required")

    @property
    def requires_zone(self) -> bool:
        return self.zone is not None


@dataclass(frozen=True)
class TaskView:
    """Durable task record as read from SQLite."""

    spec: TaskSpec
    state: TaskState
    attempts: int = 0
    node_id: str | None = None
    lease_id: str | None = None
    lease_epoch: int = 0
    reason: str | None = None
    resume_from: int = 0
    updated_at: float = 0.0

    @property
    def task_id(self) -> str:
        return self.spec.task_id

    @property
    def terminal(self) -> bool:
        return self.state.terminal


@dataclass(frozen=True)
class Lease:
    lease_id: str
    task_id: str
    node_id: str
    epoch: int
    issued_at: float
    expires_at: float
    ram_mb: int
    state: LeaseState = LeaseState.ACTIVE

    @property
    def active(self) -> bool:
        return self.state == LeaseState.ACTIVE


@dataclass(frozen=True)
class Placement:
    task_id: str
    node_id: str
    role: str
    ram_mb: int
    zone: str | None


@dataclass(frozen=True)
class Rejection:
    task_id: str
    reason: RejectReason
    detail: str
    node_id: str | None = None


@dataclass(frozen=True)
class PlacementPlan:
    placements: tuple[Placement, ...] = ()
    rejections: tuple[Rejection, ...] = ()

    def by_task(self) -> dict[str, Rejection]:
        return {item.task_id: item for item in self.rejections}


@dataclass(frozen=True)
class ScalingEvent:
    seq: int
    at: float
    node_id: str
    kind: str  # spawn | reap
    worker_id: str
    desired: int
    active: int


@dataclass(frozen=True)
class NodeScaling:
    node_id: str
    desired: int
    active: int
    idle: int
    memory_slots: int
    budget_slots: int
    demand: int
    spawned: int = 0
    reaped: int = 0

    @property
    def utilization(self) -> float:
        return 0.0 if self.desired == 0 else self.active / self.desired


@dataclass(frozen=True)
class ScalingReport:
    at: float
    nodes: tuple[NodeScaling, ...] = ()
    events: tuple[ScalingEvent, ...] = ()

    @property
    def desired_total(self) -> int:
        return sum(node.desired for node in self.nodes)

    @property
    def active_total(self) -> int:
        return sum(node.active for node in self.nodes)

    @property
    def spawned_total(self) -> int:
        return sum(node.spawned for node in self.nodes)

    @property
    def reaped_total(self) -> int:
        return sum(node.reaped for node in self.nodes)

    @property
    def utilization(self) -> float:
        desired = self.desired_total
        return 0.0 if desired == 0 else self.active_total / desired

    def node(self, node_id: str) -> NodeScaling | None:
        for item in self.nodes:
            if item.node_id == node_id:
                return item
        return None


@dataclass
class TaskContext:
    """Execution handle passed to a runner: durable effects, checkpoint, fence."""

    task: TaskSpec
    node_id: str
    lease_id: str
    lease_epoch: int
    attempt: int
    worktree_path: object  # pathlib.Path, kept as object to avoid an import cycle in the dataclass repr
    resume_from: int
    orchestrator: object = field(repr=False, default=None)

    # The public helpers below are thin wrappers so a runner never touches SQLite directly.
    def claim_effect(self, step_id: str) -> bool:
        """Claim a durable at-most-once marker, not the external effect itself."""
        with self.orchestrator.fenced(self):
            return self.orchestrator.claim_effect(self.task.task_id, step_id)

    def save_checkpoint(self, step: int, payload: dict | None = None) -> None:
        with self.orchestrator.fenced(self):
            self.orchestrator.save_checkpoint(self.task.task_id, step, payload or {}, context=self)

    @property
    def checkpoint(self) -> int:
        return int(self.resume_from)

    def write_file(self, rel_path: str, content: str | bytes) -> str:
        with self.orchestrator.fenced(self):
            return self.orchestrator.write_worktree_file(self.task.task_id, rel_path, content, context=self)

    def read_file(self, rel_path: str) -> bytes:
        return self.orchestrator.read_worktree_file(self.task.task_id, rel_path)

    def renew_lease(self) -> bool:
        return bool(self.orchestrator.renew_lease(self.lease_id, self.lease_epoch))

    def cancelled(self) -> bool:
        return not self.orchestrator.owns_lease(self)

    def add_usd(self, amount: float) -> None:
        with self.orchestrator.fenced(self):
            self.orchestrator.add_usd(self.task.task_id, amount)


@dataclass(frozen=True)
class ExecutionResult:
    success: bool
    detail: str = ""
    steps: int | None = None
