"""Local OTel GenAI metadata-only latency waterfall (`0600`, no prompts or secrets).

Pure Python standard library only.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_ALLOWED_KEYS = frozenset({
    "span_id",
    "parent_span_id",
    "name",
    "kind",
    "worker_id",
    "start_ts",
    "end_ts",
    "duration_ms",
    "status",
    "error_type",
})


class OTelLatencyWaterfall:
    """Writes strictly allowlisted GenAI latency spans with `0600` file permissions."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record_span(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        span = {k: raw[k] for k in raw if k in _ALLOWED_KEYS}
        span.setdefault("start_ts", time.time())
        if "end_ts" in span and "start_ts" in span and "duration_ms" not in span:
            span["duration_ms"] = round((float(span["end_ts"]) - float(span["start_ts"])) * 1000.0, 2)
        with self._lock:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, (json.dumps(span, ensure_ascii=False) + "\n").encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
        return span


__all__ = ["OTelLatencyWaterfall"]
