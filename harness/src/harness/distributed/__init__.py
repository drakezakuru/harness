"""Distributed self-orchestration for the harness (H-DIST-ORCH).

Generalizes the autopilot pending-work/budget loop, the server worker's fenced
leases and heartbeats, the agent registry's roles/zones and node observations
into one testable subsystem:

* ``NodeRegistry`` — heartbeat RAM/CPU/load/roles/zones, explicit staleness;
* ``Placer`` — capacity/role/zone/dependency placement with age fairness;
* ``AdmissionController`` — admission from measured facts, every refusal reasoned;
* ``AutoScaler`` + ``WorkerPool`` — agents-per-node from memory/budget, spawn/reap;
* ``LeaseManager`` — fenced leases, heartbeat renewal, expiry recovery;
* ``WorktreeManager`` — SQLite-backed worktrees for cross-node resume;
* ``DistributedOrchestrator`` — one deterministic tick tying it together.

S136-10: это **optional-плоскость**, а не часть минимального профиля. Ядро
(``harness.loop``) её не импортирует, минимальный профиль (``harness.minimal``) не
достигает её даже транзитивно; тест ``test_phase_m_architecture`` это фиксирует.
Развивать пакет только при реальном втором узле — не наращивать «на всякий случай».
"""

from harness.distributed.admission import AdmissionConfig, AdmissionController, AdmissionDecision
from harness.distributed.errors import (
    DistError,
    DuplicateTaskError,
    LeaseError,
    PlanError,
    PoolError,
    RegistryError,
    StoreError,
    ValidationError,
)
from harness.distributed.executor import (
    Executor,
    ManualExecutor,
    Submission,
    TaskRunner,
    ThreadedExecutor,
)
from harness.distributed.leases import LeaseManager, LeasePolicy
from harness.distributed.model import (
    ExecutionResult,
    Lease,
    LeaseState,
    NodeObservation,
    Placement,
    PlacementPlan,
    RejectReason,
    Rejection,
    ScalingEvent,
    ScalingReport,
    TaskContext,
    TaskSpec,
    TaskState,
    TaskView,
)
from harness.distributed.orchestrator import DistributedOrchestrator, RunResult, TickReport
from harness.distributed.placer import Placer, dependency_state
from harness.distributed.process import ProcessExecutor
from harness.distributed.pull import Assignment, PullExecutor
from harness.distributed.registry import NodeRegistry, measure_linux_node
from harness.distributed.scaling import AutoScaleConfig, AutoScaler, Desired, WorkerPool
from harness.distributed.store import SqliteStore
from harness.distributed.worktree import WorktreeManager

__all__ = [
    "AdmissionConfig", "AdmissionController", "AdmissionDecision",
    "AutoScaleConfig", "AutoScaler", "Desired", "WorkerPool",
    "DistError", "DuplicateTaskError", "LeaseError", "PlanError", "PoolError",
    "RegistryError", "StoreError", "ValidationError",
    "Executor", "ManualExecutor", "ProcessExecutor", "Submission", "TaskRunner", "ThreadedExecutor",
    "Assignment", "PullExecutor",
    "LeaseManager", "LeasePolicy",
    "ExecutionResult", "Lease", "LeaseState", "NodeObservation", "Placement",
    "PlacementPlan", "RejectReason", "Rejection", "ScalingEvent", "ScalingReport",
    "TaskContext", "TaskSpec", "TaskState", "TaskView",
    "DistributedOrchestrator", "RunResult", "TickReport",
    "Placer", "dependency_state", "NodeRegistry", "measure_linux_node", "SqliteStore", "WorktreeManager",
]
