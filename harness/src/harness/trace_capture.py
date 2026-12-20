"""Metadata-only trace capture (`0600`) for safe VPS/Desktop diagnostics (no prompts/secrets).

Pure Python standard library only.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# Strict allowlist of safe metadata fields — prompts, raw outputs, env, and secrets are NEVER stored.
_ALLOWED_KEYS = frozenset({
    "trace_id",
    "span_id",
    "parent_span_id",
    "kind",
    "name",
    "status",
    "worker_id",
    "duration_ms",
    "exit_code",
    "step_index",
    "ts",
})


def filter_trace_metadata(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only allowlisted non-sensitive metadata fields."""
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if k in _ALLOWED_KEYS and isinstance(v, (str, int, float, bool, type(None))):
            out[k] = v
    out.setdefault("ts", time.time())
    return out


class TraceCapture:
    """Writes metadata-only JSONL trace spans with `0600` permissions."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def record(self, span: Mapping[str, Any]) -> dict[str, Any]:
        clean = filter_trace_metadata(span)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.is_symlink():
            raise ValueError(f"refusing to write trace symlink: {self._path}")
        line = (json.dumps(clean, ensure_ascii=False) + "\n").encode("utf-8")
        flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(str(self._path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, line)
        finally:
            os.close(fd)
        return clean


__all__ = ["TraceCapture", "filter_trace_metadata"]
