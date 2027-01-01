"""Node registry: last-known heartbeat observation per node.

The registry stores facts reported by nodes (RAM/CPU/load/roles/zones/agent
count). It never infers a value it was not told. Freshness is decided by the
reader with an explicit TTL, so a silently dead node becomes stale, not free.
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from harness.distributed.errors import RegistryError
from harness.distributed.model import NodeObservation

DEFAULT_TTL_S = 15.0


def measure_linux_node(
    node_id: str, *, roles: frozenset[str], zone: str, max_agents: int,
    running_agents: int = 0, budget_usd_remaining: float | None = None,
) -> NodeObservation:
    """Read Linux host metrics. Missing measurements never advertise capacity."""
    try:
        memory = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, _, value = line.partition(":")
            if key in {"MemTotal", "MemAvailable"}:
                amount, unit = value.split()
                if unit != "kB":
                    raise ValueError("unexpected meminfo unit")
                memory[key] = int(amount) // 1024
        cpus = os.cpu_count()
        if cpus is None:
            raise ValueError("cpu count unavailable")
        load = os.getloadavg()[0]
        total, available = memory["MemTotal"], memory["MemAvailable"]
    except (OSError, AttributeError, KeyError, ValueError) as exc:
        raise RegistryError(f"node:measurements_unavailable: {exc}") from exc
    return NodeObservation(
        node_id=node_id, observed_at=time.time(), cpu_count=cpus, load1=load,
        ram_total_mb=total, ram_free_mb=available, roles=roles, zone=zone,
        max_agents=max_agents, running_agents=running_agents,
        budget_usd_remaining=budget_usd_remaining,
    )


class NodeRegistry:
    """Thread-safe in-memory registry. Heartbeats are idempotent observations."""

    def __init__(self, *, ttl_s: float = DEFAULT_TTL_S) -> None:
        if type(ttl_s) not in (int, float) or isinstance(ttl_s, bool) or not math.isfinite(ttl_s) or not ttl_s > 0:
            raise RegistryError("ttl_s:invalid")
        self._ttl_s = float(ttl_s)
        self._lock = threading.RLock()
        self._nodes: dict[str, NodeObservation] = {}

    @property
    def ttl_s(self) -> float:
        return self._ttl_s

    def heartbeat(self, observation: NodeObservation) -> bool:
        """Record an observation. Returns True if it advanced the node's clock.

        Out-of-order (older ``observed_at``) observations are ignored so a delayed
        heartbeat cannot overwrite fresher measured facts.
        """
        if not isinstance(observation, NodeObservation):
            raise RegistryError("observation:invalid")
        with self._lock:
            current = self._nodes.get(observation.node_id)
            if current is not None and observation.observed_at <= current.observed_at:
                return False
            self._nodes[observation.node_id] = observation
            return True

    # Alias used by callers that think in observation terms.
    observe = heartbeat

    def get(self, node_id: str) -> NodeObservation | None:
        with self._lock:
            return self._nodes.get(node_id)

    def remove(self, node_id: str) -> bool:
        with self._lock:
            return self._nodes.pop(node_id, None) is not None

    def _fresh_at(self, observation: NodeObservation, now: float) -> bool:
        return (type(now) in (int, float) and math.isfinite(now)
                and 0 <= now - observation.observed_at <= self._ttl_s)

    def fresh(self, node_id: str, *, now: float) -> NodeObservation | None:
        """Observation only if it is within the TTL; otherwise None (not capacity)."""
        with self._lock:
            observation = self._nodes.get(node_id)
        if observation is None:
            return None
        return observation if self._fresh_at(observation, now) else None

    def is_stale(self, node_id: str, *, now: float) -> bool:
        with self._lock:
            observation = self._nodes.get(node_id)
        return observation is None or not self._fresh_at(observation, now)

    def fresh_observations(self, *, now: float, roles: Iterable[str] | None = None) -> dict[str, NodeObservation]:
        wanted = None if roles is None else set(roles)
        with self._lock:
            items = list(self._nodes.items())
        result: dict[str, NodeObservation] = {}
        for node_id, observation in items:
            if not self._fresh_at(observation, now):
                continue
            if wanted is not None and not (observation.roles & wanted):
                continue
            result[node_id] = observation
        return result

    def all(self) -> list[NodeObservation]:
        with self._lock:
            return list(self._nodes.values())

    def __len__(self) -> int:
        with self._lock:
            return len(self._nodes)
