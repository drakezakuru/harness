"""Orphaned process group reaper and finish-marker recorder (log permissions `0600`).

Protects 14 GiB RAM hosts by ensuring background worker process groups are cleanly
terminated on exit/crash and recording a durable finish marker. Pure Python stdlib only.
"""

from __future__ import annotations

import json
import os
import signal
import time
from pathlib import Path
from typing import Any


def _write_0600(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"refusing to write through symlink: {path}")
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def _append_log_0600(log_path: Path, entry: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.is_symlink():
        raise ValueError(f"refusing to append through symlink: {log_path}")
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
    flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(log_path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, line)
    finally:
        os.close(fd)


def write_finish_marker(marker_path: Path | str, *, worker_id: str, exit_code: int, pgid: int | None = None) -> Path:
    """Persist a `0600` finish marker proving a worker group completed cleanly."""
    dest = Path(marker_path)
    payload = {
        "worker_id": worker_id,
        "exit_code": int(exit_code),
        "pgid": pgid,
        "finished_at": time.time(),
    }
    _write_0600(dest, (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    return dest


def reap_process_group(
    pgid: int,
    *,
    worker_id: str = "",
    marker_path: Path | str | None = None,
    log_path: Path | str | None = None,
    sig: int = signal.SIGTERM,
) -> dict[str, Any]:
    """Send *sig* to process group *pgid* if alive and no finish marker exists."""
    result: dict[str, Any] = {
        "pgid": pgid,
        "worker_id": worker_id,
        "action": "noop",
        "ts": time.time(),
    }
    if marker_path is not None and Path(marker_path).exists():
        result["action"] = "skipped_finished"
    elif pgid <= 1 or pgid == os.getpgrp():
        result["action"] = "refused_self_or_init"
    else:
        try:
            os.killpg(pgid, sig)
            result["action"] = f"signaled_{sig}"
        except ProcessLookupError:
            result["action"] = "already_exited"
        except PermissionError:
            result["action"] = "permission_denied"
    if log_path is not None:
        _append_log_0600(Path(log_path), result)
    return result


__all__ = ["reap_process_group", "write_finish_marker"]
