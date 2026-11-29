"""Режим «мышления» доезжает до ledger: вариант вызова сохраняется и читается.

Проверяем весь путь, который в проде разорван на два процесса: воркер присылает
`reasoning` в отчёте о расходе, мастер пишет его в `roy_usage_ledger.reasoning`.
Без этого колонка была бы мёртвой и вопрос «куда ушли reasoning-токены» снова
решался бы догадками.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.roy_control.routes import router as roy_router
from swarmdeck.services import roy_economy

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=909)
NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
async def client(sessionmaker, monkeypatch):
    import swarmdeck.api.app as app_module

    monkeypatch.setattr(app_module, "discover_routers", lambda: [])
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.include_router(roy_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


async def _job(client) -> tuple[str, dict[str, str]]:
    """Задача + заголовки узла: отчёт о расходе принимает только узел с токеном."""
    created = await client.post(
        "/api/roy/nodes", json={"name": "reasoning-node", "roles": ["swarmdeck"], "max_agents": 1}
    )
    headers = {"Authorization": f"Bearer {created.json()['node_token']}"}
    job = await client.post("/api/roy/jobs", json={"prompt": "reasoning"})
    return job.json()["job"]["job_id"], headers


async def test_usage_report_keeps_reasoning_of_each_call(client, sessionmaker):
    job_id, headers = await _job(client)
    report = await client.post(
        f"/api/roy/jobs/{job_id}/usage",
        headers=headers,
        json={
            "records": [
                {"event_key": "msg_1", "source": "opencode", "model": "kimi-k3",
                 "tokens_in": 100, "tokens_out": 50, "observed_at": NOW.isoformat(),
                 "reasoning": "high"},
                {"event_key": "msg_2", "source": "opencode", "model": "kimi-k3",
                 "tokens_in": 10, "tokens_out": 5, "observed_at": NOW.isoformat(),
                 "reasoning": "minimal"},
                # старый воркер поля не шлёт — запись всё равно принимается
                {"event_key": "msg_3", "source": "opencode", "model": "kimi-k3",
                 "tokens_in": 1, "tokens_out": 1, "observed_at": NOW.isoformat()},
            ]
        },
    )
    assert report.status_code == 200, report.text
    assert report.json()["inserted"] == 3

    async with transaction(sessionmaker) as session:
        rows = (
            await session.execute(
                text("SELECT event_key, reasoning FROM roy_usage_ledger WHERE job_id = :job ORDER BY event_key"),
                {"job": uuid.UUID(job_id)},
            )
        ).all()
    assert {row.event_key: row.reasoning for row in rows} == {
        "msg_1": "high",
        "msg_2": "minimal",
        "msg_3": None,
    }


async def test_reasoning_does_not_break_idempotency_key(client, sessionmaker):
    """Вариант — отдельная колонка: повтор того же вызова не создаёт вторую строку."""
    job_id, headers = await _job(client)
    body = {
        "records": [
            {"event_key": "msg_same", "source": "opencode", "tokens_in": 5, "tokens_out": 1,
             "observed_at": NOW.isoformat(), "reasoning": "max"},
        ]
    }
    first = await client.post(f"/api/roy/jobs/{job_id}/usage", json=body, headers=headers)
    second = await client.post(f"/api/roy/jobs/{job_id}/usage", json=body, headers=headers)
    assert first.json()["inserted"] == 1 and second.json()["inserted"] == 0
    async with transaction(sessionmaker) as session:
        count = await session.scalar(
            text("SELECT count(*) FROM roy_usage_ledger WHERE job_id = :job"),
            {"job": uuid.UUID(job_id)},
        )
    assert count == 1


async def test_record_usage_persists_reasoning_directly(client, sessionmaker):
    """Сервисный путь (без HTTP) тоже сохраняет вариант: воркер и тесты идут через него."""
    job_id, _ = await _job(client)
    record = roy_economy.TokenRecord(
        "opencode", "direct-1", 10, 2, NOW, job_id=uuid.UUID(job_id), model="kimi-k3",
        cost_usd=Decimal("0.01"), reasoning="medium",
    )
    async with transaction(sessionmaker) as session:
        assert await roy_economy.record_usage(session, [record]) == 1
    async with transaction(sessionmaker) as session:
        value = await session.scalar(
            text("SELECT reasoning FROM roy_usage_ledger WHERE event_key = 'direct-1'")
        )
    assert value == "medium"
