"""Точки входа `ops.telegram_seed` и `ops.telegram_digest`: разбор флагов и передача настроек, без БД."""

import uuid
from types import SimpleNamespace

import pytest

from swarmdeck import config
from swarmdeck.ops import telegram_digest, telegram_seed

OWNER = uuid.UUID(int=5)


class Engine:
    disposed = False

    async def dispose(self):
        Engine.disposed = True


@pytest.fixture(autouse=True)
def wiring(monkeypatch):
    Engine.disposed = False
    monkeypatch.setattr(config, "load_settings", lambda: SimpleNamespace(database_url="postgresql+asyncpg://x", owner_id=OWNER))
    for module in (telegram_seed, telegram_digest):
        monkeypatch.setattr(module, "make_engine", lambda url: Engine())
        monkeypatch.setattr(module, "make_sessionmaker", lambda engine: "sm")


def test_seed_main_is_a_preview_without_the_apply_flag(monkeypatch, capsys):
    seen = {}

    async def fake_seed(sm, owner_id, *, apply):
        seen.update(sm=sm, owner=owner_id, apply=apply)
        return {"account_exists": False, "missing": ["a"]}

    monkeypatch.setattr(telegram_seed, "seed", fake_seed)
    assert telegram_seed.main([]) == 0
    assert seen == {"sm": "sm", "owner": OWNER, "apply": False} and Engine.disposed
    assert "'missing': ['a']" in capsys.readouterr().out


def test_seed_main_applies_only_with_the_flag_and_disposes_the_engine_on_failure(monkeypatch):
    seen = []

    async def fake_seed(sm, owner_id, *, apply):
        seen.append(apply)
        return {"created": []}

    monkeypatch.setattr(telegram_seed, "seed", fake_seed)
    assert telegram_seed.main(["--apply"]) == 0 and seen == [True]

    async def broken(sm, owner_id, *, apply):
        raise RuntimeError("упал")

    monkeypatch.setattr(telegram_seed, "seed", broken)
    Engine.disposed = False
    with pytest.raises(RuntimeError):
        telegram_seed.main([])
    assert Engine.disposed


def test_digest_main_defaults_print_digest_and_stats_without_creating_a_task(monkeypatch, capsys):
    seen = {}

    async def fake_run(sm, owner_id, *, limit, create, since_hours, with_forum=False):
        seen.update(owner=owner_id, limit=limit, create=create, since_hours=since_hours, with_forum=with_forum)
        return {"digest": "ТЕКСТ ВЫЖИМКИ", "stats": {"kept": 1}}

    monkeypatch.setattr(telegram_digest, "run", fake_run)
    assert telegram_digest.main([]) == 0
    assert seen == {"owner": OWNER, "limit": 1500, "create": False, "since_hours": None, "with_forum": False}
    out = capsys.readouterr().out
    assert "ТЕКСТ ВЫЖИМКИ" in out and "{'kept': 1}" in out and Engine.disposed


def test_digest_main_passes_flags_and_prints_the_created_task_id(monkeypatch, capsys):
    seen = {}

    async def fake_run(sm, owner_id, *, limit, create, since_hours, with_forum=False):
        seen.update(limit=limit, create=create, since_hours=since_hours, with_forum=with_forum)
        return {"digest": "т", "stats": {}, "task_id": "task-42"}

    monkeypatch.setattr(telegram_digest, "run", fake_run)
    assert telegram_digest.main(["--limit", "20", "--since-hours", "1.5", "--create-task"]) == 0
    assert seen == {"limit": 20, "create": True, "since_hours": 1.5, "with_forum": False}
    assert "task-42" in capsys.readouterr().out


def test_digest_main_rejects_a_non_numeric_limit():
    with pytest.raises(SystemExit):
        telegram_digest.main(["--limit", "много"])


def test_digest_main_prints_the_filtered_share_per_channel(monkeypatch, capsys):
    async def fake_run(sm, owner_id, *, limit, create, since_hours, with_forum=False):
        return {"digest": "т", "stats": {}, "channels": [
            {"channel": "Шумный", "seen": 3, "kept": 1, "filtered": 2, "filtered_share": 0.67, "dropped_card": 1, "dropped_abuse": 0, "off_topic": 1, "duplicate": 0},
        ]}

    monkeypatch.setattr(telegram_digest, "run", fake_run)
    assert telegram_digest.main([]) == 0
    out = capsys.readouterr().out
    # канон 2026-10-15: карты/абуз больше не причины фильтра — в разборке только «не по теме»
    assert "Шумный: прочитано 3, оставлено 1, отброшено фильтром 2 (67 %: не по теме 1), дублей 0" in out
