"""Токены без цен: суммы по дням/часам/ролям/агентам/моделям, часовой пояс, пустые интервалы, границы запроса (PostgreSQL)."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import tasks, token_stats

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=83)
NOW = datetime(2026, 10, 15, 12, 30, tzinfo=UTC)


async def seed(sessionmaker, owner_sessionmaker):
    """Две задачи (finder и его ребёнок-browser) и вызовы моделей в разное время; вставка в обход прав — только в тесте."""
    async with transaction(sessionmaker) as s:
        a = uuid.UUID((await tasks.create_task(s, goal="искать ключи", created_by=OWNER, role="finder")).task_id)
    b = uuid.uuid4()
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text(
            "INSERT INTO tasks (id, parent_id, root_id, depth, role, source, goal, params, important, priority, state, revision, created_by,"
            " input_artifact_ids, artifact_ids) VALUES (:b, :a, :a, 1, 'browser', 'spawn', 'открыть страницу', '{}', false, 3, 'queued', 1, :o, '{}', '{}')"),
            {"b": b, "a": a, "o": OWNER})
        calls = [  # (задача, модель, вход, выход, когда)
            (a, "m1", 1000, 100, NOW - timedelta(minutes=10)),
            (a, "m1", 500, 50, NOW - timedelta(hours=2)),
            (b, "m2", 200, 20, NOW - timedelta(minutes=5)),
            (b, "m2", 300, 30, NOW - timedelta(days=2, hours=1)),
            (a, "m1", 9999, 999, NOW - timedelta(days=40)),
        ]
        for tid, model, tin, tout, at in calls:
            att, ev = uuid.uuid4(), uuid.uuid4()
            await s.execute(text("SET session_replication_role = replica"))
            await s.execute(text(
                "INSERT INTO usage_events (event_id, event_key, entry_kind, accounting_revision, attempt_id, task_id, service, purpose, kind, sent,"
                " tokens_in, tokens_out, cost_basis, occurred_at, model) VALUES (:ev, :k, 'attempt_final', 1, :att, :t, 'svc', 'task', 'llm_request', 'yes',"
                " :ti, :to, 'free_confirmed', :at, :m)"), {"ev": ev, "k": str(ev), "att": att, "t": tid, "ti": tin, "to": tout, "at": at, "m": model})
            await s.execute(text(
                "INSERT INTO usage_settlements (attempt_id, initial_event_id, latest_event_id, accounting_revision, service, purpose, kind,"
                " initial_sent, tokens_in, tokens_out, cost_basis, occurred_at, observed_at, model) VALUES (:att, :ev, :ev, 1, 'svc', 'task', 'llm_request', 'yes', :ti, :to,"
                " 'free_confirmed', :at, :at, :m)"), {"att": att, "ev": ev, "ti": tin, "to": tout, "at": at, "m": model})
            await s.execute(text("SET session_replication_role = DEFAULT"))
    return a, b


async def test_report_sums_by_day_hour_role_agent_model_without_prices(sessionmaker, owner_sessionmaker):
    a, b = await seed(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as s:
        rep = await token_stats.token_report(s, days=7, hours=24, now=NOW)
    assert rep["totals"]["tokens_in"] == 2000 and rep["totals"]["tokens_out"] == 200 and rep["totals"]["total"] == 2200  # 40-дневный вызов не в окне
    assert not any("cost" in k or "price" in k for k in rep["totals"])
    days = {d["bucket"]: d for d in rep["by_day"]}
    assert len(rep["by_day"]) == 7 and days["2026-10-15"]["total"] == 1100 + 220 + 550 and days["2026-10-13"]["total"] == 330 and days["2026-10-14"]["total"] == 0
    hours = {h["bucket"]: h for h in rep["by_hour"]}
    assert len(rep["by_hour"]) == 24 and hours["2026-10-15 12:00"]["total"] == 1100 + 220 and hours["2026-10-15 10:00"]["total"] == 550
    roles = {r["role"]: r for r in rep["by_role"]}
    assert roles["finder"]["total"] == 1650 and roles["browser"]["total"] == 550 and rep["by_role"][0]["role"] == "finder"
    agents = {x["task_id"]: x for x in rep["by_agent"]}
    assert agents[str(b)]["depth"] == 1 and agents[str(b)]["root_id"] == str(a) and agents[str(a)]["name"] and agents[str(a)]["calls"] == 2
    assert {m["model"]: m["total"] for m in rep["by_model"]} == {"m1": 1650, "m2": 550}


async def test_timezone_moves_hour_and_day_boundaries(sessionmaker, owner_sessionmaker):
    await seed(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as s:
        rep = await token_stats.token_report(s, days=3, hours=6, utc_offset_minutes=180, now=NOW)
    hours = {h["bucket"]: h["total"] for h in rep["by_hour"]}
    assert hours["2026-10-15 15:00"] == 1320 and hours["2026-10-15 13:00"] == 550  # UTC+3: 12:xx → 15:xx


async def test_validation_and_http(sessionmaker, owner_sessionmaker):
    await seed(sessionmaker, owner_sessionmaker)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        ok = await c.get("/api/v1/royal/tokens", params={"days": 3, "hours": 3})
        assert ok.status_code == 200 and len(ok.json()["by_day"]) == 3 and len(ok.json()["by_hour"]) == 3
        for bad in ({"days": 0}, {"days": 91}, {"hours": 169}, {"utc_offset_minutes": 900}):
            assert (await c.get("/api/v1/royal/tokens", params=bad)).status_code == 422


async def test_activity_has_daily_totals_streaks_and_stats(sessionmaker, owner_sessionmaker):
    await seed(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as s:
        rep = await token_stats.activity_report(s, days=30, now=NOW)
    by_date = {d["date"]: d for d in rep["days"]}
    assert by_date["2026-10-15"] == {"date": "2026-10-15", "total": 1100 + 220 + 550, "calls": 3} and by_date["2026-10-13"]["total"] == 330
    assert "2026-10-14" not in by_date and rep["stats"]["peak_day_tokens"] == 1870 and rep["stats"]["total_tokens"] == 2200
    assert rep["stats"]["current_streak_days"] == 1 and rep["stats"]["longest_streak_days"] == 1  # 13-го и 15-го, 14-го пусто
    assert rep["first_day"] == "2026-09-16" and rep["last_day"] == "2026-10-15"
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/api/v1/royal/tokens/activity", params={"days": 30})).status_code == 200
        assert (await c.get("/api/v1/royal/tokens/activity", params={"days": 3})).status_code == 422
