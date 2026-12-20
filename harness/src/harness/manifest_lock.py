"""Process-owned manifest locking (`fcntl.flock`) for parallel swarm report writes.

Prevents lost updates when multiple swarm workers write to a shared manifest concurrently.
Pure Python standard library only.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


@contextmanager
def locked_manifest(path: Path | str, *, timeout_s: float = 10.0) -> Iterator[Path]:
    """Acquire an exclusive process-owned flock beside *path* with bounded wait."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f".{target.name}.lock")
    if lock_path.is_symlink():
        raise ValueError(f"refusing to lock symlink: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    deadline = time.monotonic() + max(0.1, timeout_s)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"manifest lock timed out for {target}")
                time.sleep(0.02)
        yield target
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def update_manifest_atomic(
    path: Path | str,
    updater: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Read, transform, and atomically rewrite JSON manifest (`0600`) under exclusive flock."""
    with locked_manifest(path, timeout_s=timeout_s) as target:
        current: dict[str, Any] = {}
        if target.exists() and not target.is_symlink():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current = loaded
            except (OSError, json.JSONDecodeError):
                current = {}
        updated = updater(current)
        tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{time.time_ns()}")
        encoded = (json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        wflags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(str(tmp), wflags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)
        return updated


__all__ = ["locked_manifest", "update_manifest_atomic"]
