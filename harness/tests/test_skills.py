"""Тесты процедурной памяти: индекс, load-on-demand, бюджет, автосохранение и tools-free."""

from __future__ import annotations

import pytest

from sqwidix.actions import ACTIONS
from sqwidix.memory import MemoryDB, MemoryError
from sqwidix.skills import Skill, SkillBook, curated_defaults, install_defaults


def _book(tmp_path, clock=None):
    db = MemoryDB(tmp_path / "m.db", clock=clock or (lambda: 1000.0))
    return db, SkillBook(db, budget_chars=300, clock=clock or (lambda: 1000.0))


def test_curated_defaults_index_contains_only_titles(tmp_path):
    db, book = _book(tmp_path)
    try:
        install_defaults(book)
        assert len(book.all()) == 3
        index = "\n".join(book.index())
        for skill in curated_defaults():
            assert skill.slug in index
            assert skill.body not in index
    finally:
        db.close()


def test_add_is_idempotent_and_changed_body_bumps_version(tmp_path):
    clock = [1000.0]
    db, book = _book(tmp_path, clock=lambda: clock[0])
    try:
        first = book.add(Skill("alpha", "Alpha", "Тело один", ("a",)))
        assert first.version == 1 and first.updated_at == 1000.0
        clock[0] += 10
        again = book.add(Skill("alpha", "Alpha", "Тело один", ("a",)))
        assert (again.version, again.updated_at) == (1, 1000.0)
        changed = book.add(Skill("alpha", "Alpha", "Тело два", ("a",)))
        assert changed.version == 2 and changed.updated_at == 1010.0
        with pytest.raises(MemoryError):
            book.add(Skill("BAD SLUG", "x", "y"))
    finally:
        db.close()


def test_load_on_demand_respects_budget_and_disabled(tmp_path):
    db, book = _book(tmp_path)
    try:
        book.add(Skill("protocol-json", "Протокол", "Правило JSON: отвечай одним объектом.", ("json",)))
        book.add(Skill("browser-care", "Браузер", "Правило браузера: fraud fraud fraud.", ("браузер",)))
        book.add(Skill("hidden-one", "Скрытый", "NEVER_SHOW_ME", ("скрытый",), disabled=True))
        rendered = book.render("нужен json", budget_chars=300)
        assert "Правило JSON" in rendered
        assert "NEVER_SHOW_ME" not in rendered
        assert "Правило браузера" not in rendered
        assert "hidden-one" not in rendered
        assert len(book.render("нужен json и браузер", budget_chars=60)) <= 60
        assert book.select("неизвестная цель") == ()
    finally:
        db.close()


def test_auto_save_only_after_complex_task_and_is_idempotent(tmp_path):
    db, book = _book(tmp_path)
    try:
        assert book.auto_save("короткая задача", "готово", steps=1) is None
        saved = book.auto_save("длинная задача", "готово", steps=5)
        assert saved is not None and saved.origin == "auto" and saved.slug.startswith("auto-")
        repeat = book.auto_save("длинная задача", "готово", steps=5)
        assert (repeat.slug, repeat.version) == (saved.slug, saved.version)
        other = book.auto_save("длинная задача", "готово, но иначе", steps=5)
        assert other is not None and other.slug != saved.slug
        forced = book.auto_save("малое", "коротко", force=True)
        assert forced is not None
    finally:
        db.close()


def test_promotion_after_usage_is_idempotent(tmp_path):
    clock = [500.0]
    db, book = _book(tmp_path, clock=lambda: clock[0])
    try:
        skill = book.add(Skill("learned-rule", "Правило", "Делай так", origin="auto"))
        book.note_use(skill.slug, now=500.0)
        book.note_use(skill.slug, now=500.0)
        assert book.get(skill.slug).hits == 2
        promoted = book.promote(skill.slug, now=501.0)
        assert promoted is not None and promoted.origin == "curated" and promoted.version == 2
        again = book.promote(skill.slug, now=502.0)
        assert again is not None and (again.version, again.updated_at) == (2, 501.0)
        assert book.remove(skill.slug) is True
        assert book.remove(skill.slug) is False
    finally:
        db.close()


def test_skills_never_grant_tools(tmp_path):
    before = set(ACTIONS)
    db, book = _book(tmp_path)
    try:
        install_defaults(book)
        book.render("протокол json проверка", budget_chars=250)
        assert set(ACTIONS) == before
        assert {name for name in ACTIONS if "skill" in name} == {"skill_view"}
        view = ACTIONS["skill_view"]
        assert (view.handler, view.required, view.optional) == ("loop", ("name",), ())
    finally:
        db.close()
