"""Uptime-сторож: латентность, деградация (пред-падение), флапы, снимок статус-страницы, роут."""

import json
import os
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from swarmdeck.api.app import authenticate, error_response
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes import uptime as uptime_route
from swarmdeck.services import service_registry, uptime
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import SwarmError


def thresholds(**kw):
    base = {"warn_ms": 100, "crit_ms": 500, "window": 6, "min_samples": 4, "slow_fraction": 0.5}
    return uptime.UptimeThresholds(**{**base, **kw})


class Clock:
    def __init__(self, start=1_700_000_000.0):
        self.now = start

    def __call__(self):
        self.now += 60.0  # каждая проба — минута спустя
        return self.now


def watch(**kw):
    return uptime.UptimeWatch(thresholds(**kw), clock=Clock())


def observe_n(w, name, n, *, state="ok", latency=50):
    for _ in range(n):
        w.observe(name, "Служба", state=state, latency_ms=latency)


# --- пороги и классификация ---------------------------------------------------------------------------------


def test_latency_classes_follow_thresholds():
    th = thresholds()
    assert uptime.classify_latency(None, th) == "ok"  # down — это «нет ответа», а не «медленно»
    assert uptime.classify_latency(99, th) == "ok"
    assert uptime.classify_latency(100, th) == "slow"
    assert uptime.classify_latency(499, th) == "slow"
    assert uptime.classify_latency(500, th) == "crit"


def test_thresholds_are_validated():
    with pytest.raises(ValueError):
        uptime.UptimeThresholds(warn_ms=500, crit_ms=500)
    with pytest.raises(ValueError):
        uptime.UptimeThresholds(window=0)
    with pytest.raises(ValueError):
        uptime.UptimeThresholds(window=3, min_samples=4)
    with pytest.raises(ValueError):
        uptime.UptimeThresholds(slow_fraction=0)
    with pytest.raises(ValueError):
        uptime.UptimeThresholds(stale_seconds=0)


def test_default_thresholds_are_sane():
    th = uptime.DEFAULT_THRESHOLDS
    assert 0 < th.warn_ms < th.crit_ms and 1 <= th.min_samples <= th.window


def test_percentile_nearest_rank():
    assert uptime.percentile([], 95) is None
    assert uptime.percentile([10, 20, 30, 40], 95) == 40
    assert uptime.percentile([10, 20, 30, 40], 50) == 20


# --- состояние с причинами -----------------------------------------------------------------------------------


def test_fast_service_stays_ok():
    w = watch()
    observe_n(w, "api", 6, latency=50)
    view = w.evaluate("api")
    assert view["state"] == "ok" and view["reasons"] == []
    assert view["latency"]["last_ms"] == 50 and view["latency"]["p95_ms"] == 50.0
    assert view["uptime_ratio"] == 1.0 and view["flaps"] == 0


def test_single_crit_latency_is_pre_failure_even_without_history():
    w = watch()
    observe_n(w, "api", 3, latency=50)
    view = w.observe("api", "Служба", state="ok", latency_ms=900)  # >= crit_ms
    assert view["state"] == "degraded" and "latency_crit" in view["reasons"]


def test_sustained_slowness_degrades_only_after_min_samples():
    w = watch()  # min_samples=4, slow_fraction=0.5
    observe_n(w, "api", 3, latency=300)  # slow, но окна ещё мало
    assert w.evaluate("api")["state"] == "ok"
    w.observe("api", "Служба", state="ok", latency_ms=300)  # 4/4 slow
    view = w.evaluate("api")
    assert view["state"] == "degraded" and "latency_sustained" in view["reasons"]


def test_slow_minority_does_not_degrade():
    w = watch()
    observe_n(w, "api", 4, latency=50)
    w.observe("api", "Служба", state="ok", latency_ms=300)  # 1 slow из 5 < 0.5
    assert w.evaluate("api")["state"] == "ok"


def test_window_slides_and_service_recovers():
    w = watch()  # window=6
    observe_n(w, "api", 6, latency=300)  # всё окно slow → degraded
    assert w.evaluate("api")["state"] == "degraded"
    observe_n(w, "api", 6, latency=50)  # окно полностью вытеснено быстрыми
    view = w.evaluate("api")
    assert view["state"] == "ok" and view["reasons"] == []


def test_down_beats_everything_and_counts_in_uptime_ratio():
    w = watch()
    observe_n(w, "api", 3, latency=50)
    view = w.observe("api", "Служба", state="down", latency_ms=None)
    assert view["state"] == "down" and view["reasons"] == ["unreachable"]
    assert view["uptime_ratio"] == pytest.approx(3 / 4)


def test_health_degraded_from_probe_body():
    w = watch()
    view = w.observe("api", "Служба", state="degraded", latency_ms=50)
    assert view["state"] == "degraded" and "health" in view["reasons"]


def test_flaps_count_state_transitions():
    w = watch()
    w.observe("api", "Служба", state="ok", latency_ms=50)
    w.observe("api", "Служба", state="down", latency_ms=None)
    w.observe("api", "Служба", state="ok", latency_ms=50)
    view = w.observe("api", "Служба", state="down", latency_ms=None)
    assert view["flaps"] == 3


def test_observe_rejects_garbage():
    w = watch()
    with pytest.raises(ValueError):
        w.observe("api", "Служба", state="марсианское", latency_ms=1)
    with pytest.raises(ValueError):
        w.observe("api", "Служба", state="ok", latency_ms=-1)


def test_unknown_service_is_honest_empty_view():
    view = watch().evaluate("нет-такой")
    assert view["state"] is None and view["samples"] == 0 and view["latency"]["p95_ms"] is None


# --- снимок статус-страницы ----------------------------------------------------------------------------------


def test_snapshot_overall_is_worst_state():
    w = watch()
    observe_n(w, "api", 4, latency=50)
    w.observe("bot", "Бот", state="down", latency_ms=None)
    snap = w.snapshot()
    assert snap["overall"] == "down" and snap["schema_version"] == uptime.SCHEMA_VERSION
    assert {s["name"] for s in snap["services"]} == {"api", "bot"}
    assert snap["thresholds"]["warn_ms"] == 100


def test_snapshot_without_probes_is_no_data():
    assert watch().snapshot()["overall"] == "no_data"


def test_save_and_load_roundtrip_keeps_history(tmp_path):
    w = watch()
    observe_n(w, "api", 5, latency=300)
    w.observe("api", "Служба", state="down", latency_ms=None)
    path = tmp_path / "uptime-status.json"
    w.save(path)
    loaded = uptime.UptimeWatch.load(path, thresholds(), clock=Clock())
    view = loaded.evaluate("api")
    # исходный сторож: ok → degraded (окно slow) → down = два флапа, и они пережили save/load
    assert view["samples"] == 6 and view["flaps"] == 2 and view["state"] == "down"
    assert loaded.evaluate("api")["latency"]["p95_ms"] == 300.0


def test_load_tolerates_missing_and_corrupt_files(tmp_path):
    assert uptime.UptimeWatch.load(tmp_path / "нет.json").snapshot()["overall"] == "no_data"
    bad = tmp_path / "bad.json"
    bad.write_text("{ не json", encoding="utf-8")
    assert uptime.UptimeWatch.load(bad).snapshot()["overall"] == "no_data"
    odd = tmp_path / "odd.json"
    odd.write_text(json.dumps({"services": {"a": {"samples": [{"at": "x"}, {"at": 1, "state": "ok", "latency_ms": 5}]}}}), encoding="utf-8")
    loaded = uptime.UptimeWatch.load(odd, thresholds(), clock=Clock())
    assert loaded.evaluate("a")["samples"] == 1  # битая проба отброшена, живая сохранена


# --- круг опроса и файл статуса ------------------------------------------------------------------------------


async def test_probe_round_extends_registry_with_history(monkeypatch):
    probes = [
        {"name": "api", "title": "API", "state": "ok", "latency_ms": 50, "details": {}},
        {"name": "bot", "title": "Бот", "state": "down", "latency_ms": None, "details": {}},
    ]

    async def fake_probe_all(entries, *, limit_seconds=2.0):
        return probes

    monkeypatch.setattr(service_registry, "probe_all", fake_probe_all)
    w = watch()
    entries = [uptime.service_registry.ServiceEntry("api", "API", "http://127.0.0.1:1/health")]
    snap = await uptime.probe_round(entries, w)
    assert snap["overall"] == "down"
    assert w.evaluate("api")["latency"]["last_ms"] == 50
    assert w.evaluate("bot")["state"] == "down"


def test_write_and_read_status_with_stale_marking(tmp_path):
    path = tmp_path / "uptime-status.json"
    snap = watch().snapshot()
    uptime.write_status(path, snap)
    fresh = uptime.read_status(path, stale_after=300)
    assert fresh is not None and fresh["stale"] is False and fresh["age_seconds"] >= 0
    old = datetime.now(UTC).timestamp() - 3600
    os.utime(path, (old, old))
    stale = uptime.read_status(path, stale_after=300)
    assert stale is not None and stale["stale"] is True and stale["age_seconds"] >= 3600


def test_read_status_returns_none_on_missing_corrupt_or_foreign_schema(tmp_path):
    assert uptime.read_status(tmp_path / "нет.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("битое", encoding="utf-8")
    assert uptime.read_status(bad) is None
    foreign = tmp_path / "foreign.json"
    foreign.write_text(json.dumps({"schema_version": "9.9"}), encoding="utf-8")
    assert uptime.read_status(foreign) is None


# --- роут статус-страницы -------------------------------------------------------------------------------------


def _client(tmp_path, *, status_path=None, registry=(), owner=True):
    app = FastAPI()
    app.include_router(uptime_route.router)
    app.state.uptime_status_path = status_path
    app.state.service_registry = list(registry)

    async def fake_auth():
        return AuthContext(
            principal_id=uuid.uuid4(),
            principal_kind=PrincipalKind.owner if owner else PrincipalKind.run,
            owner_id=uuid.uuid4() if owner else None,
        )

    app.dependency_overrides[authenticate] = fake_auth

    async def on_error(request, err):
        return error_response(request, err)

    app.add_exception_handler(SwarmError, on_error)
    return TestClient(app)


def test_route_serves_status_file(tmp_path):
    path = tmp_path / "uptime-status.json"
    uptime.write_status(path, watch().snapshot())
    resp = _client(tmp_path, status_path=path).get("/api/uptime")
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["overall"] == "no_data" and body["stale"] is False


def test_route_without_registry_and_file_is_honest_not_configured(tmp_path):
    resp = _client(tmp_path).get("/api/uptime")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"schema_version": uptime.SCHEMA_VERSION, "configured": False,
                    "overall": "no_data", "services": []}


def test_route_falls_back_to_live_probe_without_history(tmp_path):
    entries = [service_registry.ServiceEntry("api", "API", "http://127.0.0.1:9/health")]  # порт закрыт
    resp = _client(tmp_path, registry=entries).get("/api/uptime")
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is True and body["history"] is False
    assert body["services"][0]["state"] == "down" and body["overall"] == "down"


def test_route_is_owner_only(tmp_path):
    resp = _client(tmp_path, owner=False).get("/api/uptime")
    assert resp.status_code == 403
