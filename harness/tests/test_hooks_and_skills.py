from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sqwidix.hooks import HookEngine, HookResult
from sqwidix.memory_runtime import MemoryRuntime
from sqwidix.skills_marketplace import install_marketplace_skill, resolve_target_roots


def test_hook_engine_four_events_and_zaebal_trigger() -> None:
    engine = HookEngine(install_zaebal=True)

    # 1. UserPromptSubmit -> Z.A.E.B.A.L срабатывает на признаки зацикливания
    ups = engine.dispatch("UserPromptSubmit", {"prompt": "опять та же ошибка, мы ходим по кругу"})
    assert ups.allow is True
    assert "Z.A.E.B.A.L SELF-AUDIT TRIGGERED" in ups.additional_context

    # 2. PreToolUse -> блок и модификация параметров
    engine.register(
        "PreToolUse",
        "block-rm",
        matcher="write",
        handler=lambda p: HookResult(allow=False, decision="deny", reason="write blocked by policy")
        if p["tool_input"].get("path") == "secret.txt"
        else HookResult(allow=True),
    )
    denied = engine.dispatch("PreToolUse", {"tool_name": "write", "tool_input": {"path": "secret.txt"}})
    assert denied.allow is False and denied.decision == "deny"

    allowed = engine.dispatch("PreToolUse", {"tool_name": "write", "tool_input": {"path": "ok.txt"}})
    assert allowed.allow is True

    # 3. PostToolUse -> additionalContext
    engine.register(
        "PostToolUse",
        "post-note",
        matcher="read",
        handler=lambda p: {"hookSpecificOutput": {"additionalContext": "checked read"}},
    )
    post = engine.dispatch("PostToolUse", {"tool_name": "read", "tool_input": {}, "tool_response": "ok"})
    assert "checked read" in post.additional_context

    # 4. Stop -> принудительное продолжение с капом 8
    engine.register("Stop", "force-verify", handler=lambda p: {"decision": "block", "reason": "run tests first"})
    for _ in range(8):
        st = engine.dispatch("Stop", {"stop_hook_active": True})
        assert st.allow is False
    # 9-й вызов пробивает cap
    st_cap = engine.dispatch("Stop", {"stop_hook_active": True})
    assert st_cap.allow is True


def test_cross_harness_targets_and_sync_skills_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    roots = dict(resolve_target_roots("all", home=fake_home))
    assert set(roots) == {"harness", "claude", "codex", "antigravity", "hermes"}
    assert roots["claude"] == (fake_home / ".claude" / "skills").resolve()
    assert roots["codex"] == (fake_home / ".codex" / "skills").resolve()
    assert roots["antigravity"] == (fake_home / ".gemini" / "antigravity" / "skills").resolve()

    # Мокаем _fetch_bytes для оффлайн-теста --target all
    skill_md = b"---\nname: demo-skill\ndescription: Demo skill\n---\n# Demo\n"
    import hashlib as _hl
    index_json = json.dumps({
        "version": 1,
        "skills": [{"name": "demo-skill", "description": "Demo", "tags": ["demo"], "path": "demo-skill", "sha256": _hl.sha256(skill_md).hexdigest()}],
    }).encode("utf-8")

    def fake_fetch(url: str, *, max_bytes: int, timeout: float = 10.0) -> bytes:
        return index_json if url.endswith("skills-index.json") else skill_md

    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", fake_fetch)
    res = install_marketplace_skill(
        "demo-skill",
        registry_url="https://example.com/skills/skills-index.json",
        target="all",
        home=fake_home,
    )
    assert len(res.installed_paths) == 5
    for p in res.installed_paths:
        assert p.exists() and "Demo skill" in p.read_text(encoding="utf-8")

    # Проверяем scripts/sync-skills-index.py на временной копии репо
    repo_copy = tmp_path / "repo"
    (repo_copy / "skills" / "alpha").mkdir(parents=True)
    (repo_copy / "skills" / "alpha" / "SKILL.md").write_bytes(skill_md)
    script = Path(__file__).resolve().parents[2] / "scripts" / "sync-skills-index.py"
    proc = subprocess.run([sys.executable, str(script), "--root", str(repo_copy)], capture_output=True, text=True, check=True)
    assert '"skills": 1' in proc.stdout
    idx = json.loads((repo_copy / "skills" / "skills-index.json").read_text(encoding="utf-8"))
    assert idx["skills"][0]["sha256"]


def test_quote_verified_memory_rejects_unquoted_or_ungrounded_facts(tmp_path: Path) -> None:
    rt = MemoryRuntime(db_path=tmp_path / "mem.sqlite")
    try:
        with pytest.raises(ValueError, match="source_ref"):
            rt.save_verified_fact("Проект использует Python 3.12", quote="Проект использует Python 3.12", source_ref="")
        with pytest.raises(ValueError, match="цитата"):
            rt.save_verified_fact("Короткая", quote="мало", source_ref="user:1")
        with pytest.raises(ValueError, match="источнике"):
            rt.save_verified_fact(
                "База данных — Postgres",
                quote="используется Postgres 16",
                source_ref="user:1",
                sources=["мы используем SQLite в локальном режиме"],
            )
        fact = rt.save_verified_fact(
            "Локальный режим использует SQLite",
            quote="используем SQLite в локальном режиме",
            source_ref="user:1",
            sources=["мы используем SQLite в локальном режиме"],
        )
        assert fact.text == "Локальный режим использует SQLite"
    finally:
        rt.close()
