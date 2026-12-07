"""Тесты persistent memory: SQLite, профиль, факты и обучение из взаимодействий."""

from __future__ import annotations

import pytest

from sqwidix.memory import (
    MemoryDB,
    MemoryError,
    MemorySkill,
    extract_facts,
    extract_profile,
    normalize,
)


def _clock(start: float = 1000.0):
    value = [start]

    def tick() -> float:
        value[0] += 1.0
        return value[0]

    return tick


def test_profile_and_facts_persist_and_are_isolated_per_user(tmp_path):
    path = tmp_path / "memory.sqlite3"
    with MemoryDB(path, clock=_clock()) as db:
        db.set_profile("u1", "role", "backend")
        db.set_profile("u2", "role", "researcher")
        db.add_fact("u1", "Предпочитает SQL", source="interaction")
        db.add_fact("u2", "Предпочитает Python", source="interaction")
    with MemoryDB(path, clock=_clock()) as db:
        assert db.profile("u1") == {"role": "backend"}
        assert db.profile("u2") == {"role": "researcher"}
        assert [f.text for f in db.facts("u1")] == ["Предпочитает SQL"]
        assert [f.text for f in db.facts("u2")] == ["Предпочитает Python"]
        assert db.facts("unknown") == ()


def test_add_fact_is_idempotent_normalized_and_validated(tmp_path):
    with MemoryDB(tmp_path / "m.db", clock=_clock()) as db:
        first = db.add_fact("u1", "  Использует   PostgreSQL  ", confidence=0.8)
        second = db.add_fact("u1", "использует postgresql", confidence=0.8)
        assert (first.id, first.confidence) == (second.id, 0.8)
        assert len(db.facts("u1")) == 1
        assert normalize("  Использует   PostgreSQL  ") == "использует postgresql"
        with pytest.raises(MemoryError):
            db.add_fact("u1", "Текст", confidence=0.0)
        with pytest.raises(MemoryError):
            db.add_fact("u1", "   ")


def test_profile_update_same_value_does_not_change_state(tmp_path):
    with MemoryDB(tmp_path / "m.db", clock=_clock()) as db:
        assert db.set_profile("u1", "stack", "python") is True
        assert db.set_profile("u1", "stack", "python") is False
        assert db.set_profile("u1", "stack", "rust") is True
        assert db.profile("u1") == {"stack": "rust"}


def test_memory_skill_learns_facts_and_profile_from_interaction(tmp_path):
    with MemoryDB(tmp_path / "m.db", clock=_clock()) as db:
        skill = MemorySkill(db, "u1")
        observation = skill.observe(
            "Меня зовут Аня. Профиль: role=backend. Я предпочитаю SQL. "
            "Запомни что мы работаем офлайн.",
            "Итог: готово.",
        )
        texts = [f.text for f in observation.facts]
        assert "предпочитает: SQL" in texts
        assert "факт: мы работаем офлайн" in texts
        assert observation.profile == {"role": "backend", "name": "Аня"}
        assert db.interactions() == 1
        assert all(fact.source == "interaction" for fact in observation.facts)
        repeated = skill.observe(
            "Меня зовут Аня. Профиль: role=backend. Я предпочитаю SQL. "
            "Запомни что мы работаем офлайн.",
            "Итог: готово.",
        )
        assert repeated.new_interaction is False
        assert db.interactions() == 1
        assert len(db.facts("u1")) == len(texts)


def test_extract_helpers_are_deterministic_and_skip_noise():
    assert extract_facts("Привет, как дела?") == ()
    assert extract_profile("Ничего существенного") == {}
    assert extract_facts("I prefer Go. I prefer Go.") == ("предпочитает: Go",)
    assert extract_profile("profile: city=Chicago; call me Sam") == {"city": "Chicago", "name": "Sam"}


def test_prune_facts_keeps_most_confident_and_bounded(tmp_path):
    clock = _clock()
    with MemoryDB(tmp_path / "m.db", clock=clock) as db:
        for i in range(1, 6):
            db.add_fact("u1", f"Факт номер {i}", confidence=i / 10)
        assert len(db.facts("u1")) == 5
        assert db.prune_facts("u1", keep=3) == 2
        remaining = db.facts("u1")
        assert [f.text for f in remaining] == ["Факт номер 5", "Факт номер 4", "Факт номер 3"]
        assert db.prune_facts("u1", keep=3) == 0
        with pytest.raises(MemoryError):
            db.prune_facts("u1", keep=0)
