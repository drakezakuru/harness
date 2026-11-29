"""Бюджет в очереди и ledger: нулевой остаток не claim'ится, лог пишет расход."""

from __future__ import annotations

import json
import uuid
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

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=707)
JOB = uuid.UUID(int=708)
WAVE = uuid.UUID(int=709)


async def make_node(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await nodes.register(
            session,
            name="budget-node",
            host="127.0.0.1",
            api_base="http://127.0.0.1:8000",
            roles=["swarmdeck"],
            max_agents=2,
            owner_id=OWNER,
        )


async def enqueue(sessionmaker, **kwargs):
    async with transaction(sessionmaker) as session:
        return await queue.enqueue(session, prompt="budget", owner_id=OWNER, **kwargs)


async def claim(sessionmaker, node):
    async with transaction(sessionmaker) as session:
        return await queue.claim(session, node_id=uuid.UUID(node["node_id"]), capacity={})


async def test_zero_budget_job_is_not_claimed(sessionmaker):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, budget_limit=Decimal("0"))
    result = await claim(sessionmaker, node)
    assert result.job is None and result.reason == "budget_exceeded"
    async with transaction(sessionmaker) as session:
        state = await session.scalar(text("SELECT state FROM tasks WHERE id = :id"), {"id": uuid.UUID(job["job_id"])})
    assert state == "queued"


async def test_spent_budget_blocks_claim(sessionmaker):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, budget_limit=Decimal("0.01"))
    async with transaction(sessionmaker) as session:
        await roy_economy.record_usage(
            session,
            [
                roy_economy.TokenRecord(
                    "opencode",
                    "spent-1",
                    10,
                    1,
                    roy_economy.datetime.now(roy_economy.UTC),
                    job_id=uuid.UUID(job["job_id"]),
                    owner_id=OWNER,
                    cost_usd=Decimal("0.01"),
                )
            ],
        )
    result = await claim(sessionmaker, node)
    assert result.job is None and result.reason == "budget_exceeded"


async def test_settle_log_writes_ledger_and_dedups(sessionmaker, tmp_path):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, budget_limit=Decimal("1"), model="openai/gpt-4o-mini", wave_id=WAVE)
    job_id = uuid.UUID(job["job_id"])
    log = tmp_path / "agent.log"
    log.write_text(
        json.dumps(
            {
                "id": "known-1",
                "model": "openai/gpt-4o-mini",
                "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
            }
        )
        + "\n"
        + json.dumps({"id": "unknown-1", "model": "ds/kimi-k3", "usage": {"prompt_tokens": 5, "completion_tokens": 5}})
        + "\n",
        encoding="utf-8",
    )
    async with transaction(sessionmaker) as session:
        first = await roy_budget.settle_log(session, path=log, job_id=job_id, owner_id=OWNER, wave_id=WAVE)
        second = await roy_budget.settle_log(session, path=log, job_id=job_id, owner_id=OWNER, wave_id=WAVE)
        usage = await roy_economy.job_usage(session, job_id)
        report = await roy_economy.wave_report(session, WAVE)
        rows = (
            await session.execute(
                text("SELECT model, tokens_in, tokens_out, cost_usd FROM roy_usage_ledger WHERE job_id = :job"),
                {"job": job_id},
            )
        ).all()
    assert first["inserted"] == 2 and second["inserted"] == 0
    assert len(rows) == 2
    assert usage.calls == 2 and usage.unknown_calls == 1
    assert usage.known_cost_usd == Decimal("0.150000000000")
    assert first["totals"]["unknown_calls"] == 1 and first["totals"]["cost_known"] is False
    assert any(row.cost_usd is None for row in rows)
    assert report["totals"]["known_cost_usd"] == str(usage.known_cost_usd)
    assert report["totals"]["tokens_total"] == usage.tokens_total


@pytest.fixture
async def client(sessionmaker, monkeypatch):
    import swarmdeck.api.app as app_module

    monkeypatch.setattr(app_module, "discover_routers", lambda: [])
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.include_router(roy_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


async def test_http_budget_check_and_usage_report(client):
    created = await client.post(
        "/api/roy/nodes", json={"name": "budget-http", "roles": ["swarmdeck"], "max_agents": 1}
    )
    token = created.json()["node_token"]
    headers = {"Authorization": f"Bearer {token}"}

    job = await client.post("/api/roy/jobs", json={"prompt": "budget", "budget_limit": "0"})
    job_id = job.json()["job"]["job_id"]
    refused = await client.post(f"/api/roy/jobs/{job_id}/budget/check", json={}, headers=headers)
    assert refused.status_code == 423 and refused.json()["error"]["code"] == "budget_exceeded"

    ok_job = await client.post("/api/roy/jobs", json={"prompt": "budget-ok", "budget_limit": "1"})
    ok_id = ok_job.json()["job"]["job_id"]
    report = await client.post(
        f"/api/roy/jobs/{ok_id}/usage",
        json={
            "records": [
                {
                    "event_key": "http-1",
                    "source": "opencode",
                    "model": "openai/gpt-4o-mini",
                    "tokens_in": 1_000_000,
                    "tokens_out": 0,
                    "cost_usd": "0.15",
                }
            ]
        },
        headers=headers,
    )
    assert report.status_code == 200 and report.json()["inserted"] == 1
    status = await client.get(f"/api/roy/jobs/{ok_id}/budget")
    assert status.status_code == 200
    assert status.json()["budget"]["spent_usd"] == "0.150000000000"
    assert status.json()["budget"]["claimable"] is True
