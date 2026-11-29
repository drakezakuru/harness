from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from swarmdeck.core.models.artifacts import ArtifactRow
from swarmdeck.services.selfreview import (
    collect_snapshot,
    render_report,
    store_artifact,
)
from swarmdeck.testing.factories import make_attempt, make_operation, make_task

pytestmark = pytest.mark.pg

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def _result(reason: str) -> dict:
    return {
        "summary": "итог",
        "reason": reason,
        "limitations": [],
        "artifact_ids": [],
        "test_result_ids": [],
    }


async def _task(conn, *, state: str, reason: str | None, updated_at: datetime, role: str = "coder") -> uuid.UUID:
    outcomes = {"failed": "failed", "cancelled": "cancelled", "done": "completed"}
    task_id = await make_task(
        conn,
        role=role,
        state=state,
        goal=f"Синтетическая {state}",
        created_at=updated_at - timedelta(hours=1),
        updated_at=updated_at,
        result_outcome=outcomes.get(state),
    )
    if reason is not None:
        await conn.execute(
            text("UPDATE tasks SET result = CAST(:result AS jsonb) WHERE id = :task_id"),
            {"result": json.dumps(_result(reason), ensure_ascii=False), "task_id": task_id},
        )
    return task_id


async def _usage(
    conn,
    *,
    task_id: uuid.UUID,
    cost: str | None,
    pending: str = "0",
    occurred_at: datetime = NOW - timedelta(hours=3),
    model: str = "model-a",
    role: str = "coder",
) -> None:
    operation_id = await make_operation(conn, task_id=task_id)
    attempt_id = await make_attempt(conn, operation_id)
    event_id = uuid.uuid4()
    await conn.execute(
        text(
            "INSERT INTO usage_events (event_id, event_key, entry_kind, accounting_revision, "
            "attempt_id, operation_id, task_id, service, model, agent_role, purpose, kind, paid, "
            "outcome, sent, cost_usd, cost_basis, occurred_at, observed_at) VALUES "
            "(:event_id, :event_key, 'attempt_final', 1, :attempt_id, :operation_id, :task_id, "
            "'gateway', :model, :role, 'task', 'llm_request', true, 'success', 'yes', :cost, "
            "'provider_reported', :occurred_at, :occurred_at)"
        ),
        {
            "event_id": event_id,
            "event_key": f"test:{event_id}",
            "attempt_id": attempt_id,
            "operation_id": operation_id,
            "task_id": task_id,
            "model": model,
            "role": role,
            "cost": Decimal(cost) if cost is not None else None,
            "occurred_at": occurred_at,
        },
    )
    await conn.execute(
        text(
            "INSERT INTO usage_settlements (attempt_id, initial_event_id, latest_event_id, "
            "accounting_revision, effective_cost_usd, pending_liability_usd, service, model, "
            "agent_role, purpose, kind, paid, outcome, initial_sent, cost_basis, occurred_at, "
            "effective_cost_at, observed_at) VALUES "
            "(:attempt_id, :event_id, :event_id, 1, :cost, :pending, 'gateway', :model, :role, "
            "'task', 'llm_request', true, 'success', 'yes', 'provider_reported', :occurred_at, "
            ":cost_at, :occurred_at)"
        ),
        {
            "attempt_id": attempt_id,
            "event_id": event_id,
            "cost": Decimal(cost) if cost is not None else None,
            "pending": Decimal(pending),
            "model": model,
            "role": role,
            "occurred_at": occurred_at,
            "cost_at": occurred_at if cost is not None else None,
        },
    )


async def test_collect_snapshot_counts_failed_cancelled_and_cost(owner_engine, sessionmaker) -> None:
    async with owner_engine.begin() as conn:
        failed_id = await _task(conn, state="failed", reason="Timeout after 600s", updated_at=NOW - timedelta(hours=2))
        cancelled_id = await _task(
            conn, state="cancelled", reason="Отменено владельцем.", updated_at=NOW - timedelta(hours=1), role="finder"
        )
        done_id = await _task(conn, state="done", reason=None, updated_at=NOW - timedelta(hours=4))
        await _task(conn, state="failed", reason="429 rate limit", updated_at=NOW - timedelta(days=10))
        await _usage(conn, task_id=failed_id, cost="0.50")
        await _usage(conn, task_id=done_id, cost="1.25", model="model-b", role="researcher")
        await _usage(conn, task_id=cancelled_id, cost=None, pending="0.20")

    async with sessionmaker() as session:
        snapshot = await collect_snapshot(session, now=NOW, days=7)

    assert snapshot.tasks_created == 3  # задача вне окна не считается
    assert snapshot.tasks_done == 1
    assert snapshot.failed_count == 1
    assert snapshot.cancelled_count == 1
    assert snapshot.failed[0].reason == "Timeout after 600s"
    assert snapshot.cancelled[0].reason == "Отменено владельцем."
    assert snapshot.failed_cost_usd == Decimal("0.50")
    assert snapshot.total_cost_usd == Decimal("1.75")
    assert snapshot.pending_liability_usd == Decimal("0.20")
    assert snapshot.unknown_cost_calls == 1
    assert snapshot.cost_by_model[0].key == "model-b"
    assert snapshot.cost_by_model[0].cost_usd == Decimal("1.25")
    assert snapshot.runs == {}

    report = render_report(snapshot)
    assert "Timeout after 600s" in report
    assert "Отменено владельцем." in report
    assert "$1.75" in report
    numbers = re.findall(r"^(\d+)\. \*\*", report, flags=re.MULTILINE)
    assert 3 <= len(numbers) <= 5


async def test_store_artifact_writes_row_and_blob(sessionmaker, tmp_path) -> None:
    owner = uuid.uuid4()
    artifact_dir = tmp_path / "artifacts"
    artifact_id = await store_artifact(
        sessionmaker,
        content="# Self-review\n\nтест артефакта\n".encode(),
        owner_id=owner,
        created_by=owner,
        artifact_dir=str(artifact_dir),
    )
    assert artifact_id is not None
    async with sessionmaker() as session:
        row = await session.get(ArtifactRow, uuid.UUID(artifact_id))
    assert row is not None
    assert row.owner_id == owner
    assert row.mime_type == "text/markdown"
    assert row.classification == "owner_private"
    assert row.state == "available"
    assert any(path.is_file() for path in artifact_dir.rglob("*"))
