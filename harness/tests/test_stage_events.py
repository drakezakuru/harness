from __future__ import annotations

import json
from pathlib import Path

from harness.config import ArtifactsConfig, Config, ModelConfig, SessionConfig, WorkspaceConfig
from harness.limits import Limits
from harness.loop import Deps, resume_task, run_task
from harness.model import ModelReply
from harness.stages import StageTracker


def test_stage_tracker_emits_and_roundtrips_checkpoint_v3(tmp_path: Path) -> None:
    emitted: list[tuple[str, dict]] = []
    tracker = StageTracker(emitter=lambda name, p: emitted.append((name, p)))
    s1 = tracker.stage_start("inspect", "Inspect codebase", total=2)
    assert s1.index == 1 and s1.total == 2
    tracker.stage_finish("inspect", status="done", summary="Checked modules")
    tracker.stage_start("verify", "Run pytest", total=2)

    assert emitted[0][0] == "stage.started" and emitted[0][1]["stage_id"] == "inspect"
    assert emitted[1][0] == "stage.finished" and emitted[1][1]["status"] == "done"
    assert emitted[2][0] == "stage.started" and emitted[2][1]["index"] == 2

    active, all_stages = tracker.snapshot()
    restored = StageTracker()
    restored.restore(active, all_stages)
    assert restored.active_stage is not None and restored.active_stage.id == "verify"
    assert [s["status"] for s in restored.snapshot()[1]] == ["done", "running"]


def test_loop_stage_actions_persist_and_survive_v3_resume(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sdir = tmp_path / "sess"
    cfg = Config(
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=10),
        artifacts=ArtifactsConfig(ttl_days=1),
    )

    events: list[tuple[str, dict]] = []
    scripts = [
        ModelReply(text='{"action": "stage_start", "params": {"stage_id": "s1", "title": "Analyze", "total": 2}}', input_tokens=5, output_tokens=5),
        ModelReply(text='{"action": "stage_finish", "params": {"stage_id": "s1", "status": "done", "summary": "ok"}}', input_tokens=5, output_tokens=5),
        ModelReply(text='{"action": "finish", "params": {"summary": "all done"}}', input_tokens=5, output_tokens=5),
    ]

    class _M:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            return scripts.pop(0)

    rep = run_task(
        cfg,
        Deps(model=_M(), approval_mode="careful", stage_emitter=lambda ev, p: events.append((ev, p))),
        "staged run",
        "s-stg",
    )
    assert rep.stop_reason == "finish"
    assert [e[0] for e in events] == ["stage.started", "stage.finished"]
    cp = json.loads((sdir / "s-stg" / "checkpoint.json").read_text(encoding="utf-8"))
    assert cp["version"] == 3
    assert cp["stages"][0]["status"] == "done"

    # Re-open non-finished v3 checkpoint with stage state and resume cleanly
    cp["finished"] = False
    (sdir / "s-stg" / "checkpoint.json").write_text(json.dumps(cp), encoding="utf-8")
    res_events: list[tuple[str, dict]] = []

    class _FinishM:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            return ModelReply(text='{"action": "stage_start", "params": {"stage_id": "s2", "title": "Verify", "total": 2}}', input_tokens=5, output_tokens=5)

    # Run two steps on resume: stage_start then finish
    res_scripts = [
        ModelReply(text='{"action": "stage_start", "params": {"stage_id": "s2", "title": "Verify", "total": 2}}', input_tokens=5, output_tokens=5),
        ModelReply(text='{"action": "finish", "params": {"summary": "resumed ok"}}', input_tokens=5, output_tokens=5),
    ]
    _FinishM.complete = lambda self, msgs: res_scripts.pop(0)  # type: ignore[method-assign]
    r2 = resume_task(
        cfg,
        Deps(model=_FinishM(), approval_mode="careful", stage_emitter=lambda ev, p: res_events.append((ev, p))),
        "s-stg",
    )
    assert r2.stop_reason == "finish"
    assert res_events[0][0] == "stage.started" and res_events[0][1]["index"] == 2
