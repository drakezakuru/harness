"""Тесты self-review: триггеры, обновление base prompt, promotion и стабильность личности."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from harness.config import ConfigError, parse
from harness.memory import MemoryDB
from harness.self_review import SelfReview
from harness.skills import Skill, SkillBook
from harness.soul import Persona, PersonaError


def _setup(tmp_path, *, interval_hours=1.0, every_n_tasks=20, max_facts=5, clock=None):
    db = MemoryDB(tmp_path / "m.db", clock=clock or (lambda: 1000.0))
    skills = SkillBook(db, budget_chars=300, clock=clock or (lambda: 1000.0))
    persona = Persona()
    review = SelfReview(
        db, "u1", skills, persona, tmp_path / "base-prompt.txt", clock=clock or (lambda: 1000.0),
        interval_hours=interval_hours, every_n_tasks=every_n_tasks, max_facts=max_facts,
    )
    return db, skills, persona, review


def test_due_daily_and_after_long_use(tmp_path):
    now = [1000.0]
    db, _skills, _persona, review = _setup(tmp_path, interval_hours=1.0, every_n_tasks=2, clock=lambda: now[0])
    try:
        assert review.due() is True
        first = review.run(now=1000.0)
        assert first.performed is True and first.prompt_changed is True
        assert review.due(now=1000.0) is False
        assert review.due(now=4601.0) is True
        review.note_task("a")
        review.note_task("a")
        assert review.tasks_since() == 1
        review.note_task("b")
        assert review.tasks_since() == 2 and review.due(now=1000.0) is True
        second = review.run(now=1000.0)
        assert second.performed is True and review.tasks_since() == 0
        skipped = review.run(now=1001.0)
        assert skipped.performed is False and skipped.prompt_changed is False
    finally:
        db.close()


def test_review_updates_base_prompt_prunes_facts_and_is_idempotent(tmp_path):
    now = [1000.0]
    db, _skills, persona, review = _setup(tmp_path, max_facts=3, clock=lambda: now[0])
    try:
        for i in range(1, 6):
            db.add_fact("u1", f"Факт {i}", confidence=i / 10)
        result = review.run(now=1000.0)
        assert result.performed is True and result.facts_kept == 3
        assert len(db.facts("u1")) == 3
        content = (tmp_path / "base-prompt.txt").read_text(encoding="utf-8")
        assert persona.render() in content
        assert "Факт 5" in content and "Факт 1" not in content
        again = review.run(now=1001.0, force=True)
        assert again.performed is True and again.prompt_changed is False
        assert (tmp_path / "base-prompt.txt").read_text(encoding="utf-8") == content
        assert review.last_review() == 1001.0
    finally:
        db.close()


def test_review_promotes_used_auto_skill_and_keeps_persona_stable(tmp_path):
    now = [1000.0]
    db, skills, persona, review = _setup(tmp_path, clock=lambda: now[0])
    try:
        identity = persona.identity()
        skill = skills.add(Skill("auto-rule", "Правило", "Текст правила", origin="auto"))
        skills.note_use(skill.slug, now=1000.0)
        skills.note_use(skill.slug, now=1000.0)
        result = review.run(now=1000.0)
        assert result.skills_promoted == ("auto-rule",)
        assert skills.get("auto-rule").origin == "curated"
        assert persona.identity() == identity
        assert persona.render() in (tmp_path / "base-prompt.txt").read_text(encoding="utf-8")
        second = review.run(now=1001.0, force=True)
        assert second.skills_promoted == ()
    finally:
        db.close()


def test_persona_from_file_is_stable_and_validated(tmp_path):
    path = tmp_path / "persona.txt"
    path.write_text(
        "name: Sqwid\nrole: хранитель процедурной памяти\nversion: 2.0\n"
        "values:\n- проверять факты\n- не выдумывать\n"
        "boundaries:\n- не логировать секреты\n",
        encoding="utf-8",
    )
    persona = Persona.from_file(path)
    assert persona.name == "Sqwid" and persona.version == "2.0"
    assert persona.render() == Persona.from_file(path).render()
    assert "хранитель процедурной памяти" in persona.render()
    path.write_text("name: X\nunknown: 1\n", encoding="utf-8")
    with pytest.raises(PersonaError):
        Persona.from_file(path)


def test_review_is_serialized_across_connections(tmp_path):
    db1, skills, _, review1 = _setup(tmp_path)
    db2, _, _, review2 = _setup(tmp_path)
    try:
        skill = skills.add(Skill("auto-rule", "Rule", "Procedure", origin="auto"))
        skills.note_use(skill.slug)
        skills.note_use(skill.slug)
        barrier = Barrier(2, timeout=5)

        def review_task(review, digest):
            barrier.wait()
            assert review.note_task(digest)
            barrier.wait()
            return review.run()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(review_task, review1, "first")
            second = pool.submit(review_task, review2, "second")
            results = [first.result(timeout=10), second.result(timeout=10)]
        assert sum(result.performed for result in results) == 1
        assert [result.skills_promoted for result in results if result.performed] == [("auto-rule",)]
        assert review1.tasks_since() == 0
        assert review2.last_review() == 1000.0
    finally:
        db2.close()
        db1.close()


def test_failed_prompt_write_rolls_back_review_changes(tmp_path):
    db, skills, _, review = _setup(tmp_path, max_facts=1)
    try:
        db.add_fact("u1", "Fact one")
        db.add_fact("u1", "Fact two")
        skill = skills.add(Skill("auto-rule", "Rule", "Procedure", origin="auto"))
        skills.note_use(skill.slug)
        skills.note_use(skill.slug)
        review.base_prompt_path.mkdir()
        with pytest.raises(IsADirectoryError):
            review.run()
        assert len(db.facts("u1")) == 2
        assert skills.get(skill.slug).origin == "auto"
        assert review.due()
        review.base_prompt_path.rmdir()
        assert review.run().skills_promoted == (skill.slug,)
        assert len(db.facts("u1")) == 1
    finally:
        db.close()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 1e308])
def test_config_rejects_nonfinite_review_interval(value):
    with pytest.raises(ConfigError, match=r"\[memory\]\.review_interval_hours"):
        parse({"memory": {"review_interval_hours": value}})


def test_weekly_review_interval(tmp_path):
    cfg = parse({"memory": {"review_interval_hours": 168}})
    db, _, _, review = _setup(tmp_path, interval_hours=cfg.memory.review_interval_hours)
    try:
        assert review.run(now=1000).performed
        assert not review.run(now=1000 + 7 * 86400 - 1).performed
        assert review.run(now=1000 + 7 * 86400).performed
    finally:
        db.close()
