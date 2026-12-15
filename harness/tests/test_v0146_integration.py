"""0.1.4.6 integration seams between zones (D1)."""

from __future__ import annotations

import json
from pathlib import Path

from sqwidix.cycle_protocol import validate_event

FIXTURE = Path(__file__).parent / "fixtures" / "child-events.ndjson"


def _frame(event: str) -> dict:
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        raw = json.loads(line)
        if raw["event"] == event:
            return raw
    raise AssertionError(event)


def test_background_child_events_with_task_id_pass_the_schema():
    started = {**_frame("child.started"), "task_id": "task-1", "background": True}
    finished = {**_frame("child.finished"), "task_id": "task-1"}
    assert validate_event(started)["task_id"] == "task-1"
    assert validate_event(finished)["task_id"] == "task-1"


def test_child_stream_events_count_as_sidecar_progress():
    source = (Path(__file__).parents[2] / "harness-remote" / "src" / "harness_remote" / "sidecar.py").read_text(
        encoding="utf-8")
    progress = source[source.index("record_progress") - 400: source.index("record_progress")]
    for name in ("child_spawned", "child_step", "child_finished"):
        assert f'"{name}"' in progress
