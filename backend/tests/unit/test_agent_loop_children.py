"""Unit tests for P1-1 child limits in backend loop and harness ChildManager."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

HARNESS_SRC = Path(__file__).resolve().parents[3] / "harness" / "src"
if str(HARNESS_SRC) not in sys.path:
    sys.path.insert(0, str(HARNESS_SRC))

from sqwidix.children import ChildManager, ChildReport  # noqa: E402
from sqwidix.limits import Limits  # noqa: E402
from sqwidix.tools import ToolError  # noqa: E402
from swarmdeck.agents.loop import MAX_CHILDREN, _tools_note  # noqa: E402


def test_backend_prompt_has_5_children_limit():
    assert MAX_CHILDREN == 5
    prompt = _tools_note(["children.spawn"])
    assert "не больше 5 подзадач" in prompt


def test_harness_child_manager_tracks_spawn_attempts_and_old_checkpoint():
    def runner(cid, role, goal, depth, rights, *, limits=None):
        return ChildReport(cid, role, "ok", False, "completed")

    mgr = ChildManager(runner, Limits(max_children=5, max_depth=3), depth=0, parent_rights=frozenset({"read"}))
    for i in range(5):
        mgr.spawn("researcher", f"goal {i}")
    mgr.wait_children()
    # 6th spawn attempt must fail even after wait_children cleared _pending
    with pytest.raises(ToolError, match="лимит порождения"):
        mgr.spawn("researcher", "goal 6")

    # Old checkpoint shape without spawn_attempts still restores cleanly
    old_shape = {"schema_version": 1, "kind": "local", "counter": 2, "queue": [["root.1", "researcher", "g1"]]}
    mgr2 = ChildManager(runner, Limits(max_children=5, max_depth=3), depth=0, parent_rights=frozenset({"read"}))
    mgr2.restore(old_shape)
    assert mgr2._spawn_attempts == 1
