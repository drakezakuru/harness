"""B7/B10/B12: находка → задача (без дублей), сводка отказов Рамзеса, экспорт сессии (PostgreSQL)."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.services import findings, royal_extras, tasks

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=80)
TERMS = {
    "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
    "description": "Кредиты для новых аккаунтов", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
    "card_requirement": "none",
}


def client(sessionmaker, **state):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    for k, v in state.items():
        setattr(app.state, k, v)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def test_refusal_summary_counts_and_survives_garbage(tmp_path):
    log = tmp_path / "log.jsonl"
    rows = [
        {"model": "m1", "strategy": "reframe", "refusal": "hard", "success": True},
        {"model": "m1", "strategy": "reframe", "refusal": "hard", "success": False},
        {"model": "m2", "strategy": "swap", "refusal": "soft", "success": True},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n[1]\n", encoding="utf-8")
    out = royal_extras.refusal_summary(log)
    assert out["attempts"] == 3 and out["rescued"] == 2 and out["rescue_rate"] == 0.667
    assert out["by_model"] == {"m1": 2, "m2": 1} and out["strategies"]["reframe"] == {"tries": 2, "wins": 1}
    assert royal_extras.refusal_summary(tmp_path / "none.jsonl")["attempts"] == 0


async def test_export_and_refusals_over_http(sessionmaker, tmp_path):
    async def chat(messages):
        return json.dumps({"reply": "Вот план", "plan": {"title": "П", "goal": "Г", "agents": [{"role": "finder", "goal": "x", "count": 2}]}})

    (tmp_path / "log.jsonl").write_text(json.dumps({"model": "m", "strategy": "s", "refusal": "hard", "success": True}) + "\n")
    async with client(sessionmaker, conductor_chat=chat, ramzes_log=tmp_path / "log.jsonl") as c:
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "идея"})
        md = await c.get(f"/api/v1/royal/sessions/{sid}/export")
        assert md.status_code == 200 and "attachment" in md.headers["content-disposition"]
        assert "**Вы:**" in md.text and "идея" in md.text and "finder ×2" in md.text
        assert (await c.get("/api/v1/royal/refusals")).json()["rescued"] == 1


async def test_finding_to_task_is_idempotent_and_role_checked(sessionmaker):
    async with transaction(sessionmaker) as session:
        seed = await tasks.create_task(session, goal="поиск", created_by=OWNER)
    async with transaction(sessionmaker) as session:
        result = await findings.ingest_finding(session, owner_id=OWNER, task_id=seed.task_id, draft={"terms": TERMS, "profile_ref": str(uuid.uuid4())})
    finding_id = result.finding.finding_id
    async with client(sessionmaker) as c:
        url = f"/api/v1/royal/findings/{finding_id}/task"
        assert (await c.post(url, json={"role": "claim"})).status_code == 422
        first = (await c.post(url)).json()
        again = (await c.post(url)).json()
        assert first["created"] is True and again == {"task_id": first["task_id"], "created": False}
        assert (await c.post(f"/api/v1/royal/findings/{uuid.uuid4()}/task")).status_code == 404
    async with transaction(sessionmaker) as s:
        rows = (await s.scalars(select(Task))).all()
        assert len(rows) == 2 and any("Проверь находку" in t.goal for t in rows)
