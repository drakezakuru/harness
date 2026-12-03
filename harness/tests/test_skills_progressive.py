"""Tests for `SkillsProgressiveIndex` and `skill_view` (`EXT-01`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from harness.loop import run_task
from harness.skills_progressive import MAX_INDEX_BYTES, SkillsProgressiveIndex


def test_progressive_index_budget_containment_and_skill_view_cache(tmp_path: Path) -> None:
    roots = tmp_path / "skills"
    (roots / "alpha").mkdir(parents=True)
    (roots / "alpha" / "SKILL.md").write_text("# Alpha Skill\n\nSecret: sk-12345678901234567890\n", encoding="utf-8")

    # Outside symlink must be skipped during scan
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside secret\n", encoding="utf-8")
    (roots / "linked").mkdir()
    (roots / "linked" / "SKILL.md").symlink_to(outside)

    idx = SkillsProgressiveIndex([roots])
    assert idx.names() == ["alpha"]
    rendered = idx.render_index()
    assert len(rendered.encode("utf-8")) <= MAX_INDEX_BYTES
    assert "<untrusted_content" in rendered and "alpha" in rendered

    first = idx.view("alpha")
    second = idx.view("alpha")
    assert first == second
    assert "<untrusted_content" in first
    assert "sk-1234" not in first

    with pytest.raises(ValueError):
        idx.view("../outside")
    with pytest.raises(ValueError):
        idx.view("linked")

    # End-to-end loop skill_view execution
    cfg = make_config(tmp_path)
    model = FakeModel([act("skill_view", name="alpha"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), skills_index=idx)
    rep = run_task(cfg, deps, "use alpha skill", "s1", role="coder")
    assert rep.stop_reason == "finish"
    assert any("Alpha Skill" in m["content"] and "<untrusted_content" in m["content"] for m in model.calls[1])
