"""Метрики ролей (services/metrics.py): rework reviewer'а, hit-rate scout'а, латентность uptime,
«нет данных» честно, приёмник samples (интерфейс подачи ролей волн 1/3), запись metrics.json.

DB-часть (PostgreSQL) помечена `pg`: ревью-вердикты, кандидаты скаута и ключи хранилища читаются
из настоящих таблиц.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from swarmdeck.core.db import transaction
from swarmdeck.services import metrics

NOW = datetime(2026, 10, 17, 12, 0, 0, tzinfo=UTC)


def review(state, *, round_=0, rework_of=None):
    return {"state": state, "round": round_, "rework_of": rework_of}


# --- rework-доля reviewer'а (чистая логика, фейковый журнал) ---------------------------------------------------


def test_rework_ratio_from_fake_journal():
    records = [
        review("accepted"),
        review("accepted"),
        review("rejected"),
        review("superseded"),   # исходный отчёт заменён доработанным → уходил на доработку
        review("pending"),      # ещё не решён — в знаменатель не идёт
        review("skipped"),      # ревью не требовалось
        review("accepted", rework_of="x"),  # дочерняя доработка — не считается второй раз
    ]
    metric = metrics.reviewer_rework(records)
    assert metric.status == "ok" and metric.value == 0.25 and metric.sample_size == 4
    assert metric.details["reworked"] == 1 and metric.details["rework_children"] == 1
    assert metric.details["by_state"] == {"accepted": 2, "rejected": 1, "superseded": 1,
                                          "pending": 1, "skipped": 1}


def test_rework_state_and_positive_round_count_as_reworked():
    metric = metrics.reviewer_rework([review("rework"), review("exhausted", round_=1)])
    assert metric.status == "ok" and metric.value == 1.0 and metric.details["reworked"] == 2


def test_rework_ratio_without_decided_reviews_is_honest_no_data():
    metric = metrics.reviewer_rework([review("pending"), review("skipped")])
    assert metric.status == "no_data" and metric.value is None
    assert "решённых ревью" in metric.reason
    assert metrics.reviewer_rework([]).status == "no_data"


# --- hit-rate scout'а -----------------------------------------------------------------------------------------


def test_scout_hit_rate_counts_only_decided():
    metric = metrics.scout_hit_rate(["accepted", "accepted", "ignored", "new", "new"])
    assert metric.status == "ok" and metric.value == round(2 / 3, 4)
    assert metric.sample_size == 3 and metric.details["by_status"]["new"] == 2


def test_scout_hit_rate_without_decisions_is_no_data():
    metric = metrics.scout_hit_rate(["new"])
    assert metric.status == "no_data" and metric.value is None


# --- латентность uptime ---------------------------------------------------------------------------------------


def uptime_payload(services):
    return {"schema_version": "0.1", "overall": "degraded", "services": services}


def test_uptime_latency_takes_worst_p95_and_lists_degraded():
    payload = uptime_payload([
        {"name": "api", "state": "ok", "samples": 20, "latency": {"p95_ms": 120.0, "avg_ms": 60.0}},
        {"name": "bot", "state": "degraded", "samples": 20, "latency": {"p95_ms": 900.0, "avg_ms": 300.0}},
    ])
    metric = metrics.uptime_latency(payload)
    assert metric.status == "ok" and metric.value == 900.0 and metric.unit == "ms"
    assert metric.details["degraded"] == ["bot"] and metric.details["services"]["api"]["p95_ms"] == 120.0


def test_uptime_latency_without_payload_or_measurements_is_no_data():
    assert metrics.uptime_latency(None).status == "no_data"
    empty = uptime_payload([{"name": "api", "state": "down", "samples": 3, "latency": {"p95_ms": None}}])
    metric = metrics.uptime_latency(empty)
    assert metric.status == "no_data" and "латентности" in metric.reason


# --- доля живых ключей vault -----------------------------------------------------------------------------------


def test_vault_live_share_from_pool_counts():
    metric = metrics.vault_live_share({"healthy": 3, "dead": 1, "unverified": 0})
    assert metric.status == "ok" and metric.value == 0.75 and metric.sample_size == 4
    assert metrics.vault_live_share({}).status == "no_data"


# --- приёмник samples: подающий интерфейс и честное «нет данных» -------------------------------------------------


def test_samples_roundtrip_and_filters(tmp_path):
    path = tmp_path / "samples.jsonl"
    metrics.record_integrator_build(path, 42.5, at=NOW)
    metrics.record_integrator_build(path, 57.5, at=NOW)
    metrics.record_qa_run(path, 120.0, passed=100, failed=2, at=NOW)
    metrics.record_vault_pool(path, 4, 5, at=NOW)
    old = NOW - timedelta(days=30)
    metrics.record_integrator_build(path, 999.0, at=old)  # вне окна

    builds, skipped = metrics.read_samples(path, "integrator.build", since=NOW - timedelta(days=7))
    assert skipped == 0 and [s["value"] for s in builds] == [42.5, 57.5]
    everything, _ = metrics.read_samples(path)
    assert len(everything) == 5


def test_samples_tolerate_corrupt_lines_but_count_them(tmp_path):
    path = tmp_path / "samples.jsonl"
    metrics.record_integrator_build(path, 10.0, at=NOW)
    with path.open("a", encoding="utf-8") as fh:
        fh.write("{ битая строка\n")
        fh.write(json.dumps({"name": "integrator.build"}) + "\n")  # без value
    samples, skipped = metrics.read_samples(path, "integrator.build")
    assert len(samples) == 1 and skipped == 2


def test_sample_validation_rejects_garbage(tmp_path):
    path = tmp_path / "samples.jsonl"
    for bad_call in (
        lambda: metrics.record_sample(path, "Плохое Имя", 1.0),
        lambda: metrics.record_sample(path, "ok.name", float("nan")),
        lambda: metrics.record_sample(path, "ok.name", True),
        lambda: metrics.record_integrator_build(path, -1),
        lambda: metrics.record_qa_run(path, 5, passed=-1),
        lambda: metrics.record_vault_pool(path, 3, 2),  # alive > total
    ):
        with pytest.raises(ValueError):
            bad_call()


# --- сборка отчёта: «нет данных» честно ------------------------------------------------------------------------


async def test_collect_without_sources_reports_no_data_everywhere():
    report = await metrics.collect_metrics(now=NOW)
    assert report["schema_version"] == "0.1"
    assert report["generated_at"] == "2026-10-17T12:00:00.000000Z"
    assert report["window_seconds"] == 7 * 24 * 3600
    expected = {metrics.M_REVIEWER_REWORK, metrics.M_SCOUT_HIT_RATE, metrics.M_UPTIME_LATENCY,
                metrics.M_INTEGRATOR_BUILD, metrics.M_QA_RUN, metrics.M_VAULT_LIVE}
    assert set(report["metrics"]) == expected
    for name, metric in report["metrics"].items():
        assert metric["status"] == "no_data", name
        assert metric["value"] is None and metric["reason"], name  # причина обязательна


async def test_collect_from_store_feeds_wave13_metrics(tmp_path):
    store = tmp_path / "samples.jsonl"
    metrics.record_integrator_build(store, 30.0, at=NOW)
    metrics.record_integrator_build(store, 60.0, at=NOW)
    metrics.record_qa_run(store, 90.0, passed=10, failed=0, at=NOW)
    metrics.record_vault_pool(store, 7, 10, at=NOW)
    report = await metrics.collect_metrics(store_path=store, now=NOW)
    build = report["metrics"][metrics.M_INTEGRATOR_BUILD]
    assert build["status"] == "ok" and build["value"] == 45.0 and build["sample_size"] == 2
    assert build["details"]["max"] == 60.0
    qa = report["metrics"][metrics.M_QA_RUN]
    assert qa["status"] == "ok" and qa["value"] == 90.0
    vault = report["metrics"][metrics.M_VAULT_LIVE]
    assert vault["status"] == "ok" and vault["value"] == 0.7
    assert vault["details"] == {"alive": 7, "total": 10}  # пул — снимок, берётся последний
    # без БД ревью и скаут остаются честными «нет данных»
    assert report["metrics"][metrics.M_REVIEWER_REWORK]["status"] == "no_data"


async def test_collect_with_uptime_payload(tmp_path):
    payload = uptime_payload([
        {"name": "api", "state": "ok", "samples": 10, "latency": {"p95_ms": 200.0, "avg_ms": 80.0}},
    ])
    report = await metrics.collect_metrics(now=NOW, uptime_status=payload)
    assert report["metrics"][metrics.M_UPTIME_LATENCY]["value"] == 200.0


def test_write_metrics_roundtrip_is_atomic_json(tmp_path):
    path = tmp_path / "nested" / "metrics.json"
    metric = metrics.scout_hit_rate(["accepted", "ignored"])
    report = metrics.report_payload({metric.name: metric}, now=NOW)
    metrics.write_metrics(path, report)
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["metrics"]["scout.hit_rate"]["value"] == 0.5
    assert loaded["schema_version"] == "0.1" and "generated_at" in loaded


# --- PostgreSQL: метрики из настоящих таблиц --------------------------------------------------------------------


@pytest.mark.pg
async def test_db_metrics_from_real_tables(sessionmaker, owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        for state in ("accepted", "accepted", "superseded", "rejected"):
            session.add(TaskRow(state))
        session.add(ScoutRow("a/one", "accepted"))
        session.add(ScoutRow("a/two", "ignored"))
        session.add(ScoutRow("a/three", "new"))
        for health in ("healthy", "healthy", "dead"):
            session.add(CredentialRow(health))
    async with transaction(sessionmaker) as session:
        report = await metrics.collect_metrics(session, now=NOW)
    rework = report["metrics"][metrics.M_REVIEWER_REWORK]
    assert rework["status"] == "ok" and rework["value"] == 0.25 and rework["sample_size"] == 4
    hit = report["metrics"][metrics.M_SCOUT_HIT_RATE]
    assert hit["status"] == "ok" and hit["value"] == 0.5 and hit["sample_size"] == 2
    vault = report["metrics"][metrics.M_VAULT_LIVE]
    assert vault["status"] == "ok" and vault["value"] == round(2 / 3, 4)


@pytest.mark.pg
async def test_db_metrics_on_empty_base_are_honest_no_data(sessionmaker):
    async with transaction(sessionmaker) as session:
        report = await metrics.collect_metrics(session, now=NOW)
    assert report["metrics"][metrics.M_REVIEWER_REWORK]["status"] == "no_data"
    assert report["metrics"][metrics.M_SCOUT_HIT_RATE]["status"] == "no_data"
    vault = report["metrics"][metrics.M_VAULT_LIVE]
    assert vault["status"] == "no_data" and "добытых ключей" in vault["reason"]


def TaskRow(review_state: str):
    """Задача роли researcher с вердиктом ревью в params (как пишет services/reviews.py)."""
    from swarmdeck.core.models.core import Task

    task_id = uuid.uuid4()
    return Task(
        id=task_id, root_id=task_id, role="researcher", source="owner", goal="тест метрик",
        created_by=uuid.uuid4(), state="done", result_outcome="completed",
        params={"review": {"state": review_state, "round": 0}},
    )


def ScoutRow(full_name: str, status: str):
    from swarmdeck.core.models.royal import ScoutCandidate

    return ScoutCandidate(id=uuid.uuid4(), full_name=full_name, url=f"https://github.com/{full_name}",
                          description="тест", stars=100, status=status)


def CredentialRow(health: str):
    from swarmdeck.core.models.credentials import CredentialRow

    return CredentialRow(credential_id=uuid.uuid4(), provider="test-provider", zone="harvested",
                         kind="api_key", label="тест", health=health)
