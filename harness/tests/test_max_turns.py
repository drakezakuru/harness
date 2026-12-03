"""Tests for `max_turns` / `Limits.steps` mapping (`ROLE-10`)."""

from __future__ import annotations

from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from harness.limits import parse_physical_limits
from harness.loop import run_task


def test_parse_physical_limits_accepts_steps_and_enforces_partial_finish(tmp_path: Path) -> None:
    lim = parse_physical_limits({"steps": 2, "tokens": 1000})
    assert lim.steps == 2 and lim.tokens == 1000

    cfg = make_config(tmp_path, limits={"steps": 2})
    model = FakeModel([
        act("wait_children"),
        act("wait_children"),
        act("finish", summary="reached turn limit"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    rep = run_task(cfg, deps, "work", "s1")
    assert rep.stop_reason == "steps"
    assert rep.partial is True
    assert rep.exit_code == 1
    assert rep.steps == 3
