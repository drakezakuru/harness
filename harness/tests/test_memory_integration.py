"""Интеграция persistent memory с циклом агента: скрытый промпт, обучение, self-review."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.config import Config, ConfigError
from sqwidix.loop import run_task
from sqwidix.memory_runtime import MemoryRuntime
from sqwidix.safety import redact


def _runtime(cfg, tmp_path):
    return MemoryRuntime.from_config(cfg, session_dir=Path(cfg.session.dir))


def test_config_memory_is_strict_and_opt_in(tmp_path):
    cfg = make_config(
        tmp_path,
        memory={"enabled": True, "db_path": str(tmp_path / "m.db"), "user_id": "u1",
                "context_chars": 500, "review_every_n_tasks": 3},
    )
    assert cfg.memory.enabled is True
    assert cfg.memory.user_id == "u1" and cfg.memory.context_chars == 500
    assert cfg.memory.review_every_n_tasks == 3
    assert Config().memory.enabled is False
    for bad in ({"unknown": 1}, {"enabled": "yes"}, {"context_chars": 0}, {"user_id": "  "},
                {"review_interval_hours": -1}):
        with pytest.raises(ConfigError):
            make_config(tmp_path, memory=bad)


def test_hidden_prompt_is_injected_every_turn_and_refreshed(tmp_path):
    cfg = make_config(tmp_path, memory={
        "enabled": True, "db_path": str(tmp_path / "memory.sqlite3"), "user_id": "u1",
        "context_chars": 1500, "review_every_n_tasks": 100,
    })
    runtime = _runtime(cfg, tmp_path)
    try:
        runtime.db.add_fact("u1", "Факт: работает офлайн")
        work = Path(cfg.workspace.root)
        work.mkdir(parents=True, exist_ok=True)
        sample = work / "a.txt"
        sample.write_text("ok", encoding="utf-8")
        seen: list[str] = []

        def script(messages: list[dict[str, str]]) -> str:
            seen.append(messages[0]["content"])
            if len(seen) == 1:
                runtime.db.add_fact("u1", "Факт: тестирует SQLite")
                return act("read", path=str(sample))
            return act("finish", summary="готово")

        deps, _ = make_deps(FakeModel(script), FakeBridge(), memory=runtime, approval_mode="smart")
        report = run_task(cfg, deps, "сделай задачу", "s1")
        assert report.stop_reason == "finish"
        assert len(seen) == 2
        assert "<hidden_prompt>" in seen[0] and "Факт: работает офлайн" in seen[0]
        assert "Факт: тестирует SQLite" not in seen[0]
        assert "Факт: тестирует SQLite" in seen[1]
        base = [prompt.split("\n<hidden_prompt>", 1)[0] for prompt in seen]
        assert base[0] == base[1]
        assert "Ты агент с ролью lead." in base[0] and "Режим smart:" in base[0]
        checkpoint = json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))
        assert checkpoint["messages"][0] == {"role": "system", "content": redact(base[0])}
        assert "<hidden_prompt>" not in json.dumps(checkpoint["messages"], ensure_ascii=False)
    finally:
        runtime.close()


def test_complex_task_auto_saves_skill_and_triggers_review(tmp_path):
    cfg = make_config(tmp_path, memory={
        "enabled": True, "db_path": str(tmp_path / "memory.sqlite3"), "user_id": "u1",
        "review_every_n_tasks": 1, "context_chars": 1200,
    })
    runtime = _runtime(cfg, tmp_path)
    try:
        work = Path(cfg.workspace.root)
        work.mkdir(parents=True, exist_ok=True)
        sample = work / "a.txt"
        sample.write_text("ok", encoding="utf-8")
        model = FakeModel(lambda messages: (
            act("read", path=str(sample)) if len(model.calls) < 4 else act("finish", summary="готово: всё проверено")
        ))
        deps, _ = make_deps(model, FakeBridge(), memory=runtime)
        report = run_task(cfg, deps, "проверь три файла и доложи", "s2")
        assert report.stop_reason == "finish" and report.steps == 4
        auto = [s for s in runtime.skills.all() if s.origin == "auto"]
        assert len(auto) == 1 and auto[0].slug.startswith("auto-")
        prompt_file = runtime.review.base_prompt_path
        assert prompt_file.parent == tmp_path and prompt_file.name.endswith(".base-prompt.txt")
        assert prompt_file.exists() and runtime.persona.render() in prompt_file.read_text(encoding="utf-8")
        assert runtime.review.last_review() is not None
        steps = [json.loads(line) for line in (Path(cfg.session.dir) / "s2" / "session.jsonl").read_text(
            encoding="utf-8").splitlines()]
        assert any(s.get("kind") == "memory" and s.get("auto_saved") == auto[0].slug for s in steps)
    finally:
        runtime.close()


def test_memory_disabled_by_default_does_not_touch_system_prompt_or_disk(tmp_path):
    cfg = make_config(tmp_path)
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "быстрая задача", "s3")
    assert report.stop_reason == "finish"
    assert "<hidden_prompt>" not in model.calls[0][0]["content"]
    assert not (tmp_path / "memory.sqlite3").exists()


def test_new_fact_reaches_hidden_prompt_after_review_wrote_base_prompt(tmp_path):
    cfg = make_config(tmp_path, memory={
        "enabled": True, "db_path": str(tmp_path / "memory.sqlite3"), "user_id": "u1",
    })
    runtime = _runtime(cfg, tmp_path)
    try:
        runtime.db.add_fact("u1", "факт: базовый")
        runtime.review.run(force=True, now=1000.0)
        assert runtime.review.base_prompt_path.exists()
        assert not (tmp_path / "base-prompt.txt").exists()
        assert "факт: базовый" in runtime.render("цель")
        runtime.db.add_fact("u1", "факт: новый после review")
        refreshed = runtime.render("цель")
        assert "факт: новый после review" in refreshed
        assert "Актуальные факты" in refreshed
    finally:
        runtime.close()
