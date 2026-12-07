"""Снимок автопилота харнесса: чтение и проверка свежести бэкендом."""
from __future__ import annotations

import json
from pathlib import Path

from swarmdeck.services import harness_autopilot_status


def test_collect_marks_fresh_stale_and_missing(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"generated_at": 1000.0, "deadline": 5000.0}), encoding="utf-8")
    fresh = harness_autopilot_status.collect(path, now=1100.0)
    assert fresh["available"] and not fresh["stale"] and fresh["seconds_to_deadline"] == 3900
    stale = harness_autopilot_status.collect(path, now=2000.0)
    assert stale["stale"] and stale["snapshot_age_s"] == 1000
    missing = harness_autopilot_status.collect(tmp_path / "none.json")
    assert missing["available"] is False and missing["error"]
    path.write_text("[1]", encoding="utf-8")
    assert harness_autopilot_status.collect(path)["available"] is False
    path.write_text("{broken", encoding="utf-8")
    assert harness_autopilot_status.collect(path)["available"] is False
