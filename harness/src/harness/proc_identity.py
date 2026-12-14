# SPDX-License-Identifier: MIT
"""Process identity helpers for PID-reuse-safe lock and lease ownership (H08-S02-04).

On Linux, reads field 22 (``starttime``) from ``/proc/<pid>/stat``, parsing
safely after the last ``)`` in the ``comm`` field so executable names containing
spaces or parentheses cannot corrupt field alignment. Gracefully returns
``None`` on non-Linux systems or when ``/proc`` is unavailable.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_DEFAULT_PROC_ROOT = Path("/proc")
# In /proc/<pid>/stat:
#   field 1 = pid
#   field 2 = (comm)
#   field 3 = state  -> index 0 after the final ')'
#   field 22 = starttime -> index 19 after the final ')'
_STARTTIME_TAIL_INDEX = 22 - 3


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    """Process identifier paired with kernel boot-relative start ticks."""

    pid: int
    owner_started_at: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "owner_started_at": self.owner_started_at,
        }


def parse_proc_stat_starttime(raw: str) -> int | None:
    """Extract field 22 (``starttime``) from a ``/proc/<pid>/stat`` string."""
    if not isinstance(raw, str) or not raw:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    tail = raw[rparen + 1 :].strip().split()
    if len(tail) <= _STARTTIME_TAIL_INDEX:
        return None
    try:
        value = int(tail[_STARTTIME_TAIL_INDEX])
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def read_process_started_at(
    pid: int,
    *,
    proc_root: Path | str = _DEFAULT_PROC_ROOT,
) -> int | None:
    """Read ``owner_started_at`` (field 22 of ``/proc/<pid>/stat``) or ``None``."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    root = Path(proc_root)
    if root == _DEFAULT_PROC_ROOT and not sys.platform.startswith("linux"):
        return None
    stat_path = root / str(pid) / "stat"
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_proc_stat_starttime(raw)


def current_process_identity(*, proc_root: Path | str = _DEFAULT_PROC_ROOT) -> ProcessIdentity:
    """Return ``ProcessIdentity`` for the current process."""
    pid = os.getpid()
    return ProcessIdentity(
        pid=pid,
        owner_started_at=read_process_started_at(pid, proc_root=proc_root),
    )


def is_pid_alive(pid: int) -> bool:
    """Return ``True`` if ``pid`` currently exists in the OS process table."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def is_same_process_alive(
    pid: int | None,
    owner_started_at: int | None,
    *,
    proc_root: Path | str = _DEFAULT_PROC_ROOT,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> bool:
    """Return ``True`` only if ``pid`` is alive and still the same process instance.

    When ``owner_started_at`` is recorded and ``/proc/<pid>/stat`` is readable,
    a mismatched ``starttime`` proves PID reuse and returns ``False`` so the
    orphaned lock/lease can be safely reclaimed.
    """
    if pid is None or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    check_alive = pid_alive_fn if pid_alive_fn is not None else is_pid_alive
    if not check_alive(pid):
        return False
    if owner_started_at is not None:
        current_started = read_process_started_at(pid, proc_root=proc_root)
        if current_started is not None and current_started != owner_started_at:
            return False
    return True


def is_pid_reused(
    pid: int | None,
    owner_started_at: int | None,
    *,
    proc_root: Path | str = _DEFAULT_PROC_ROOT,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> bool:
    """Return ``True`` when ``pid`` is alive but belongs to a newer/different process."""
    if (
        pid is None
        or isinstance(pid, bool)
        or not isinstance(pid, int)
        or pid <= 0
        or owner_started_at is None
    ):
        return False
    check_alive = pid_alive_fn if pid_alive_fn is not None else is_pid_alive
    if not check_alive(pid):
        return False
    current_started = read_process_started_at(pid, proc_root=proc_root)
    return current_started is not None and current_started != owner_started_at


__all__ = [
    "ProcessIdentity",
    "current_process_identity",
    "is_pid_alive",
    "is_pid_reused",
    "is_same_process_alive",
    "parse_proc_stat_starttime",
    "read_process_started_at",
]
