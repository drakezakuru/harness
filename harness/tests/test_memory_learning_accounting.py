"""Учёт реально новых фактов: повторное наблюдение не должно засчитывать старое как новое."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from harness.loop import run_task
from harness.memory import MemoryDB, MemorySkill
from harness.memory_runtime import MemoryRuntime


def test_observe_marks_only_genuinely_new_facts(tmp_path):
    with MemoryDB(tmp_path / "m.db", clock=lambda: 1000.0) as db:
        skill = MemorySkill(db, "u1")
        first = skill.observe("Я предпочитаю SQL", "итог")
        second = skill.observe("Я предпочитаю SQL", "итог")
        assert [fact.text for fact in first.facts] == [fact.text for fact in first.new_facts]
        assert [fact.id for fact in second.facts] == [fact.id for fact in first.facts]
        assert all(not fact.new for fact in second.facts)
        assert second.new_facts == ()
        assert len(db.facts("u1")) == 1


def test_record_outcome_counts_new_facts_only(tmp_path):
    runtime = MemoryRuntime(
        db_path=tmp_path / "m.db", user_id="u1", context_chars=1500, review_every_n_tasks=1000,
    )
    try:
        goal = "Я предпочитаю SQL"
        first = runtime.record_outcome(goal, "готово: проверено", steps=3)
        second = runtime.record_outcome(goal, "готово: проверено", steps=3)
        assert first.facts_added == 1
        assert second.facts_added == 0
        assert len(runtime.db.facts("u1")) == 1
    finally:
        runtime.close()


def test_session_journal_reports_zero_new_facts_on_repeat(tmp_path):
    cfg = make_config(tmp_path, memory={
        "enabled": True, "db_path": str(tmp_path / "memory.sqlite3"), "user_id": "u1",
        "context_chars": 1500, "review_every_n_tasks": 1000,
    })
    runtime = MemoryRuntime.from_config(cfg, session_dir=Path(cfg.session.dir))
    try:
        model = FakeModel(lambda messages: act("finish", summary="готово"))
        deps, _ = make_deps(model, FakeBridge(), memory=runtime)
        goal = "Я предпочитаю SQL"
        assert run_task(cfg, deps, goal, "s1").stop_reason == "finish"
        assert run_task(cfg, deps, goal, "s2").stop_reason == "finish"
        steps = [json.loads(line) for line in (Path(cfg.session.dir) / "s2" / "session.jsonl").read_text(
            encoding="utf-8").splitlines()]
        recorded = [step["facts_added"] for step in steps if step.get("kind") == "memory"]
        assert recorded == [0], recorded
        assert len(runtime.db.facts("u1")) == 1
    finally:
        runtime.close()


def test_record_outcome_counts_changed_profile_fields_only(tmp_path):
    runtime = MemoryRuntime(db_path=tmp_path / "memory.db")
    try:
        assert runtime.record_outcome("Profile: color=orchid.", "done").profile_updated == 1
        assert runtime.record_outcome("Profile: color=orchid.", "done again").profile_updated == 0
        assert runtime.record_outcome("Profile: color=red.", "done").profile_updated == 1
        assert runtime.db.profile("default") == {"color": "red"}
    finally:
        runtime.close()
