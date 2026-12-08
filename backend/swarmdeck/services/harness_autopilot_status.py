"""Чтение снимка состояния автопилота харнесса для панели."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any

STATUS_FILE = Path(os.environ.get("SWARMDECK_HARNESS_AUTOPILOT_FILE", "/srv/swarmdeck/data/harness-autopilot.json"))
STALE_AFTER_SECONDS = 300
MAX_BYTES = 2 * 1024 * 1024


def _read(path: Path) -> dict[str, Any]:
    with path.open("rb") as source:
        raw = source.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("snapshot too large")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("snapshot must be an object")
    return data


def _seconds_between(left: object, right: object) -> int | None:
    if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
        return None
    if isinstance(left, bool) or isinstance(right, bool):
        return None
    try:
        delta = left - right
        return int(delta) if math.isfinite(delta) else None
    except OverflowError:
        return None


def collect(path: Path | None = None, now: float | None = None) -> dict[str, Any]:
    target = path or STATUS_FILE
    current = time.time() if now is None else now
    try:
        data = _read(target)
    except FileNotFoundError:
        return {"available": False, "error": "снимок автопилота харнесса не найден"}
    except OSError:
        return {"available": False, "error": "снимок автопилота харнесса недоступен"}
    except ValueError:
        return {"available": False, "error": "снимок автопилота харнесса повреждён"}
    age = _seconds_between(current, data.get("generated_at"))
    data["available"] = True
    data["snapshot_age_s"] = max(0, age) if age is not None else None
    data["stale"] = age is None or age > STALE_AFTER_SECONDS
    data["seconds_to_deadline"] = _seconds_between(data.get("deadline"), current)
    return data
