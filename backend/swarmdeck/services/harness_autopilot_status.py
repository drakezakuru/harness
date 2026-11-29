"""Состояние автопилота харнесса для панели.

Сам автопилот живёт в закрытом каталоге root; бэкенд читает только снимок, который пишет
`deploy/harness-autopilot-status` по таймеру. Модуль ничего не пишет.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

STATUS_FILE = Path(os.environ.get("SWARMDECK_HARNESS_AUTOPILOT_FILE", "/srv/swarmdeck/data/harness-autopilot.json"))
STALE_AFTER_SECONDS = 300
MAX_BYTES = 2 * 1024 * 1024


def _read(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def collect(path: Path | None = None, now: float | None = None) -> dict[str, Any]:
    target = path or STATUS_FILE
    current = time.time() if now is None else now
    data = _read(target)
    if data is None:
        return {"available": False, "error": "снимок автопилота харнесса не найден или повреждён"}
    generated = data.get("generated_at")
    age = int(current - generated) if isinstance(generated, (int, float)) else None
    deadline = data.get("deadline")
    data["available"] = True
    data["snapshot_age_s"] = age
    data["stale"] = age is None or age > STALE_AFTER_SECONDS
    data["seconds_to_deadline"] = int(deadline - current) if isinstance(deadline, (int, float)) else None
    return data
