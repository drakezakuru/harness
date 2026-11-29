"""Bounded task-linked settlement projection; no provider or production database."""
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import event

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.models.core import Task
from swarmdeck.services import budget, swarm_ops, tasks, usage
from swarmdeck.testing.factories import make_attempt, make_operation
from swarmdeck.wire.c07_usage import UsageDraft
from swarmdeck.wire.types import format_time

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=81)
OTHER = uuid.UUID(int=82)
AT = datetime(2026, 10, 8, 12, tzinfo=UTC)


async def task(sessionmaker, owner=OWNER, parent=None):
    async with sessionmaker.begin() as s:
        result = await tasks.create_task(s, goal="coverage fixture", created_by=owner, role="coder")
        ident = uuid.UUID(result.task_id)
        if parent:
            row = await s.get(Task, ident)
            row.root_id, row.parent_id, row.depth = parent, parent, 1
        return ident


def draft(op, tid, cost):
    return UsageDraft(operation_id=str(op), task_id=str(tid), run_id=None,
        credential_id=None, source_id=None, service="synthetic", account_ref=None,
        model=None, agent_role=None, purpose="task", kind="llm_request", paid=True,
        outcome="unknown" if cost is None else "success", sent="yes",
        tokens_in=None, tokens_out=None, cache_read_tokens=None, cache_write_tokens=None,
        credits=None, cost_usd=cost, cost_basis="unknown" if cost is None else "provider_reported",
        occurred_at=format_time(AT), incurred_at=None if cost is None else format_time(AT),
        source_revision="1", price_revision="1", meta={})


async def attempt(owner_engine, sessionmaker, tid, cost, *, final=True, bound="0.75"):
    async with owner_engine.begin() as conn:
        op = await make_operation(conn, task_id=tid, kind="llm", safety="remote_idempotent")
        aid = await make_attempt(conn, op, source_revision=1, price_revision=1)
    async with sessionmaker.begin() as s:
        await budget.reserve_budget(s, aid, upper_bound_usd=Decimal(bound), source_revision=1, price_revision=1)
    async with sessionmaker.begin() as s:
        await budget.mark_attempt_dispatched(s, aid)
    if final:
        async with sessionmaker.begin() as s:
            await usage.record_attempt_final(s, aid, event_key=f"final:{aid}", usage=draft(op, tid, cost), at=AT)
    return op, aid


async def read_tree(sessionmaker, tid, owner=OWNER):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(owner))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.get(f"/api/v1/royal/tasks/{tid}/tree")


@pytest.mark.parametrize("mode", ["absent", "pending", "unknown", "zero"])
async def test_no_total_completeness_inferred(owner_engine, sessionmaker, recorded_events, mode):
    tid = await task(sessionmaker)
    if mode != "absent":
        await attempt(owner_engine, sessionmaker, tid, "0" if mode == "zero" else None, final=mode != "pending")
    response = await read_tree(sessionmaker, tid)
    assert response.status_code == 200
    data = response.json()
    coverage = data["cost_coverage"]
    assert coverage == data["tree"]["cost_coverage"] == data["tree"]["branch_cost_coverage"]
    assert coverage["basis"] == "task_linked_usage_settlements"
    assert coverage["completeness"] == "incomplete"
    assert coverage["unobserved_pending_attempts"] is None
    assert coverage["observed_settlement_attempts"] == int(mode in ("unknown", "zero"))
    assert coverage["unknown_cost_attempts"] == int(mode == "unknown")
    assert Decimal(coverage["observed_pending_liability_usd"]) == (Decimal("0.75") if mode == "unknown" else 0)
    assert Decimal(coverage["known_settled_usd"]) == 0
    assert data["total_cost_usd"] == data["tree"]["cost_usd"] == 0
    if mode == "zero":
        # Real NUMERIC(24,12) values return Decimal('0E-12'), not Python int zero.
        assert coverage["known_settled_usd"] == "0.000000000000"
        assert coverage["observed_pending_liability_usd"] == "0.000000000000"
        # Exercise tiny PG amounts in both fields without float/quantization loss.
        await attempt(owner_engine, sessionmaker, tid, "0.000000000001", bound="0.000000000001")
        await attempt(owner_engine, sessionmaker, tid, None, bound="0.000000000001")
        tiny = (await read_tree(sessionmaker, tid)).json()
        for scope in [tiny["cost_coverage"], tiny["tree"]["cost_coverage"], tiny["tree"]["branch_cost_coverage"]]:
            assert scope["known_settled_usd"] == "0.000000000001"
            assert scope["observed_pending_liability_usd"] == "0.000000000001"
        assert tiny["total_cost_usd"] == tiny["tree"]["cost_usd"] == 1e-12


async def test_mixed_revision_subtree_owner_and_constant_queries(owner_engine, sessionmaker, recorded_events):
    root = await task(sessionmaker)
    child = await task(sessionmaker, parent=root)
    # Defensive owner filter even if an inconsistent imported tree links another owner.
    foreign = await task(sessionmaker, OTHER, parent=root)
    op, aid = await attempt(owner_engine, sessionmaker, root, None)
    async with sessionmaker.begin() as s:
        await usage.record_adjustment(s, aid, event_key=f"adjust:{aid}", usage=draft(op, root, "0.40"), at=AT)
    await attempt(owner_engine, sessionmaker, child, None)
    await attempt(owner_engine, sessionmaker, child, "0.10")
    await attempt(owner_engine, sessionmaker, foreign, "0.60")
    await attempt(owner_engine, sessionmaker, root, None, final=False)
    # Wide tree must not introduce one accounting query per node.
    for _ in range(15):
        await task(sessionmaker, parent=root)
    async with sessionmaker.begin() as s:
        connection = await s.connection()
        statements = []
        def observe(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
        event.listen(connection.sync_connection, "before_cursor_execute", observe)
        try:
            data = await swarm_ops.task_tree(s, root)
        finally:
            event.remove(connection.sync_connection, "before_cursor_execute", observe)
    assert len(statements) == 3  # anchor, owner-filtered tree, single grouped accounting query
    assert sum("usage_settlements" in sql for sql in statements) == 1
    assert data["total"] == 17
    assert str(foreign) not in str(data)
    assert data["total_cost_usd"] == 0.5
    c = data["cost_coverage"]
    assert Decimal(c["known_settled_usd"]) == Decimal("0.50")
    assert c["observed_settlement_attempts"] == 3  # adjustment is not a fourth attempt
    assert c["unknown_cost_attempts"] == 1
    assert Decimal(c["observed_pending_liability_usd"]) == Decimal("0.75")
    assert c["unobserved_pending_attempts"] is None and c["completeness"] == "incomplete"
    assert data["tree"]["cost_coverage"]["observed_settlement_attempts"] == 1
    denied = await read_tree(sessionmaker, root, OTHER)
    assert denied.status_code == 404  # canonical require_owner conceals foreign roots
    assert "known_settled_usd" not in denied.text
    # A corrupt foreign-owned child cannot change root-authorized accounting scope.
    via_child = await read_tree(sessionmaker, foreign, OWNER)
    assert via_child.status_code == 200
    assert via_child.json()["cost_coverage"] == c
    assert str(foreign) not in str(via_child.json())
