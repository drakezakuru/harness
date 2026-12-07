"""Tests verifying UI fake-core & reviewer read-only flows never mutate workspace files (`Phase 0.5`)."""

from __future__ import annotations

from sqwidix.reviewer import ReviewerSession
from sqwidix.safety import READ_ONLY_TOOLS, map_ui_permission


def test_fake_core_and_read_only_reviewer_make_no_workspace_writes(tmp_path):
    target = tmp_path / "tracked.py"
    target.write_text("x = 1\n", encoding="utf-8")

    # Verify read_only tool surface never includes write or spawn
    approval, floor = map_ui_permission("read_only")
    assert approval == "careful"
    assert floor == READ_ONLY_TOOLS
    assert "write" not in floor and "spawn" not in floor

    def model(*, messages, allowed_tools, read_only):
        assert read_only is True
        return {"verdict": "needs-info", "summary": "Simulated fake-core check", "findings": []}

    session = ReviewerSession(workspace=tmp_path, model=model)
    res = session.run(goal="Inspect tracked.py", changed_files=["tracked.py"])
    assert res.verdict == "needs-info"
    assert target.read_text(encoding="utf-8") == "x = 1\n"
    assert [p.name for p in tmp_path.iterdir()] == ["tracked.py"]
