"""Small local resource observation, without importing the optional node pool.

Free filesystem bytes are not a user-quota receipt. A bounded anonymous temp
write reports its own result; it never claims how much quota remains.
"""

from __future__ import annotations

import errno
import math
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

RESOURCE_TTL_S = 15.0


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

    def to_dict(self, *, now: float) -> dict[str, Any]:
        return {**asdict(self), "age_s": self.age_s(now), "fresh": self.is_fresh(now),
                "launch_blocker": self.launch_blocker(now), "project_write_tested": False}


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
