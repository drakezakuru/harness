"""Регрессия: бюджет скрытого блока навыков учитывает разделители и не обрезает тело навыка."""

from __future__ import annotations

from sqwidix.memory import MemoryDB
from sqwidix.skills import Skill, SkillBook

_INDEX_PREFIX = "Индекс навыков (полный текст подгружается по запросу):\n"


def _book(tmp_path):
    db = MemoryDB(tmp_path / "m.db", clock=lambda: 1000.0)
    book = SkillBook(db, budget_chars=1000, clock=lambda: 1000.0)
    return db, book


def test_render_includes_skill_that_exactly_fits_budget(tmp_path):
    db, book = _book(tmp_path)
    try:
        skill = book.add(Skill("alpha", "Alpha", "A" * 30, ("alpha",)))
        index = _INDEX_PREFIX + "\n".join(book.index())
        body = book._body(skill)
        exact = len(index) + 1 + len(body)

        rendered = book.render("alpha", budget_chars=exact)
        assert len(rendered) <= exact
        assert body in rendered
        assert not rendered.endswith("…")

        too_small = book.render("alpha", budget_chars=exact - 1)
        assert "### alpha" not in too_small
    finally:
        db.close()


def test_render_never_exceeds_budget_and_keeps_whole_bodies(tmp_path):
    db, book = _book(tmp_path)
    try:
        for name in ("alpha", "beta", "gamma"):
            book.add(Skill(name, name.title(), ("Texas holds facts. " * 6), (name,)))
        index = _INDEX_PREFIX + "\n".join(book.index())
        for budget in range(len(index), len(index) + 400, 7):
            rendered = book.render("alpha beta gamma", budget_chars=budget)
            assert len(rendered) <= budget, (budget, len(rendered))
            assert not rendered.endswith("…"), budget
            for skill in book.all():
                if f"### {skill.slug}:" in rendered:
                    assert book._body(skill) in rendered
    finally:
        db.close()


def test_ranked_matches_are_used_by_both_select_and_render(tmp_path):
    db, book = _book(tmp_path)
    try:
        book.add(Skill("alpha", "Alpha", "Правило про json", ("json",)))
        book.add(Skill("beta", "Beta", "Совсем другая тема", ("other",)))
        selected = [s.slug for s in book.select("json", budget_chars=1000)]
        assert selected == ["alpha"]
        rendered = book.render("json", budget_chars=1000)
        assert "### alpha" in rendered and "### beta" not in rendered
    finally:
        db.close()


def test_render_loads_only_index_matches_that_fit(tmp_path, monkeypatch):
    db, book = _book(tmp_path)
    try:
        book.add(Skill("small", "Small", "Concise procedure", ("atlas",)))
        book.add(Skill("large", "Large", "X" * 1000, ("atlas",)))
        book.add(Skill("other", "Other", "Unrelated procedure"))
        get = book.get
        loaded = []

        def tracked_get(slug, **kwargs):
            assert slug != "other"
            skill = get(slug, **kwargs)
            if skill is not None:
                loaded.append(slug)
            return skill

        def unexpected_all():
            raise AssertionError("prompt assembly fetched all bodies")

        monkeypatch.setattr(book, "get", tracked_get)
        monkeypatch.setattr(book, "all", unexpected_all)
        assert len(book.index()) == 3 and loaded == []
        assert "Concise procedure" in book.render("atlas", budget_chars=500)
        assert loaded == ["small"]
    finally:
        db.close()
