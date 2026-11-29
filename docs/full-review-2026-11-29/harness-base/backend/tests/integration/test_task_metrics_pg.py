"""Метрики задач на реальной схеме PostgreSQL (L8-METRICS).

Прогон двух задач даёт две записи `task_metrics` со всеми полями; метрики пишутся и для
проваленных/отменённых; агрегаты по классу/модели/режиму считаются SQL-запросом и сверяются
с прямым SQL. Неизвестные токены/цена не превращаются в ноль.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select, text, update

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator, FixedServiceAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.artifacts import ArtifactRow
from swarmdeck.core.models.core import AgentRun, Task, TaskWait
from swarmdeck.core.models.task_metrics import TaskMetricsRow
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.services import agent_events, task_metrics, tasks
from swarmdeck.testing.factories import digest, make_attempt, make_operation, make_run, make_task
from swarmdeck.testing.runs import make_dispatch_ready, start_run

pytestmark = pytest.mark.pg

REQUIRED_FIELDS = (
    "steps", "tokens_in", "tokens_out", "cost_usd", "wall_clock_sec", "coordination_sec",
    "artifact_bytes",
)
CODE_PARAMS = json.dumps({"class": "code"})  # factories пишут сырым SQL: jsonb — строкой


async def seed_usage(
    session,
    task_id: uuid.UUID,
    *,
    model: str | None = "own/gpt-6.1-sol",
    tokens_in: int | None = 100,
    tokens_out: int | None = 50,
    cost: str | None = "0.02",
    occurred_at: datetime | None = None,
) -> None:
    """Один посчитанный вызов: событие attempt_final + его effective-проекция (как record_attempt_final)."""
    conn = await session.connection()
    operation_id = await make_operation(conn, task_id=task_id, kind="llm")
    attempt_id = await make_attempt(conn, operation_id)
    moment = occurred_at or datetime.now(UTC)
    event_id = uuid.uuid4()
    amount = None if cost is None else Decimal(cost)
    session.add(UsageEventRow(
        event_id=event_id, event_key=f"test:{uuid.uuid4()}", entry_kind="attempt_final",
        accounting_revision=1, attempt_id=attempt_id, operation_id=operation_id, task_id=task_id,
        service="test-service", model=model, purpose="task", kind="llm_request", paid=True,
        outcome="success", sent="yes", tokens_in=tokens_in, tokens_out=tokens_out,
        cost_usd=amount, cost_basis="unknown" if amount is None else "provider_reported",
        occurred_at=moment,
    ))
    session.add(UsageSettlement(
        attempt_id=attempt_id, initial_event_id=event_id, latest_event_id=event_id,
        accounting_revision=1, service="test-service", model=model, purpose="task",
        kind="llm_request", paid=True, outcome="success", initial_sent="yes",
        tokens_in=tokens_in, tokens_out=tokens_out, effective_cost_usd=amount,
        effective_cost_at=None if amount is None else moment,
        cost_basis="unknown" if amount is None else "provider_reported",
        occurred_at=moment, observed_at=moment,
    ))
    await session.flush()


async def seed_artifact(session, task_id: uuid.UUID, size: int) -> None:
    row = ArtifactRow(
        artifact_id=uuid.uuid4(), owner_id=uuid.uuid4(), created_by=uuid.uuid4(),
        task_id=task_id, content_digest=digest(f"artifact-{task_id}-{size}"), bytes=size,
        mime_type="text/plain", classification="model_safe", state="staged",
        storage_key=f"test/{uuid.uuid4()}",
    )
    session.add(row)
    await session.flush()
    row.state = "available"
    await session.flush()


async def seed_steps(session, task_id: uuid.UUID, count: int) -> None:
    for seq in range(1, count + 1):
        await agent_events.append(session, task_id=task_id, seq=seq, kind="step", summary=f"шаг {seq}")


async def seed_run(session, conn, task_id: uuid.UUID, *, started_at: datetime) -> None:
    """Запуск с управляемым временем старта (очередь до запуска = координация)."""
    await make_run(conn, task_id)
    await session.execute(update(AgentRun).where(AgentRun.task_id == task_id).values(issued_at=started_at))


async def record(session, task_id: uuid.UUID, *, now: datetime) -> bool:
    task = await session.get(Task, task_id)
    assert task is not None
    return await task_metrics.record_task_metrics(session, task, now=now)


# --- две задачи → две записи со всеми полями ----------------------------------------------------


async def test_two_tasks_give_two_records_with_all_fields(sessionmaker, owner_sessionmaker):
    holder = uuid.uuid4()
    await make_dispatch_ready(sessionmaker, holder)
    run_a = await start_run(sessionmaker, goal="Задача A", holder_id=holder, prepare_dispatch=False)
    run_b = await start_run(sessionmaker, goal="Задача B", holder_id=holder, prepare_dispatch=False)
    now = datetime.now(UTC)
    async with transaction(owner_sessionmaker) as session:
        task_a = uuid.UUID(run_a.task_id)
        task_b = uuid.UUID(run_b.task_id)
        await session.execute(update(Task).where(Task.id == task_a).values(created_at=now - timedelta(seconds=120)))
        await session.execute(update(AgentRun).where(AgentRun.task_id == task_a).values(issued_at=now - timedelta(seconds=100)))
        session.add(TaskWait(
            wait_id=uuid.uuid4(), task_id=task_a, generation=1, reason="children",
            completion_policy="all_terminal", satisfied=True,
            created_at=now - timedelta(seconds=90), satisfied_at=now - timedelta(seconds=60),
        ))
        await seed_steps(session, task_a, 2)
        await agent_events.append(session, task_id=task_a, seq=3, kind="tool", tool="bash", summary="инструмент")
        await seed_usage(session, task_a, tokens_in=100, tokens_out=50, cost="0.02", occurred_at=now - timedelta(seconds=80))
        await seed_artifact(session, task_a, 1234)
        await session.execute(update(Task).where(Task.id == task_b).values(created_at=now - timedelta(seconds=60)))
        await session.execute(update(AgentRun).where(AgentRun.task_id == task_b).values(issued_at=now - timedelta(seconds=55)))
    async with transaction(sessionmaker) as session:
        snapshot_a = await tasks.get_task_snapshot(session, run_a.task_id)
        await tasks.finish_task(
            session, run_a.task_id, run_id=run_a.run_id, run_token=run_a.run_token,
            expected_revision=snapshot_a.revision, outcome="completed", summary="Готово",
        )
        snapshot_b = await tasks.get_task_snapshot(session, run_b.task_id)
        await tasks.fail_task(session, run_b.task_id, expected_revision=snapshot_b.revision, reason="timeout")
    async with transaction(sessionmaker) as session:
        rows = (await session.execute(select(TaskMetricsRow))).scalars().all()
    assert len(rows) == 2
    by_task = {str(row.task_id): row for row in rows}
    row_a = by_task[run_a.task_id]
    row_b = by_task[run_b.task_id]
    for row in rows:
        for field in REQUIRED_FIELDS:
            assert getattr(row, field) is not None, f"{field} отсутствует в записи"
    assert row_a.state == "done" and row_a.outcome == "completed"
    assert row_a.first_attempt is True and row_a.retries == 0
    assert row_a.task_class == "researcher" and row_a.role == "researcher"
    assert row_a.mode == "single" and row_a.children == 0
    assert row_a.steps == 2  # tool-событие шагом не считается
    assert row_a.tokens_in == 100 and row_a.tokens_out == 50
    assert row_a.cost_usd == Decimal("0.02") and row_a.cost_known is True and row_a.usage_calls == 1
    assert row_a.model == "own/gpt-6.1-sol"
    assert row_a.artifact_bytes == 1234
    assert 110 <= row_a.wall_clock_sec <= 150
    assert 40 <= row_a.coordination_sec <= 80  # 20 с очереди + 30 с хендофф-ожидания
    assert row_a.coordination_sec < row_a.wall_clock_sec
    assert row_b.state == "failed" and row_b.outcome == "failed"
    assert row_b.steps == 0 and row_b.tokens_in == 0 and row_b.tokens_out == 0
    assert row_b.cost_usd == Decimal(0) and row_b.cost_known is True and row_b.usage_calls == 0
    assert row_b.artifact_bytes == 0 and row_b.model is None
    assert 50 <= row_b.wall_clock_sec <= 90
    assert 0 <= row_b.coordination_sec <= 25  # только очередь до запуска


async def test_failed_finish_and_cancel_are_recorded(sessionmaker, owner_sessionmaker):
    holder = uuid.uuid4()
    await make_dispatch_ready(sessionmaker, holder)
    run = await start_run(sessionmaker, goal="Провал агента", holder_id=holder, prepare_dispatch=False)
    async with transaction(sessionmaker) as session:
        snapshot = await tasks.get_task_snapshot(session, run.task_id)
        await tasks.finish_task(
            session, run.task_id, run_id=run.run_id, run_token=run.run_token,
            expected_revision=snapshot.revision, outcome="failed", summary="Не вышло", reason="источник умер",
        )
        created = await tasks.create_task(session, goal="Отмена владельцем", created_by=uuid.uuid4())
        await tasks.cancel_task(session, created.task_id, expected_revision=created.revision)
    async with transaction(sessionmaker) as session:
        rows = {str(row.task_id): row for row in (await session.execute(select(TaskMetricsRow))).scalars().all()}
    assert len(rows) == 2
    failed = rows[run.task_id]
    assert failed.state == "failed" and failed.outcome == "failed"
    cancelled = rows[created.task_id]
    assert cancelled.state == "cancelled" and cancelled.outcome == "cancelled"
    assert cancelled.coordination_sec == pytest.approx(cancelled.wall_clock_sec)  # не начиналась — всё ожидание
    for row in rows.values():
        for field in REQUIRED_FIELDS:
            assert getattr(row, field) is not None, field


# --- SQL-агрегаты: класс, модель, сравнение режимов ----------------------------------------------


async def seeded_class_tasks(owner_sessionmaker) -> datetime:
    """Пять терминальных задач класса code (разные модели/режимы/ретраи) + одна research."""
    now = datetime.now(UTC)
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        t1 = await make_task(conn, role="coder", state="done", result_outcome="completed",
                             params=CODE_PARAMS, created_at=now - timedelta(seconds=100))
        await seed_run(session, conn, t1, started_at=now - timedelta(seconds=80))
        await seed_steps(session, t1, 3)
        await seed_usage(session, t1, model="model/m1", tokens_in=1000, tokens_out=200, cost="0.10")
        await seed_artifact(session, t1, 500)
        t2 = await make_task(conn, role="coder", state="failed", result_outcome="failed",
                             params=CODE_PARAMS, created_at=now - timedelta(seconds=80))
        await seed_run(session, conn, t2, started_at=now - timedelta(seconds=70))
        await seed_usage(session, t2, model="model/m1", tokens_in=500, tokens_out=100, cost="0.05")
        t3 = await make_task(conn, role="coder", state="done", result_outcome="completed",
                             params=CODE_PARAMS, created_at=now - timedelta(seconds=120))
        await seed_run(session, conn, t3, started_at=now - timedelta(seconds=90))
        await make_task(conn, parent_id=t3, root_id=t3, role="coder", state="done", result_outcome="completed")
        await seed_usage(session, t3, model="model/m2", tokens_in=2000, tokens_out=400, cost="0.20")
        t4 = await make_task(conn, role="coder", state="failed", result_outcome="failed",
                             params=CODE_PARAMS, retry_of=t2, retry_count=1,
                             created_at=now - timedelta(seconds=60))
        await seed_run(session, conn, t4, started_at=now - timedelta(seconds=55))
        await make_task(conn, role="researcher", state="done", result_outcome="completed",
                        created_at=now - timedelta(seconds=40))
    return now


async def test_aggregates_by_class_model_and_mode_match_direct_sql(sessionmaker, owner_sessionmaker):
    now = await seeded_class_tasks(owner_sessionmaker)
    async with transaction(sessionmaker) as session:
        tasks_rows = (await session.execute(select(Task).where(Task.state.in_(("done", "failed"))))).scalars().all()
        for task in tasks_rows:
            if task.parent_id is None:
                assert await task_metrics.record_task_metrics(session, task, now=now)
        by_class = await task_metrics.aggregate_task_metrics(session, group_by="class")
        by_model = await task_metrics.aggregate_task_metrics(session, group_by="model")
        modes = await task_metrics.aggregate_task_metrics(session, group_by="class_mode", task_class="code")
        direct = (await session.execute(text(
            "SELECT task_class, count(*) AS tasks, "
            "count(*) FILTER (WHERE state = 'done' AND outcome IN ('completed','partial')) AS solved, "
            "count(*) FILTER (WHERE state = 'failed') AS failed, "
            "count(*) FILTER (WHERE first_attempt) AS first_attempts, "
            "count(*) FILTER (WHERE first_attempt AND state = 'done' AND outcome IN ('completed','partial')) AS solved_first, "
            "sum(cost_usd) FILTER (WHERE cost_known) AS cost_total, "
            "sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, "
            "sum(wall_clock_sec) AS wall_total, sum(coordination_sec) AS coord_total, "
            "sum(artifact_bytes) AS artifact_bytes, sum(steps) AS steps "
            "FROM task_metrics GROUP BY task_class ORDER BY task_class"
        ))).mappings().all()
    assert [row["task_class"] for row in by_class] == ["code", "researcher"]
    code = by_class[0]
    assert code["tasks"] == 4 and code["solved"] == 2 and code["failed"] == 2
    assert code["first_attempts"] == 3 and code["solved_first"] == 2
    assert code["pass_at_1"] == round(2 / 3, 4)  # ретрай t4 в pass@1 не входит
    assert code["success_rate"] == 0.5
    assert code["cost_total_usd"] == 0.35 and code["cost_per_solved_usd"] == 0.175
    assert code["tokens_in_total"] == 3500 and code["tokens_out_total"] == 700
    assert code["wall_clock_avg_sec"] == 90.0  # (100+80+120+60)/4
    assert code["coordination_share"] == round(65 / 360, 4)  # (20+10+30+5)/(100+80+120+60)
    assert code["artifact_bytes_total"] == 500 and code["steps_total"] == 3
    research = by_class[1]
    assert research["tasks"] == 1 and research["pass_at_1"] == 1.0
    assert research["cost_total_usd"] == 0.0 and research["cost_per_solved_usd"] == 0.0
    assert research["coordination_share"] == 1.0  # без запуска всё время — ожидание
    direct_code = next(row for row in direct if row["task_class"] == "code")
    assert code["tasks"] == direct_code["tasks"]
    assert code["solved"] == direct_code["solved"]
    assert code["pass_at_1"] == round(direct_code["solved_first"] / direct_code["first_attempts"], 4)
    assert code["cost_total_usd"] == float(direct_code["cost_total"])
    assert code["tokens_in_total"] == direct_code["tokens_in"]
    assert code["coordination_share"] == round(direct_code["coord_total"] / direct_code["wall_total"], 4)
    models = {row["model"]: row for row in by_model}
    assert set(models) == {"model/m1", "model/m2", "—"}
    assert models["model/m1"]["tasks"] == 2 and models["model/m1"]["cost_total_usd"] == 0.15
    assert models["model/m2"]["tasks"] == 1 and models["model/m2"]["tokens_in_total"] == 2000
    assert models["—"]["tasks"] == 2  # t4 (ретрай без вызовов) и t5
    single = next(row for row in modes if row["mode"] == "single")
    multi = next(row for row in modes if row["mode"] == "multi")
    assert single["tasks"] == 3 and single["pass_at_1"] == 0.5
    assert multi["tasks"] == 1 and multi["pass_at_1"] == 1.0 and multi["solved"] == 1
    assert multi["cost_per_solved_usd"] == 0.20


async def test_model_slice_tracks_gpt_6_1_sol_after_default_change(sessionmaker, owner_sessionmaker):
    """Поколение 2: после смены дефолта срез по модели атрибутирует расход/токены own/gpt-6.1-sol."""
    now = datetime.now(UTC)
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        task_id = await make_task(conn, role="coder", state="done", result_outcome="completed",
                                  params=CODE_PARAMS, created_at=now - timedelta(seconds=30))
        await seed_run(session, conn, task_id, started_at=now - timedelta(seconds=25))
        await seed_usage(session, task_id, model="own/gpt-6.1-sol",
                         tokens_in=120, tokens_out=60, cost="0.03")
    async with transaction(sessionmaker) as session:
        assert await record(session, task_id, now=now)
        by_model = await task_metrics.aggregate_task_metrics(session, group_by="model")
    sol = next(row for row in by_model if row["model"] == "own/gpt-6.1-sol")
    assert sol["tasks"] == 1 and sol["solved"] == 1 and sol["pass_at_1"] == 1.0
    assert sol["tokens_in_total"] == 120 and sol["tokens_out_total"] == 60
    assert sol["cost_total_usd"] == 0.03 and sol["cost_per_solved_usd"] == 0.03


async def test_report_for_panel_has_all_slices(sessionmaker, owner_sessionmaker):
    now = await seeded_class_tasks(owner_sessionmaker)
    async with transaction(sessionmaker) as session:
        for task in (await session.execute(select(Task).where(Task.parent_id.is_(None)))).scalars().all():
            await task_metrics.record_task_metrics(session, task, now=now)
        report = await task_metrics.collect_task_metrics(session, now=now, days=30)
        filtered = await task_metrics.collect_task_metrics(session, now=now, days=30, task_class="code")
    assert report["schema_version"] == task_metrics.SCHEMA_VERSION
    assert report["window_days"] == 30
    assert {row["task_class"] for row in report["by_class"]} == {"code", "researcher"}
    assert report["by_model"] and report["by_class_mode"]
    assert report["by_class_model"]
    assert {row["task_class"] for row in filtered["by_class"]} == {"code"}
    assert all(row["task_class"] == "code" for row in filtered["by_class_mode"])
    assert all(row["task_class"] == "code" for row in filtered["by_class_model"])
    code_models = {(row["task_class"], row["model"]): row for row in report["by_class_model"]}
    assert ("code", "model/m1") in code_models and ("code", "model/m2") in code_models
    m1_class_model = code_models[("code", "model/m1")]
    assert m1_class_model["tasks"] == 2 and m1_class_model["cost_total_usd"] == 0.15
    m2_class_model = code_models[("code", "model/m2")]
    assert m2_class_model["tasks"] == 1 and m2_class_model["tokens_in_total"] == 2000
    assert ("code", "—") in code_models  # задача без вызовов (t4-ретрай) — честный «нет модели»
    comparison = {entry["task_class"]: entry for entry in report["mode_comparison"]}
    assert set(comparison) == {"code", "researcher"}
    code_modes = comparison["code"]
    assert code_modes["single"]["tasks"] == 3 and code_modes["multi"]["tasks"] == 1
    assert code_modes["single"]["pass_at_1"] == 0.5
    assert code_modes["multi"]["pass_at_1"] == 1.0
    assert code_modes["delta"]["pass_at_1"] == 0.5
    assert code_modes["delta"]["cost_per_solved_usd"] == pytest.approx(0.05)
    assert code_modes["delta"]["tokens_in_total"] == 500
    assert code_modes["delta"]["wall_clock_avg_sec"] == 40.0
    assert comparison["researcher"]["multi"] is None
    assert all(value is None for value in comparison["researcher"]["delta"].values())
    filtered_modes = {entry["task_class"] for entry in filtered["mode_comparison"]}
    assert filtered_modes == {"code"}


async def test_unknown_cost_and_tokens_are_not_faked(sessionmaker, owner_sessionmaker):
    now = datetime.now(UTC)
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        task_id = await make_task(conn, role="coder", state="done", result_outcome="completed",
                                  params=CODE_PARAMS, created_at=now - timedelta(seconds=50))
        await seed_run(session, conn, task_id, started_at=now - timedelta(seconds=45))
        await seed_usage(session, task_id, tokens_in=None, tokens_out=50, cost=None)
    async with transaction(sessionmaker) as session:
        assert await record(session, task_id, now=now)
        row = await session.get(TaskMetricsRow, task_id)
        groups = await task_metrics.aggregate_task_metrics(session, group_by="class")
    assert row.cost_usd is None and row.cost_known is False and row.usage_calls == 1
    assert row.tokens_in is None and row.tokens_out == 50
    code = groups[0]
    assert code["cost_unknown_tasks"] == 1 and code["tokens_unknown_tasks"] == 1
    assert code["cost_total_usd"] is None and code["cost_per_solved_usd"] is None


async def test_record_is_idempotent_and_rejects_non_terminal(sessionmaker, owner_sessionmaker):
    now = datetime.now(UTC)
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        done_id = await make_task(conn, state="done", result_outcome="completed",
                                  created_at=now - timedelta(seconds=10))
        queued_id = await make_task(conn, state="queued")
    async with transaction(sessionmaker) as session:
        assert await record(session, done_id, now=now) is True
        assert await record(session, done_id, now=now) is False
        with pytest.raises(ValueError):
            await record(session, queued_id, now=now)
        count = await session.scalar(select(func.count()).select_from(TaskMetricsRow))
    assert count == 1


async def test_empty_database_report_is_empty_not_faked(sessionmaker):
    async with transaction(sessionmaker) as session:
        report = await task_metrics.collect_task_metrics(session)
    assert report["by_class"] == [] and report["by_model"] == [] and report["by_class_mode"] == []
    assert report["by_class_model"] == [] and report["mode_comparison"] == []


async def test_tokens_unknown_counts_null_output_too(sessionmaker, owner_sessionmaker):
    now = datetime.now(UTC)
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        task_id = await make_task(conn, role="coder", state="done", result_outcome="completed",
                                  params=CODE_PARAMS, created_at=now - timedelta(seconds=30))
        await seed_run(session, conn, task_id, started_at=now - timedelta(seconds=25))
        await seed_usage(session, task_id, tokens_in=80, tokens_out=None, cost="0.01")
    async with transaction(sessionmaker) as session:
        assert await record(session, task_id, now=now)
        groups = await task_metrics.aggregate_task_metrics(session, group_by="class")
    code = groups[0]
    assert code["tokens_unknown_tasks"] == 1
    assert code["tokens_in_total"] == 80 and code["tokens_out_total"] is None


# --- roy-очередь: те же terminal-пути пишут метрики ----------------------------------------------


async def test_roy_queue_terminal_paths_record_metrics(sessionmaker, owner_sessionmaker):
    from swarmdeck.core.models.roy_control import RoyJobSpec
    from swarmdeck.roy_control import nodes, queue

    owner = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        node, _token = await nodes.register(
            session, name=f"metrics-{uuid.uuid4().hex[:8]}", host="127.0.0.1",
            api_base="http://127.0.0.1:8000", roles=["swarmdeck"], max_agents=4, owner_id=owner,
        )
    node_id = uuid.UUID(node["node_id"])
    async with transaction(sessionmaker) as session:
        job_ok = await queue.enqueue(session, prompt="roy успех", role="coder", owner_id=owner, params={"class": "roy-code"})
        job_stale = await queue.enqueue(session, prompt="roy потеря пульса", role="coder", owner_id=owner, params={"class": "roy-code"})
        job_cancel = await queue.enqueue(session, prompt="roy отмена", role="coder", owner_id=owner, params={"class": "roy-code"})
    async with transaction(sessionmaker) as session:
        claimed_ok = await queue.claim(session, node_id=node_id)
        claimed_stale = await queue.claim(session, node_id=node_id)
    assert claimed_ok.job is not None and claimed_stale.job is not None
    async with transaction(owner_sessionmaker) as session:
        stale_id = uuid.UUID(job_stale["job_id"])
        await session.execute(
            update(RoyJobSpec).where(RoyJobSpec.task_id == stale_id)
            .values(retry_count=2, claimed_at=datetime.now(UTC) - timedelta(minutes=30),
                    last_heartbeat_at=None)
        )
    async with transaction(sessionmaker) as session:
        await queue.complete(
            session, job_id=uuid.UUID(job_ok["job_id"]), node_id=node_id,
            lease_epoch=claimed_ok.job["lease_epoch"], state="done", result={"ok": True},
        )
        reaped = await queue.reap_stale(session, minutes=15)
        await queue.cancel(session, job_id=uuid.UUID(job_cancel["job_id"]))
        job_stop = await queue.enqueue(session, prompt="roy stop all", role="coder", owner_id=owner, params={"class": "roy-code"})
        await queue.stop_all(session)
    assert any(entry["action"] == "failed" for entry in reaped)
    async with transaction(sessionmaker) as session:
        rows = {str(row.task_id): row for row in (await session.execute(select(TaskMetricsRow))).scalars().all()}
    assert set(rows) == {job_ok["job_id"], job_stale["job_id"], job_cancel["job_id"], job_stop["job_id"]}
    ok = rows[job_ok["job_id"]]
    assert ok.state == "done" and ok.outcome == "completed"
    assert ok.task_class == "roy-code" and ok.first_attempt is True and ok.retries == 0
    assert 0 <= ok.coordination_sec <= ok.wall_clock_sec
    stale = rows[job_stale["job_id"]]
    assert stale.state == "failed" and stale.retries == 2 and stale.first_attempt is False
    cancelled = rows[job_cancel["job_id"]]
    assert cancelled.state == "cancelled" and cancelled.outcome == "cancelled"
    assert cancelled.coordination_sec == pytest.approx(cancelled.wall_clock_sec)
    stopped = rows[job_stop["job_id"]]
    assert stopped.state == "cancelled" and stopped.outcome == "cancelled"
    for row in rows.values():
        for field in REQUIRED_FIELDS:
            assert getattr(row, field) is not None, field


# --- HTTP-слой для панели -----------------------------------------------------------------------


async def test_api_task_metrics_is_owner_only(sessionmaker, owner_sessionmaker):
    now = datetime.now(UTC)
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        task_id = await make_task(conn, state="done", result_outcome="completed",
                                  params=CODE_PARAMS, created_at=now - timedelta(seconds=10))
        await seed_usage(session, task_id, cost=None, tokens_out=None)
    async with transaction(sessionmaker) as session:
        assert await record(session, task_id, now=now)
    owner = uuid.uuid4()
    app = create_app(sessionmaker, FixedOwnerAuthenticator(owner))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/task-metrics?days=7&task_class=code")
        assert response.status_code == 200
        report = response.json()
        assert report["window_days"] == 7 and report["task_class"] == "code"
        assert report["by_class"][0]["tasks"] == 1
        assert "by_model" in report and "by_class_mode" in report
        assert len(report["mode_comparison"]) == 1
        http_modes = report["mode_comparison"][0]
        assert http_modes["task_class"] == "code" and http_modes["single"]["tasks"] == 1
        assert http_modes["single"]["cost_unknown_tasks"] == 1
        assert http_modes["single"]["tokens_unknown_tasks"] == 1
        assert http_modes["single"]["tokens_out_total"] is None
        assert http_modes["multi"] is None
        assert all(value is None for value in http_modes["delta"].values())
        assert len(report["by_class_model"]) == 1
        class_model = report["by_class_model"][0]
        assert class_model["task_class"] == "code" and class_model["tasks"] == 1
        for key in ("pass_at_1", "cost_per_solved_usd", "tokens_in_total", "wall_clock_avg_sec",
                    "coordination_share", "artifact_bytes_total"):
            assert key in class_model, key
        assert response.headers["cache-control"] == "no-store"
    stranger = create_app(sessionmaker, FixedServiceAuthenticator("tester"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=stranger), base_url="http://test") as client:
        assert (await client.get("/api/task-metrics")).status_code == 403


async def test_panel_html_view_renders_real_aggregates_and_escapes(sessionmaker, owner_sessionmaker):
    now = await seeded_class_tasks(owner_sessionmaker)
    hostile_class = '<img src=x onerror="alert(1)">'
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        await make_task(conn, role="coder", state="done", result_outcome="completed",
                        params=json.dumps({"class": hostile_class}),
                        created_at=now - timedelta(seconds=15))
    async with transaction(sessionmaker) as session:
        root_tasks = (await session.execute(select(Task).where(Task.parent_id.is_(None)))).scalars().all()
        for task in root_tasks:
            await task_metrics.record_task_metrics(session, task, now=now)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/task-metrics/view?days=30")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"].startswith("text/html")
        page = response.text
        assert 'data-slice="by_class"' in page and 'data-slice="by_model"' in page
        assert 'data-slice="mode_comparison"' in page
        assert "model/m1" in page and "researcher" in page
        assert "+50.0 %" in page  # дельта pass@1 на классе code по живым SQL-агрегатам
        assert "66.7 %" in page  # pass@1 = 2/3 на классе code
        assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in page
        assert "<img" not in page and "<script>" not in page
        assert 'class="na"' in page  # режимов/значений нет — прочерк, не ноль
        assert (await client.get("/api/task-metrics/view?days=0")).status_code == 422
    stranger = create_app(sessionmaker, FixedServiceAuthenticator("tester"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=stranger), base_url="http://test") as client:
        assert (await client.get("/api/task-metrics/view")).status_code == 403
