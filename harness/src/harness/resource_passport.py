"""Small local resource observation, without importing the optional node pool.

Free filesystem bytes are not a user-quota receipt. A bounded anonymous temp
write reports its own result; it never claims how much quota remains.
"""

from __future__ import annotations

import errno
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

RESOURCE_TTL_S = 15.0
_MIB = 1024 * 1024


@dataclass(frozen=True)
class ResourceCost:
    profile: str
    ram_mb: int
    cpu_millicores: int

    def __post_init__(self) -> None:
        if not isinstance(self.profile, str) or not self.profile:
            raise ValueError("resource profile must be a non-empty string")
        if type(self.ram_mb) is not int or self.ram_mb < 0:
            raise ValueError("resource ram_mb must be a non-negative integer")
        if type(self.cpu_millicores) is not int or self.cpu_millicores < 0:
            raise ValueError("resource cpu_millicores must be a non-negative integer")


# Conservative admission estimates, not measured workload peaks or guarantees.
RESOURCE_COSTS = {
    "read": ResourceCost("read", 0, 0),
    "process": ResourceCost("process", 256, 250),
    "build": ResourceCost("build", 1024, 1000),
    "browser": ResourceCost("browser", 512, 250),
    "verification": ResourceCost("verification", 256, 250),
    "child": ResourceCost("child", 256, 250),
}
_LIGHT_ACTIONS = frozenset({
    "read", "grep", "search_text", "search_files", "code_map", "write", "edit", "delete",
    "web_search", "web_fetch", "wait_children", "stop_background",
})
_BUILD_PROGRAMS = frozenset({"cargo", "rustc", "make", "gmake", "ninja", "cmake", "meson", "gradle", "gradlew", "mvn", "mvnw"})


def action_resource_cost(action: str, params: dict[str, Any] | None = None) -> ResourceCost:
    if action == "run_background":
        return action_resource_cost(str((params or {}).get("action", "")))
    if action in _LIGHT_ACTIONS:
        return RESOURCE_COSTS["read"]
    if action.startswith("browser_"):
        return RESOURCE_COSTS["browser"]
    if action == "spawn":
        return RESOURCE_COSTS["read" if (params or {}).get("target") == "cloud" else "child"]
    return RESOURCE_COSTS["process"]


def verification_resource_cost(argv: tuple[str, ...]) -> ResourceCost:
    executable = Path(argv[0]).name.lower() if argv else ""
    if (executable in _BUILD_PROGRAMS
            or (executable in {"go", "npm", "pnpm", "yarn", "bun"} and any(arg in {"build", "test", "install", "check"} for arg in argv[1:]))):
        return RESOURCE_COSTS["build"]
    return RESOURCE_COSTS["verification"]


def validate_resource_refusals(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict) or any(
            not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{64}", key) is None
            or not isinstance(reason, str) or not reason for key, reason in raw.items()):
        raise ValueError("invalid resource refusals")
    return dict(raw)


@dataclass(frozen=True)
class ResourcePassport:
    observed_at: float
    cpu_count: int | None
    load1: float | None
    ram_total_bytes: int | None
    ram_available_bytes: int | None
    swap_total_bytes: int | None
    swap_free_bytes: int | None
    project_free_bytes: int | None
    project_free_inodes: int | None
    temp_free_bytes: int | None
    temp_free_inodes: int | None
    temp_write_status: str
    source: str = "local-os"

    def age_s(self, now: float) -> float | None:
        if (type(now) not in (int, float) or type(self.observed_at) not in (int, float)
                or not math.isfinite(now) or not math.isfinite(self.observed_at)
                or now < 0 or self.observed_at < 0):
            return None
        age = now - self.observed_at
        return age if math.isfinite(age) and age >= 0 else None

    def is_fresh(self, now: float, *, ttl_s: float = RESOURCE_TTL_S) -> bool:
        age = self.age_s(now)
        return (type(ttl_s) in (int, float) and math.isfinite(ttl_s) and ttl_s > 0
                and age is not None and age <= ttl_s)

    def launch_blocker(self, now: float) -> str | None:
        if not self.is_fresh(now):
            return "resource_observation_stale"
        if self.temp_write_status == "EDQUOT":
            return "temporary_quota_exceeded"
        if self.temp_write_status == "ENOSPC" or self.temp_free_bytes == 0 or self.temp_free_inodes == 0:
            return "temporary_space_exhausted"
        if self.temp_write_status != "ok":
            return "temporary_write_unavailable"
        if self.project_free_bytes == 0 or self.project_free_inodes == 0:
            return "project_space_exhausted"
        if self.project_free_bytes is None or self.temp_free_bytes is None:
            return "resource_measurement_unavailable"
        return None

    def headroom_blocker(self, cost: ResourceCost, now: float, *, owner_reserve_mb: int = 512) -> str | None:
        if not isinstance(cost, ResourceCost):
            raise ValueError("resource cost must be a ResourceCost")
        if type(owner_reserve_mb) is not int or owner_reserve_mb < 0:
            raise ValueError("owner_reserve_mb must be a non-negative integer")
        if cost.ram_mb == cost.cpu_millicores == 0:
            return None
        blocker = self.launch_blocker(now)
        if blocker is not None:
            return blocker
        available, cpus, load = self.ram_available_bytes, self.cpu_count, self.load1
        if (type(available) is not int or available < 0 or type(cpus) is not int or cpus <= 0
                or type(load) not in (int, float) or not math.isfinite(load) or load < 0):
            return "resource_measurement_unavailable"
        if available < (cost.ram_mb + owner_reserve_mb) * _MIB:
            return "resource_ram_headroom"
        # Keep one quarter of a core for interactive work, even on a one-core host.
        if load + cost.cpu_millicores / 1000 > max(0.0, cpus - 0.25):
            return "resource_cpu_headroom"
        return None

    def to_dict(self, *, now: float) -> dict[str, Any]:
        return {**asdict(self), "age_s": self.age_s(now), "fresh": self.is_fresh(now),
                "launch_blocker": self.launch_blocker(now), "project_write_tested": False}


@dataclass(frozen=True)
class ResourceIssuance:
    slots: int
    limited: bool
    reason: str | None


class ResourceGovernor:
    """Local pending-work issuance, not a reservation or a running-process killer."""

    def __init__(self, *, max_slots: int = 4) -> None:
        if type(max_slots) is not int or max_slots < 1:
            raise ValueError("max_slots must be a positive integer")
        self.max_slots = max_slots
        self._slots = max_slots
        self._limited = False
        self._last_observed: float | None = None
        self._last_now: float | None = None
        self._last_unique_now: float | None = None
        self._healthy_since: float | None = None
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {"schema": 1, "slots": self._slots, "limited": self._limited, "max_slots": self.max_slots}

    def restore(self, state: Any) -> None:
        if (not isinstance(state, dict) or set(state) != {"schema", "slots", "limited", "max_slots"}
                or type(state["schema"]) is not int or state["schema"] != 1
                or type(state["max_slots"]) is not int or state["max_slots"] < 1
                or type(state["slots"]) is not int or not 0 <= state["slots"] <= state["max_slots"]
                or type(state["limited"]) is not bool
                or state["limited"] != (state["slots"] < state["max_slots"])):
            raise ValueError("invalid resource governor checkpoint")
        with self._lock:
            self._limited = state["limited"] or state["max_slots"] != self.max_slots
            # Capacity and a healthy streak are observations, never restored authority.
            self._slots = 0 if self._limited else self.max_slots
            self._last_observed = self._last_now = self._last_unique_now = self._healthy_since = None

    def observe(self, resources: ResourcePassport, now: float) -> ResourceIssuance:
        with self._lock:
            return self._observe(resources, now)

    def _observe(self, resources: ResourcePassport, now: float) -> ResourceIssuance:
        cost = RESOURCE_COSTS["child"]
        blocker = resources.headroom_blocker(cost, now)
        if (blocker is not None or (self._last_now is not None and now < self._last_now)):
            self._slots, self._limited = 0, True
            self._healthy_since = None
            self._last_observed = self._last_now = self._last_unique_now = None
            return ResourceIssuance(0, True, blocker or "resource_clock_regressed")
        duplicate = self._last_observed is not None and resources.observed_at <= self._last_observed
        gap = (self._last_unique_now is not None and now - self._last_unique_now > RESOURCE_TTL_S
               or self._last_observed is not None and resources.observed_at - self._last_observed > RESOURCE_TTL_S)
        self._last_now = now
        if duplicate:
            return ResourceIssuance(self._slots, self._limited, "resource_recovering" if self._limited else None)
        self._last_observed, self._last_unique_now = resources.observed_at, now
        available = resources.ram_available_bytes
        cpu_free = max(0.0, resources.cpu_count - 0.25 - resources.load1)
        cap = min(self.max_slots, max(0, (available // _MIB - 512) // cost.ram_mb),
                  int(cpu_free * 1000 // cost.cpu_millicores))
        if cap < self._slots:
            self._slots, self._limited = cap, True
            self._healthy_since = None
        if not self._limited:
            return ResourceIssuance(self._slots, False, None)
        # A wider exit margin prevents measurements near the admission floor flapping.
        next_slots = self._slots + 1
        stable = (available >= (512 + 256 + next_slots * cost.ram_mb) * _MIB
                  and cpu_free >= next_slots * cost.cpu_millicores / 1000 + 0.25)
        if not stable or gap:
            self._healthy_since = now if stable else None
        elif self._healthy_since is None:
            self._healthy_since = now
        elif now - self._healthy_since >= 5.0:
            self._slots = min(cap, self._slots + 1)
            next_slots = self._slots + 1
            next_stable = (available >= (512 + 256 + next_slots * cost.ram_mb) * _MIB
                           and cpu_free >= next_slots * cost.cpu_millicores / 1000 + 0.25)
            self._healthy_since = now if next_stable else None
            self._limited = self._slots < self.max_slots
        return ResourceIssuance(self._slots, self._limited, "resource_recovering" if self._limited else None)


def _filesystem_space(path: Path) -> tuple[int | None, int | None]:
    # New workspaces may not exist yet. Measure their existing parent, not cwd.
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        fs = os.statvfs(path)
        return fs.f_bavail * fs.f_frsize, fs.f_favail if fs.f_files else None
    except (OSError, AttributeError):
        return None, None


def _memory_bytes() -> dict[str, int]:
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, _, raw = line.partition(":")
            if key in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                amount, unit = raw.split()
                if unit != "kB" or int(amount) < 0:
                    continue
                values[key] = int(amount) * 1024
    except (OSError, ValueError):
        pass
    for total, free in (("MemTotal", "MemAvailable"), ("SwapTotal", "SwapFree")):
        if total not in values or values.get(free, 0) > values[total]:
            values.pop(free, None)
    return values


def _temp_write_status(directory: Path) -> str:
    try:
        with tempfile.TemporaryFile(dir=directory) as stream:
            if stream.write(b"\0") != 1:
                return "unavailable"
            stream.flush()
            os.fsync(stream.fileno())
        return "ok"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, "unavailable")


def measure_resources(workspace: Path | str, *, temp_dir: Path | str | None = None) -> ResourcePassport:
    observed_at = time.time()
    memory = _memory_bytes()
    cpus = os.cpu_count()
    try:
        load = os.getloadavg()[0]
        if not math.isfinite(load) or load < 0:
            load = None
    except (OSError, AttributeError):
        load = None
    project_free, project_inodes = _filesystem_space(Path(workspace))
    try:
        configured = next((os.environ[name] for name in ("TMPDIR", "TEMP", "TMP") if os.environ.get(name)), None)
        if temp_dir is not None:
            directory = Path(temp_dir)
        elif configured is not None:
            directory = Path(configured)
        elif tempfile.tempdir is not None:
            directory = Path(os.fsdecode(tempfile.tempdir))
        elif os.name == "posix":
            directory = Path("/tmp")
        else:
            raise ValueError("temporary directory is not configured")
    except (OSError, ValueError):
        temp_free = temp_inodes = None
        status = "unavailable"
    else:
        temp_free, temp_inodes = _filesystem_space(directory)
        try:
            in_workspace = directory.resolve().is_relative_to(Path(workspace).resolve())
        except (OSError, ValueError):
            status = "unavailable"
        else:
            status = "not_probed_workspace" if in_workspace else _temp_write_status(directory)
    return ResourcePassport(
        observed_at=observed_at, cpu_count=cpus if cpus is not None and cpus > 0 else None,
        load1=load, ram_total_bytes=memory.get("MemTotal"), ram_available_bytes=memory.get("MemAvailable"),
        swap_total_bytes=memory.get("SwapTotal"), swap_free_bytes=memory.get("SwapFree"),
        project_free_bytes=project_free, project_free_inodes=project_inodes,
        temp_free_bytes=temp_free, temp_free_inodes=temp_inodes, temp_write_status=status,
    )
