from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from harness.config import Config
from harness.skills_kb import PromptTiers, attach_skills
from harness.tool_registry import ToolRegistry


def test_prompt_tiers_and_attach_skills_preserves_stable_prefix(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "async-debug"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Async Debug\nПроверь пул соединений.\n", encoding="utf-8")
    (tmp_path / "skills" / "skills-index.json").write_text(
        '{"version": 1, "skills": [{"name": "async-debug", "description": "debug async pool", "tags": ["async", "pool"], "path": "async-debug", "visibility": "public"}]}',
        encoding="utf-8",
    )

    tiers = PromptTiers(stable="STABLE_IDENTITY_AND_RULES", context="PROJECT_CTX", volatile="TIME_NOW")
    assert tiers.render().startswith("STABLE_IDENTITY_AND_RULES")
    assert tiers.stable_prefix_bytes() == b"STABLE_IDENTITY_AND_RULES"

    cfg = Config(skills=SimpleNamespace(  # type: ignore[arg-type]
        enabled=True, root=str(tmp_path / "skills"), manifest_path=None, context_budget_tokens=500, max_skills=3,
    ))
    base_messages = [
        {"role": "system", "content": tiers.stable},
        {"role": "user", "content": "debug async pool"},
    ]
    out = attach_skills(base_messages, cfg, "debug async pool")
    # Стабильный префикс messages[0] остаётся байтово-идентичным!
    assert out[0] == base_messages[0]
    assert out[1]["role"] == "system"
    assert "async-debug" in out[1]["content"]
    assert out[2] == base_messages[1]


def test_tool_registry_check_fn_gating_and_grace_window() -> None:
    now = [100.0]
    reg = ToolRegistry(clock=lambda: now[0])
    healthy = [True]

    reg.register(
        "probe_tool",
        toolset="custom",
        description="Test tool",
        check_fn=lambda: healthy[0],
    )
    assert reg.is_available("probe_tool") is True
    assert [d["function"]["name"] for d in reg.get_definitions()] == ["probe_tool"]

    # Транзиентный сбой в пределах 60s grace window не отключает тул сразу
    healthy[0] = False
    now[0] = 140.0  # TTL (30s) истёк, но < 60s grace от t=100
    assert reg.is_available("probe_tool") is True

    # После 60s grace window тул отключается
    now[0] = 170.0
    assert reg.is_available("probe_tool") is False
    assert reg.get_definitions() == []
