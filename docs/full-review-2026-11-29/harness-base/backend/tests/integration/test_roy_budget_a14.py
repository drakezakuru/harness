"""a14-budget: приёмка — нулевой остаток, ledger и цена из OpenRouter."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.roy_control import nodes, queue
from swarmdeck.roy_control.routes import router as roy_router
from swarmdeck.services import roy_budget, roy_economy
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=808)


def test_bridge_counters_fall_back_to_job_model():
    records = roy_budget.parse_bridge_counters(
        [{"request_id": "b-1", "tokens_in": 1_000_000, "tokens_out": 0}],
        job_id=uuid.UUID(int=809),
        model="openai/gpt-4o-mini",
    )
    assert records[0].model == "openai/gpt-4o-mini"
    assert records[0].cost_usd == Decimal("0.150000000000")


def test_unknown_bridge_model_stays_unknown():
    records = roy_budget.parse_bridge_counters(
        [{"request_id": "b-2", "tokens_in": 1, "tokens_out": 1}],
        model="custom/no-price",
    )
    assert records[0].cost_usd is None


def test_exact_limit_has_zero_remaining():
    with pytest.raises(SwarmError) as exceeded:
        roy_economy.assert_within_budget(Decimal("50"), Decimal("50"))
    assert exceeded.value.code.value == "budget_exceeded"


async def make_node(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await nodes.register(
            session,
            name="a14-budget-node",
            host="127.0.0.1",
            api_base="http://127.0.0.1:8000",
            roles=["swarmdeck"],
            max_agents=2,
            owner_id=OWNER,
        )


async def enqueue(sessionmaker, **kwargs):
    async with transaction(sessionmaker) as session:
        return await queue.enqueue(session, prompt="a14-budget", owner_id=OWNER, **kwargs)


async def claim(sessionmaker, node):
    async with transaction(sessionmaker) as session:
        return await queue.claim(session, node_id=uuid.UUID(node["node_id"]), capacity={})


async def test_zero_budget_is_not_claimed_even_without_ledger(sessionmaker, owner_engine):
    """Нулевой лимит — нулевой остаток; отсутствие таблицы учёта не должно это разрешать."""
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, budget_limit=Decimal("0"))
    async with owner_engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS roy_usage_ledger"))
    result = await claim(sessionmaker, node)
    assert result.job is None and result.reason == "budget_exceeded"
    async with transaction(sessionmaker) as session:
        state = await session.scalar(
            text("SELECT state FROM tasks WHERE id = :id"), {"id": uuid.UUID(job["job_id"])}
        )
    assert state == "queued"


async def test_launch_check_zero_budget_without_ledger(sessionmaker, owner_engine):
    """Проверка перед запуском не должна падать 500 и обязана вернуть budget_exceeded."""
    job = await enqueue(sessionmaker, budget_limit=Decimal("0"))
    async with owner_engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS roy_usage_ledger"))
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as exceeded:
            await roy_budget.check_before_launch(session, uuid.UUID(job["job_id"]))
    assert exceeded.value.code.value == "budget_exceeded"


@pytest.fixture
async def client(sessionmaker, monkeypatch):
    import swarmdeck.api.app as app_module

    monkeypatch.setattr(app_module, "discover_routers", lambda: [])
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.include_router(roy_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


async def test_usage_route_prices_known_model_and_keeps_unknown_none(client, sessionmaker):
    created = await client.post(
        "/api/roy/nodes", json={"name": "a14-budget-http", "roles": ["swarmdeck"], "max_agents": 1}
    )
    headers = {"Authorization": f"Bearer {created.json()['node_token']}"}
    job = await client.post("/api/roy/jobs", json={"prompt": "a14-budget", "budget_limit": "1"})
    job_id = job.json()["job"]["job_id"]

    report = await client.post(
        f"/api/roy/jobs/{job_id}/usage",
        json={
            "records": [
                {
                    "event_key": "a14-known",
                    "source": "bridge",
                    "model": "openai/gpt-4o-mini",
                    "tokens_in": 1_000_000,
                    "tokens_out": 0,
                },
                {
                    "event_key": "a14-unknown",
                    "source": "bridge",
                    "model": "custom/no-price",
                    "tokens_in": 5,
                    "tokens_out": 5,
                },
            ]
        },
        headers=headers,
    )
    assert report.status_code == 200
    totals = report.json()["totals"]
    assert totals["known_cost_usd"] == "0.150000000000"
    assert totals["unknown_calls"] == 1 and totals["cost_known"] is False

    async with transaction(sessionmaker) as session:
        rows = (
            await session.execute(
                text(
                    "SELECT model, cost_usd FROM roy_usage_ledger "
                    "WHERE job_id = :job ORDER BY event_key"
                ),
                {"job": uuid.UUID(job_id)},
            )
        ).all()
    assert len(rows) == 2
    by_model = {row.model: row.cost_usd for row in rows}
    assert by_model["custom/no-price"] is None
    assert by_model["openai/gpt-4o-mini"] == Decimal("0.15")
    assert sum(row.cost_usd or Decimal(0) for row in rows) == Decimal("0.15")

    budget = await client.get(f"/api/roy/jobs/{job_id}/budget")
    assert budget.status_code == 200
    assert budget.json()["budget"]["spent_usd"] == "0.150000000000"
    assert budget.json()["budget"]["claimable"] is False


def test_log_parse_writes_expected_fields(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text(
        json.dumps(
            {
                "id": "a14-log-1",
                "timestamp": 1_760_000_000_000,
                "model": "openai/gpt-4o-mini",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    parsed = roy_economy.parse_log_file(
        log, source="opencode", job_id=uuid.UUID(int=810), wave_id=uuid.UUID(int=811)
    )
    assert len(parsed.records) == 1
    record = parsed.records[0]
    assert record.job_id == uuid.UUID(int=810) and record.wave_id == uuid.UUID(int=811)
    assert record.model == "openai/gpt-4o-mini"
    assert (record.tokens_in, record.tokens_out) == (10, 5)
    assert record.cost_usd is None  # parse_log_file сам цену не выдумывает
    assert record.observed_at < datetime.now(UTC)