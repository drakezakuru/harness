"""Скиллы как база знаний: индекс, релевантность, бюджет, load-on-demand, манифест.

Тесты полностью офлайн: синтетический skilldex в tmp_path, без сети и ключей.
Масштабный тест строит 7167 скиллов, чтобы подтвердить, что в контекст попадают
единицы, а не вся коллекция.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqwidix.actions import ACTIONS
from sqwidix.config import Config, ConfigError, load, parse
from sqwidix.skills_kb import (
    CURATED_SKILLS,
    ContextBudget,
    SkillAccessError,
    SkillIndex,
    SkillIndexError,
    SkillKnowledgeBase,
    SkillLoader,
    SkillManifest,
    SkillRecord,
    _weighted_query,
    attach_skills,
    tokenize,
)


def make_skilldex(root: Path, count: int = 7167, injected: list[dict[str, str]] | None = None) -> Path:
    """Синтетический skilldex: ``count`` однотипных записей + точечные релевантные скиллы."""
    root.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, object]] = [
        {
            "name": f"generic-skill-{i:05d}",
            "description": f"Разная справка про unrelated topic {i}",
            "tags": ["misc", f"category-{i % 73}"],
            "path": f"generic/{i:05d}",
        }
        for i in range(count)
    ]
    for skill in injected or []:
        entries.append(skill)
        target = root / skill["path"] / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(skill["content"], encoding="utf-8")
    (root / "skills-index.json").write_text(
        json.dumps({"version": 2, "skills": entries}, ensure_ascii=False), encoding="utf-8"
    )
    return root


RELEVANT = [
    {
        "name": "async-sqlalchemy-pool",
        "description": "Диагностика таймаутов пула соединений SQLAlchemy в асинхронном FastAPI",
        "tags": "async, database, sqlalchemy, debug, fastapi",
        "path": "private/async-sqlalchemy-pool",
        "content": "MARKER_ASYNC_SQLALCHEMY " + ("проверь пул " * 12),
    },
    {
        "name": "pytest-async",
        "description": "Тестирование асинхронного кода и фикстур pytest",
        "tags": "test, pytest, async",
        "path": "private/pytest-async",
        "content": "MARKER_PYTEST_ASYNC " + ("пиши тест " * 12),
    },
    {
        "name": "cooking-recipes",
        "description": "Рецепты приготовления еды на кухне",
        "tags": "cooking, food, kitchen",
        "path": "private/cooking-recipes",
        "content": "MARKER_COOKING " + ("рецепт " * 12),
    },
]


def test_indexing_7167_skills_and_metadata_only_persistence(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=7167, injected=RELEVANT)
    index = SkillIndex.build(root)
    assert len(index) == 7167 + len(RELEVANT) + len(CURATED_SKILLS)
    assert index.get("code-review") is not None  # публичный curated-скилл в индексе
    assert index.get("async-sqlalchemy-pool") is not None  # приватный скилл тоже проиндексирован

    saved = tmp_path / "index.json"
    index.save(saved)
    restored = SkillIndex.load(saved)
    assert len(restored) == len(index)
    assert [r.name for r in restored.records] == [r.name for r in index.records]
    raw = saved.read_text(encoding="utf-8")
    assert "MARKER_ASYNC_SQLALCHEMY" not in raw  # в индексе нет содержимого скиллов
    assert "path" in raw and "tags" in raw and "description" in raw


def test_indexing_from_skill_md_frontmatter(tmp_path: Path) -> None:
    skill_dir = tmp_path / "my-async-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: async-debug\ndescription: Отладка асинхронного кода\n"
        "tags: [async, debug, python]\n---\n# Тело скилла\n",
        encoding="utf-8",
    )
    index = SkillIndex.build(tmp_path)
    record = index.get("async-debug")
    assert record is not None
    assert record.tags == ("async", "debug", "python")
    assert record.path == "my-async-skill"
    assert record.description == "Отладка асинхронного кода"


def test_index_requires_existing_root(tmp_path: Path) -> None:
    with pytest.raises(SkillIndexError):
        SkillIndex.build(tmp_path / "нет-такого-каталога")


def test_index_deduplicates_curated_names(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=0)
    entries = json.loads((root / "skills-index.json").read_text(encoding="utf-8"))
    entries["skills"].append({"name": "code-review", "description": "копия из skilldex", "tags": []})
    (root / "skills-index.json").write_text(json.dumps(entries), encoding="utf-8")
    index = SkillIndex.build(root)
    assert len(index) == len(CURATED_SKILLS)
    assert index.get("code-review").description == "Универсальная проверка кода и diffs"


def test_retrieval_relevance_on_large_index(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=7167, injected=RELEVANT)
    index = SkillIndex.build(root)
    hits = index.search("debug async sqlalchemy database pool timeout in fastapi", limit=10)
    names = [hit.record.name for hit in hits]
    assert names[0] == "async-sqlalchemy-pool"
    assert "async-sqlalchemy-pool" in names[:3]
    assert "cooking-recipes" not in names
    assert all(hit.score > 0 for hit in hits)


def test_retrieval_synonyms_and_camel_case(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=200, injected=RELEVANT)
    index = SkillIndex.build(root)
    expanded = _weighted_query("отладка база")
    assert "debug" in expanded and "database" in expanded  # синонимы расширяют запрос
    names = [hit.record.name for hit in index.search("отладка база async sqlalchemy", limit=5)]
    assert "async-sqlalchemy-pool" in names[:3]
    assert "cooking-recipes" not in names
    assert "async" in tokenize("AsyncSQLAlchemyDebug") and "sqlalchemy" in tokenize("AsyncSQLAlchemyDebug")


def test_context_budget_limits_loaded_skills(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=7167, injected=RELEVANT)
    kb = SkillKnowledgeBase.from_skilldex(
        root,
        manifest=SkillManifest(frozenset({"async-sqlalchemy-pool", "pytest-async", "cooking-recipes"})),
        budget=ContextBudget(220),
        max_skills=3,
    )
    bundle = kb.context_for_task("debug async sqlalchemy database pool in fastapi")
    assert bundle.total_index == 7167 + len(RELEVANT) + len(CURATED_SKILLS)
    assert 1 <= len(bundle.loaded) <= 3
    assert len(bundle.loaded) < bundle.total_index
    assert bundle.within_budget
    assert bundle.tokens_used <= 220
    assert "MARKER_COOKING" not in bundle.text  # нерелевантный скилл не попал в контекст
    assert "generic-skill-" not in bundle.text  # 7167 скиллов НЕ загружены в контекст


def test_load_on_demand_reads_only_selected_files(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=50, injected=RELEVANT)
    unreadable = root / RELEVANT[2]["path"] / "SKILL.md"
    unreadable.write_bytes(b"\xff\xfe\x00not-utf8")  # если файл читают — упадёт UnicodeDecodeError
    kb = SkillKnowledgeBase.from_skilldex(
        root,
        manifest=SkillManifest(frozenset({"async-sqlalchemy-pool"})),
        budget=ContextBudget(400),
        max_skills=2,
    )
    bundle = kb.context_for_task("debug async sqlalchemy database pool")
    assert any(item.record.name == "async-sqlalchemy-pool" for item in bundle.loaded)
    assert "MARKER_ASYNC_SQLALCHEMY" in bundle.text
    assert "pytest-async" in bundle.skipped_by_access  # кандидат, но не разрешён манифестом
    assert RELEVANT[2]["path"] not in kb.loader.read_paths
    assert all("generic/" not in path for path in kb.loader.read_paths)


def test_manifest_gates_private_but_not_public(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=50, injected=RELEVANT)
    denied = SkillLoader(root, SkillManifest())
    with pytest.raises(SkillAccessError):
        denied.load(SkillRecord("async-sqlalchemy-pool", path=RELEVANT[0]["path"]))

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"allowed": ["async-sqlalchemy-pool"]}), encoding="utf-8")
    allowed = SkillLoader(root, SkillManifest.load(manifest_path))
    content = allowed.load(SkillRecord("async-sqlalchemy-pool", path=RELEVANT[0]["path"]))
    assert "MARKER_ASYNC_SQLALCHEMY" in content
    public = SkillLoader(root, SkillManifest())
    assert "diff" in public.load(next(r for r in CURATED_SKILLS if r.name == "code-review"))


def test_bad_manifest_is_reported(tmp_path: Path) -> None:
    bad = tmp_path / "manifest.json"
    bad.write_text(json.dumps({"allowed": [1, 2]}), encoding="utf-8")
    with pytest.raises(SkillIndexError):
        SkillManifest.load(bad)


def test_skills_do_not_add_tools(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=100, injected=RELEVANT)
    before = set(ACTIONS)
    kb = SkillKnowledgeBase.from_skilldex(root, budget=ContextBudget(400), max_skills=3)
    bundle = kb.context_for_task("debug async sqlalchemy database pool")
    assert set(ACTIONS) == before
    assert '"action"' not in bundle.text and "'role': 'tool'" not in bundle.text
    assert "не добавляют инструменты" in bundle.text


def test_attach_skills_opt_in_and_context_injection(tmp_path: Path) -> None:
    root = make_skilldex(tmp_path / "skilldex", count=100, injected=RELEVANT)
    user = [{"role": "user", "content": "почини пул"}]
    disabled = Config(skills=SimpleNamespace(  # type: ignore[arg-type]
        enabled=False, root=str(root), manifest_path=None, context_budget_tokens=400, max_skills=3,
    ))
    assert attach_skills(user, disabled, "debug async sqlalchemy pool") is user

    enabled = Config(skills=SimpleNamespace(  # type: ignore[arg-type]
        enabled=True, root=str(root), manifest_path=None, context_budget_tokens=400, max_skills=3,
    ))
    result = attach_skills(user, enabled, "debug async sqlalchemy pool")
    assert result[0]["role"] == "system"
    assert "БАЗА ЗНАНИЙ" in result[0]["content"]
    assert result[1] == user[0]
    assert "cooking-recipes" not in result[0]["content"]


def test_config_skills_section_parses_and_validates(tmp_path: Path) -> None:
    cfg_file = tmp_path / "cfg.toml"
    cfg_file.write_text(
        '[skills]\nenabled = true\nroot = "/srv/skilldex"\n'
        'manifest_path = "/srv/manifest.json"\ncontext_budget_tokens = 900\nmax_skills = 4\n',
        encoding="utf-8",
    )
    cfg = load(cfg_file)
    assert cfg.skills.enabled is True
    assert cfg.skills.root == "/srv/skilldex"
    assert cfg.skills.context_budget_tokens == 900 and cfg.skills.max_skills == 4
    with pytest.raises(ConfigError):
        parse({"skills": {"max_skills": 0}})
    with pytest.raises(ConfigError):
        parse({"skills": {"unknown": 1}})
