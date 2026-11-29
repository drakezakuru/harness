"""Auto-scaling worker pool: agents-per-node from measured memory and budget.

The pool holds concrete worker slots. ``apply`` spawns idle slots up to the target
and reaps only *idle* slots, so a busy task is never killed to satisfy a smaller
target. Targets come from ``AutoScaler``: measured free RAM minus reserved RAM
minus headroom, divided by a per-agent footprint, further bounded by remaining
budget and node maxima. Every change is emitted as a ``ScalingEvent`` and counted
in ``ScalingReport`` — the scaling itself is measured, not asserted.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from harness.distributed.errors import PoolError
from harness.distributed.model import NodeObservation, NodeScaling, ScalingEvent, ScalingReport

_UNBOUNDED_SLOTS = 1 << 30


@dataclass(frozen=True)
class AutoScaleConfig:
    mb_per_agent: int = 512
    ram_headroom_mb: int = 256
    max_agents_per_node: int = 8
    min_agents_per_node: int = 0
    usd_per_agent: float = 0.0

    def __post_init__(self) -> None:
        if type(self.mb_per_agent) is not int or self.mb_per_agent < 1:
            raise ValueError("mb_per_agent:invalid")
        if type(self.ram_headroom_mb) is not int or self.ram_headroom_mb < 0:
            raise ValueError("ram_headroom_mb:invalid")
        if type(self.max_agents_per_node) is not int or self.max_agents_per_node < 0:
            raise ValueError("max_agents_per_node:invalid")
        if type(self.min_agents_per_node) is not int or self.min_agents_per_node < 0:
            raise ValueError("min_agents_per_node:invalid")
        if type(self.usd_per_agent) not in (int, float) or isinstance(self.usd_per_agent, bool) or self.usd_per_agent < 0:
            raise ValueError("usd_per_agent:invalid")


@dataclass(frozen=True)
class Desired:
    target: int
    cap: int
    memory_slots: int
    budget_slots: int
    demand: int | None


class AutoScaler:
    def __init__(self, config: AutoScaleConfig | None = None) -> None:
        self.config = config or AutoScaleConfig()

    def desired(
        self,
        observation: NodeObservation,
        *,
        demand: int,
        reserved_ram_mb: int = 0,
        budget_remaining_usd: float | None = None,
    ) -> Desired:
        cfg = self.config
        free_after_reserve = observation.ram_free_mb - reserved_ram_mb
        memory_slots = max(0, (free_after_reserve - cfg.ram_headroom_mb) // cfg.mb_per_agent)
        # The node's own measured budget and the caller's global budget are both
        # ceilings: an agent may only be placed if both can pay for it.
        node_budget = observation.budget_usd_remaining
        if budget_remaining_usd is None:
            effective_budget = node_budget
        elif node_budget is None:
            effective_budget = budget_remaining_usd
        else:
            effective_budget = min(budget_remaining_usd, node_budget)
        if cfg.usd_per_agent > 0 and effective_budget is not None:
            budget_slots = max(0, int(effective_budget // cfg.usd_per_agent))
        else:
            budget_slots = _UNBOUNDED_SLOTS
        cap = min(cfg.max_agents_per_node, memory_slots, budget_slots, observation.max_agents)
        wanted = max(0, int(demand))
        target = min(wanted, cap)
        target = max(target, min(cfg.min_agents_per_node, cap))
        return Desired(target=target, cap=cap, memory_slots=memory_slots,
                       budget_slots=budget_slots, demand=demand)


class WorkerPool:
    """Slot pool keyed by node. Busy slots are fenced by leases at a higher layer."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._workers: dict[str, dict[str, bool]] = {}
        self._owner: dict[str, str] = {}
        self._desired: dict[str, int] = {}
        self._counter = 0
        self._seq = 0
        self._events: list[ScalingEvent] = []

    def apply(self, node_id: str, desired: int, *, at: float) -> tuple[int, int]:
        if type(desired) is not int or desired < 0:
            raise PoolError("desired:invalid")
        with self._lock:
            self._desired[node_id] = desired
            slots = self._workers.setdefault(node_id, {})
            spawned = 0
            reaped = 0
            while len(slots) < desired:
                self._counter += 1
                worker_id = f"{node_id}-w{self._counter}"
                slots[worker_id] = False
                self._owner[worker_id] = node_id
                spawned += 1
                self._emit(node_id, "spawn", worker_id, desired, at)
            if any(slots.values()):
                # A live task owns a slot. Never shrink the pool underneath it:
                # surplus idle slots are reaped by release() when that task ends.
                return spawned, reaped
            while len(slots) > desired:
                idle = next((worker_id for worker_id, busy in slots.items() if not busy), None)
                if idle is None:
                    break  # never reap a busy slot; it is released by its task
                del slots[idle]
                self._owner.pop(idle, None)
                reaped += 1
                self._emit(node_id, "reap", idle, desired, at)
            return spawned, reaped

    def acquire(self, node_id: str) -> str | None:
        with self._lock:
            slots = self._workers.get(node_id, {})
            worker_id = next((wid for wid, busy in slots.items() if not busy), None)
            if worker_id is not None:
                slots[worker_id] = True
            return worker_id

    def release(self, worker_id: str, *, at: float = 0.0) -> bool:
        with self._lock:
            node_id = self._owner.get(worker_id)
            if node_id is None:
                return False
            slots = self._workers.get(node_id, {})
            if worker_id in slots:
                if len(slots) > self._desired.get(node_id, len(slots)):
                    del slots[worker_id]
                    self._owner.pop(worker_id, None)
                    self._emit(node_id, "reap", worker_id, self._desired.get(node_id, 0), at)
                else:
                    slots[worker_id] = False
            return True

    def busy(self, node_id: str) -> int:
        with self._lock:
            return sum(1 for busy in self._workers.get(node_id, {}).values() if busy)

    def idle(self, node_id: str) -> int:
        with self._lock:
            return sum(1 for busy in self._workers.get(node_id, {}).values() if not busy)

    def size(self, node_id: str) -> int:
        with self._lock:
            return len(self._workers.get(node_id, {}))

    def busy_total(self) -> int:
        with self._lock:
            return sum(1 for slots in self._workers.values() for busy in slots.values() if busy)

    def apply_nodes(
        self,
        scaler: AutoScaler,
        observations: dict[str, NodeObservation],
        demand: dict[str, int],
        *,
        reserved_ram: dict[str, int],
        budget_remaining_usd: float | None,
        at: float,
    ) -> ScalingReport:
        nodes: list[NodeScaling] = []
        for node_id, observation in observations.items():
            want = demand.get(node_id, 0)
            desired = scaler.desired(
                observation,
                demand=want,
                reserved_ram_mb=reserved_ram.get(node_id, 0),
                budget_remaining_usd=budget_remaining_usd,
            )
            spawned, reaped = self.apply(node_id, desired.target, at=at)
            nodes.append(NodeScaling(
                node_id=node_id,
                desired=desired.target,
                active=self.busy(node_id),
                idle=self.idle(node_id),
                memory_slots=desired.memory_slots,
                budget_slots=desired.budget_slots,
                demand=want,
                spawned=spawned,
                reaped=reaped,
            ))
        with self._lock:
            events = tuple(self._events)
        return ScalingReport(at=at, nodes=tuple(nodes), events=events)

    def _emit(self, node_id: str, kind: str, worker_id: str, desired: int, at: float) -> None:
        self._seq += 1
        self._events.append(ScalingEvent(
            seq=self._seq, at=float(at), node_id=node_id, kind=kind, worker_id=worker_id,
            desired=desired, active=sum(1 for busy in self._workers.get(node_id, {}).values() if busy),
        ))

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {
                node_id: {"size": len(slots),
                          "busy": sum(1 for busy in slots.values() if busy),
                          "idle": sum(1 for busy in slots.values() if not busy),
                          "desired": self._desired.get(node_id, 0)}
                for node_id, slots in self._workers.items()
            }
