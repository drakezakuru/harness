"""KPI и `/metrics` на реальной схеме PostgreSQL: запросы не падают и честны на пустой БД."""

from datetime import UTC, datetime

import pytest

from swarmdeck.services import kpi

pytestmark = pytest.mark.pg

NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=UTC)


async def test_scrape_on_empty_database_is_honest(sessionmaker):
    async with sessionmaker.begin() as session:
        snapshot = await kpi.collect_scrape(session, now=NOW)
    assert snapshot.queue_depth == 0
    assert snapshot.active_agents == 0
    assert snapshot.failures_24h == 0
    assert snapshot.cost_usd_24h == 0.0
    assert snapshot.heartbeat_age_seconds == -1.0
    text = kpi.render_prometheus(snapshot)
    assert "swarmdeck_queue_depth 0" in text
    assert "swarmdeck_heartbeat_age_seconds -1" in text


async def test_kpi_on_empty_database_returns_no_data_without_zero_faking(sessionmaker):
    async with sessionmaker.begin() as session:
        report = await kpi.collect_kpi(session, now=NOW, days=30)
    assert report["window_days"] == 30
    assert set(report["kpis"]) == {
        kpi.M_SUCCESS_RATE,
        kpi.M_LEAD_TIME,
        kpi.M_COST_PER_TASK,
        kpi.M_AUTONOMY_SHARE,
    }
    assert all(value["status"] == "no_data" for value in report["kpis"].values())
    assert all(value["value"] is None for value in report["kpis"].values())
    assert len(report["history"]) == 30
    assert report["truncated"] is False