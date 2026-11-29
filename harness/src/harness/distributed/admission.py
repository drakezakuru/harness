"""Resource admission by measured facts.

The controller does not trust declared capacity or totals: it subtracts the RAM
already reserved by live leases from the last measured free RAM, reserves explicit
headroom, caps the agent count from the auto-scaler and compares load per core.
Every refusal returns a stable reason code plus a bounded human detail so callers
can report *why* a task waits (the gate requires an explicit reason).
"""

from __future__ import annotations

from dataclasses import dataclass

from harness.distributed.model import NodeObservation, RejectReason, TaskSpec


@dataclass(frozen=True)
class AdmissionConfig:
    ram_headroom_mb: int = 256
    max_load_ratio: float = 1.0
    account_task_cpu: bool = True

    def __post_init__(self) -> None:
        if type(self.ram_headroom_mb) is not int or self.ram_headroom_mb < 0:
            raise ValueError("ram_headroom_mb:invalid")
        if type(self.max_load_ratio) not in (int, float) or isinstance(self.max_load_ratio, bool) \
                or not self.max_load_ratio > 0:
            raise ValueError("max_load_ratio:invalid")


@dataclass(frozen=True)
class AdmissionDecision:
    granted: bool
    reason: RejectReason | None = None
    detail: str = ""

    @classmethod
    def allow(cls) -> "AdmissionDecision":
        return cls(True)


class AdmissionController:
    def __init__(self, config: AdmissionConfig | None = None) -> None:
        self.config = config or AdmissionConfig()

    def evaluate(
        self,
        task: TaskSpec,
        observation: NodeObservation,
        *,
        reserved_ram_mb: int,
        reserved_slots: int,
        slot_cap: int,
        budget_remaining_usd: float | None = None,
        reserved_cpu_millicores: int = 0,
    ) -> AdmissionDecision:
        cfg = self.config
        if not isinstance(observation, NodeObservation):
            return AdmissionDecision(False, RejectReason.NO_NODES, "observation:invalid")
        if reserved_ram_mb < 0 or reserved_slots < 0 or slot_cap < 0 or reserved_cpu_millicores < 0:
            return AdmissionDecision(False, RejectReason.NO_NODES, "reservation:invalid")
        if task.role not in observation.roles:
            return AdmissionDecision(False, RejectReason.ROLE_MISMATCH,
                                     f"node {observation.node_id} does not provide role {task.role}")
        if task.zone is not None and task.zone != observation.zone:
            return AdmissionDecision(False, RejectReason.ZONE_MISMATCH,
                                     f"task zone {task.zone} != node zone {observation.zone}")
        if budget_remaining_usd is not None and budget_remaining_usd < task.est_usd:
            return AdmissionDecision(False, RejectReason.BUDGET_EXHAUSTED,
                                     f"estimated {task.est_usd:g} USD exceeds remaining "
                                     f"{budget_remaining_usd:g} USD")
        if reserved_slots >= slot_cap:
            return AdmissionDecision(False, RejectReason.AGENTS_CAP,
                                     f"agent slots full ({reserved_slots}/{slot_cap})")
        free_measured = observation.ram_free_mb - reserved_ram_mb
        if free_measured - task.ram_mb < cfg.ram_headroom_mb:
            return AdmissionDecision(
                False, RejectReason.INSUFFICIENT_RAM,
                f"measured free {observation.ram_free_mb} MB - reserved {reserved_ram_mb} MB "
                f"< task {task.ram_mb} MB + headroom {cfg.ram_headroom_mb} MB",
            )
        if cfg.account_task_cpu:
            projected = observation.load_ratio + (
                reserved_cpu_millicores + task.cpu_millicores
            ) / (observation.cpu_count * 1000)
            if projected > cfg.max_load_ratio:
                return AdmissionDecision(
                    False, RejectReason.LOAD_HIGH,
                    f"projected load {projected:.3f} > ceiling {cfg.max_load_ratio:g}",
                )
        return AdmissionDecision.allow()
