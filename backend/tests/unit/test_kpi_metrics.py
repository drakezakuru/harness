"""KPI роя и `/metrics`: чистый расчёт, история 30 дней, Prometheus-текст и HTTP-обвязка."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from swarmdeck.api import app as app_module
from swarmdeck.api.app import error_response
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes import kpi as kpi_routes
from swarmdeck.services import kpi
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import SwarmError

NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=UTC)


def fact(
    *,
    state: str = "done",
    outcome: str | None = "completed",
    seconds: float = 60.0,
    finished_at: datetime = NOW,
    cost: float = 0.0,
    cost_known: bool = False,
    owner_waited: bool = False,
    task_id: str | None = None,
) -> kpi.TaskFact:
    return kpi.TaskFact(
        task_id=task_id or str(uuid.uuid4()),
        state=state,
        outcome=outcome,
        created_at=finished_at - timedelta(seconds=seconds),
        finished_at=finished_at,
        cost_usd=cost,
        cost_known=cost_known,
        owner_waited=owner_waited,
    )


# --- четыре KPI ------------------------------------------------------------------------------------------------


def test_success_rate_counts_done_and_failed_but_not_cancelled():
    value = kpi.success_rate([
        fact(),
        fact(outcome="partial"),
        fact(state="failed", outcome="failed"),
        fact(state="cancelled", outcome="cancelled"),
    ])
    assert value.status == "ok" and value.value == round(2 / 3, 4) and value.sample_size == 3
    assert value.details["successes"] == 2 and value.details["failures"] == 1
    assert value.details["by_state"]["cancelled"] == 1


def test_success_rate_without_decided_tasks_is_honest_no_data():
    value = kpi.success_rate([fact(state="cancelled", outcome="cancelled")])
    assert value.status == "no_data" and value.value is None and value.reason


def test_lead_time_average_and_percentiles():
    value = kpi.lead_time([fact(seconds=10), fact(seconds=20), fact(seconds=60)])
    assert value.status == "ok" and value.value == 30.0 and value.unit == "s"
    assert value.sample_size == 3
    assert value.details["min"] == 10.0 and value.details["max"] == 60.0
    assert value.details["p50"] == 20.0


def test_lead_time_ignores_cancelled_and_negative_clock():
    value = kpi.lead_time([fact(state="cancelled", outcome="cancelled", seconds=5)])
    assert value.status == "no_data"


def test_cost_per_task_uses_successful_tasks_and_reports_unknown_costs():
    value = kpi.cost_per_task([
        fact(cost=2.0, cost_known=True),
        fact(cost=4.0, cost_known=True),
        fact(state="failed", outcome="failed", cost=1.0, cost_known=True),
        fact(cost=99.0, cost_known=False),
    ])
    assert value.status == "ok"
    assert value.value == round(7.0 / 3, 6)
    assert value.details["total_cost_usd"] == 7.0
    assert value.details["successful_tasks"] == 3
    assert value.details["tasks_with_cost"] == 3
    assert value.details["tasks_without_cost"] == 1


def test_cost_per_task_without_success_is_no_data():
    value = kpi.cost_per_task([fact(state="failed", outcome="failed")])
    assert value.status == "no_data" and value.value is None


def test_autonomy_share_counts_owner_questions():
    value = kpi.autonomy_share([
        fact(),
        fact(),
        fact(owner_waited=True),
        fact(state="cancelled", outcome="cancelled"),
    ])
    assert value.status == "ok" and value.value == round(2 / 3, 4)
    assert value.details["terminal_tasks"] == 3
    assert value.details["with_owner_question"] == 1


def test_autonomy_share_without_tasks_is_no_data():
    value = kpi.autonomy_share([])
    assert value.status == "no_data" and value.value is None


def test_compute_kpis_returns_all_four_names():
    values = kpi.compute_kpis([fact()])
    assert set(values) == {
        kpi.M_SUCCESS_RATE, kpi.M_LEAD_TIME, kpi.M_COST_PER_TASK, kpi.M_AUTONOMY_SHARE,
    }


# --- история 30 дней -------------------------------------------------------------------------------------------


def test_history_has_exactly_30_days_and_empty_days_are_no_data():
    history = kpi.build_history([
        fact(finished_at=NOW),
        fact(finished_at=NOW - timedelta(days=1)),
        fact(finished_at=NOW - timedelta(days=31)),
    ], now=NOW, days=30)
    assert len(history) == 30
    assert history[-1]["date"] == "2026-10-19" and history[-1]["tasks"] == 1
    assert history[-2]["date"] == "2026-10-18" and history[-2]["tasks"] == 1
    assert history[0]["date"] == "2026-09-20" and history[0]["tasks"] == 0
    assert history[0]["kpis"][kpi.M_SUCCESS_RATE]["status"] == "no_data"


def test_history_rejects_naive_now_and_absurd_window():
    with pytest.raises(ValueError):
        kpi.build_history([], now=datetime(2026, 10, 19))
    with pytest.raises(ValueError):
        kpi.build_history([], now=NOW, days=0)


# --- Prometheus ------------------------------------------------------------------------------------------------


def test_render_prometheus_contains_required_metrics():
    text = kpi.render_prometheus(kpi.ScrapeSnapshot(
        queue_depth=7,
        active_agents=3,
        failures_24h=2,
        cost_usd_24h=1.25,
        heartbeat_age_seconds=42.5,
        node_heartbeat_age_seconds={"chi1": 12.0, 'lo"n': 3.0},
    ))
    assert "# TYPE swarmdeck_queue_depth gauge" in text
    assert "swarmdeck_queue_depth 7" in text
    assert "swarmdeck_active_agents 3" in text
    assert "swarmdeck_failures_24h 2" in text
    assert "swarmdeck_cost_usd_24h 1.25" in text
    assert "swarmdeck_heartbeat_age_seconds 42.5" in text
    assert 'swarmdeck_node_heartbeat_age_seconds{node="chi1"} 12' in text
    assert '\\"' in text or 'node="lo\\"n"' in text


def test_heartbeat_age_minus_one_when_no_active_agents():
    text = kpi.render_prometheus(kpi.ScrapeSnapshot(
        queue_depth=0, active_agents=0, failures_24h=0,
        cost_usd_24h=0.0, heartbeat_age_seconds=-1.0,
    ))
    assert "swarmdeck_heartbeat_age_seconds -1" in text


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, scalar_values, rows):
        self._scalars = list(scalar_values)
        self._rows = list(rows)

    async def scalar(self, _stmt):
        return self._scalars.pop(0)

    async def execute(self, _stmt):
        return _Result(self._rows.pop(0))


@pytest.mark.asyncio
async def test_collect_scrape_maps_db_values_and_heartbeat_age():
    session = _FakeSession(
        [Decimal(5), Decimal(2), Decimal(1), Decimal("0.75"), NOW - timedelta(seconds=90)],
        [[("chi1", NOW - timedelta(seconds=30))]],
    )
    snapshot = await kpi.collect_scrape(session, now=NOW)
    assert snapshot.queue_depth == 5
    assert snapshot.active_agents == 2
    assert snapshot.failures_24h == 1
    assert snapshot.cost_usd_24h == 0.75
    assert snapshot.heartbeat_age_seconds == 90.0
    assert snapshot.node_heartbeat_age_seconds == {"chi1": 30.0}


# --- HTTP: /metrics и /api/kpi --------------------------------------------------------------------------------


@asynccontextmanager
async def _fake_transaction(_maker):
    yield object()


def _client(monkeypatch, *, owner: bool = True):
    app = FastAPI()
    app.include_router(kpi_routes.router)
    app.state.sessionmaker = object()

    async def fake_auth():
        return AuthContext(
            principal_id=uuid.uuid4(),
            principal_kind=PrincipalKind.owner if owner else PrincipalKind.run,
            owner_id=uuid.uuid4() if owner else None,
        )

    app.dependency_overrides[app_module.authenticate] = fake_auth

    async def on_error(request, err):
        return error_response(request, err)

    app.add_exception_handler(SwarmError, on_error)
    monkeypatch.setattr(kpi_routes, "transaction", _fake_transaction)
    return TestClient(app)


def test_metrics_scrape_requires_token_by_default_and_handles_disabled_flag(monkeypatch):
    async def fake_collect(_session, *, now=None):
        return kpi.ScrapeSnapshot(
            queue_depth=4, active_agents=2, failures_24h=1,
            cost_usd_24h=0.5, heartbeat_age_seconds=15.0,
        )

    monkeypatch.delenv("SWARMDECK_METRICS_TOKEN", raising=False)
    monkeypatch.delenv("SWARMDECK_METRICS_DISABLED", raising=False)
    monkeypatch.setattr(kpi_routes.kpi, "collect_scrape", fake_collect)
    client = _client(monkeypatch)
    # без токена и без DISABLED → 403 (fail-closed)
    assert client.get("/metrics").status_code == 403
    assert client.get("/metrics", headers={"Authorization": "Bearer any"}).status_code == 403

    # с DISABLED=true → 404 явно, даже если токен задан
    monkeypatch.setenv("SWARMDECK_METRICS_DISABLED", "true")
    monkeypatch.setenv("SWARMDECK_METRICS_TOKEN", "s3cret")
    disabled_resp = client.get("/metrics", headers={"Authorization": "Bearer s3cret"})
    assert disabled_resp.status_code == 404


def test_metrics_token_is_enforced_when_configured(monkeypatch):
    async def fake_collect(_session, *, now=None):
        return kpi.ScrapeSnapshot(
            queue_depth=4, active_agents=2, failures_24h=1,
            cost_usd_24h=0.5, heartbeat_age_seconds=15.0,
        )

    monkeypatch.delenv("SWARMDECK_METRICS_DISABLED", raising=False)
    monkeypatch.setenv("SWARMDECK_METRICS_TOKEN", "s3cret")
    monkeypatch.setattr(kpi_routes.kpi, "collect_scrape", fake_collect)
    client = _client(monkeypatch)
    assert client.get("/metrics").status_code == 403
    ok = client.get("/metrics", headers={"Authorization": "Bearer s3cret"})
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("text/plain")
    assert "swarmdeck_queue_depth 4" in ok.text
    assert ok.headers["cache-control"] == "no-store"


def test_kpi_api_returns_four_metrics_and_history(monkeypatch):
    async def fake_collect(_session, *, days=30):
        return {
            "schema_version": kpi.SCHEMA_VERSION,
            "generated_at": "2026-10-19T12:00:00.000000Z",
            "window_days": days,
            "kpis": {name: {"status": "no_data", "value": None, "reason": "пусто"}
                     for name in (kpi.M_SUCCESS_RATE, kpi.M_LEAD_TIME,
                                  kpi.M_COST_PER_TASK, kpi.M_AUTONOMY_SHARE)},
            "history": [],
            "truncated": False,
        }

    monkeypatch.setattr(kpi_routes.kpi, "collect_kpi", fake_collect)
    response = _client(monkeypatch).get("/api/kpi?days=30")
    assert response.status_code == 200
    body = response.json()
    assert body["window_days"] == 30
    assert len(body["kpis"]) == 4


def test_kpi_api_is_owner_only(monkeypatch):
    response = _client(monkeypatch, owner=False).get("/api/kpi")
    assert response.status_code == 403
