"""Волна 4 МАСТЕР-РОЯ: шаги плана, подтверждение, экспорт JSON+Markdown, критичный вопрос в Telegram."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.roy_control import RoyJobSpec
from swarmdeck.core.models.royal import ChatMessage, SwarmAlert

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=91)
PLAN = {
    "title": "Оплата",
    "goal": "Починить шлюз и добавить тест",
    "steps": [
        {"zone": "swarmdeck", "prompt": "Почини шлюз", "requires": {"ram_mb": 512}, "role": "coder", "model": "kimi-k3", "budget": 1.5},
        {"zone": "swarmdeck", "prompt": "Добавь тест", "role": "coder", "budget": 0.5},
    ],
}


def client(sessionmaker, chat=None, **state):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    if chat is not None:
        app.state.conductor_chat = chat
    for key, value in state.items():
        setattr(app.state, key, value)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_step_plan_confirm_export_and_launch(sessionmaker, tmp_path):
    async def chat(messages):
        return json.dumps({"reply": "Вот план", "plan": PLAN})

    async with client(sessionmaker, chat, roy_chat_policy_file=tmp_path / "policy.json") as c:
        policy = (await c.get("/api/v1/royal/chat/policy")).json()
        assert policy["mode"] == "always" and policy["default"] == "always"

        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        posted = (await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "почини оплату"})).json()
        plan = posted["plan"]
        assert plan["plan"]["steps"][1]["prompt"] == "Добавь тест"
        assert plan["agents"] == 2 and plan["cost_usd"] == 2.0
        assert posted["confirmation"] == {"mode": "always", "required": True, "auto_launched": False}
        async with transaction(sessionmaker) as s:
            assert (await s.scalars(select(Task))).first() is None

        md = await c.get(f"/api/v1/royal/sessions/{sid}/export.md")
        assert "[swarmdeck] coder" in md.text and "kimi-k3" in md.text
        exported = (await c.get(f"/api/v1/royal/sessions/{sid}/export.json")).json()
        assert exported["session_id"] == sid and exported["messages"][-1]["plan"]["plan"]["steps"]

        launched = (await c.post(f"/api/v1/royal/plans/{plan['plan_id']}/launch")).json()
        assert len(launched["task_ids"]) == 2
        again = (await c.post(f"/api/v1/royal/plans/{plan['plan_id']}/launch")).json()
        assert again["task_ids"] == launched["task_ids"]
        async with transaction(sessionmaker) as s:
            tasks = (await s.scalars(select(Task).order_by(Task.created_at))).all()
            assert len(tasks) == 2 and {t.role for t in tasks} == {"coder"}
            specs = (await s.scalars(select(RoyJobSpec).order_by(RoyJobSpec.idempotency_key))).all()
            assert [spec.zone for spec in specs] == ["swarmdeck", "swarmdeck"]
            assert specs[0].model == "kimi-k3"
            assert float(specs[0].budget_limit) == 1.5 and float(specs[1].budget_limit) == 0.5
            assert specs[0].requires == {"ram_mb": 512}
            assert [spec.idempotency_key for spec in specs] == [
                f"{launched['plan_id']}:1", f"{launched['plan_id']}:2",
            ]


async def test_never_mode_auto_launches(sessionmaker, tmp_path):
    async def chat(messages):
        return json.dumps({"reply": "Запускаю", "plan": PLAN})

    async with client(sessionmaker, chat, roy_chat_policy_file=tmp_path / "policy.json") as c:
        assert (await c.put("/api/v1/royal/chat/policy", json={"mode": "never"})).json()["mode"] == "never"
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        posted = (await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "почини"})).json()
        assert posted["confirmation"]["auto_launched"] is True
        assert len(posted["plan"]["task_ids"]) == 2
        async with transaction(sessionmaker) as s:
            assert len((await s.scalars(select(Task))).all()) == 2


async def test_critical_question_creates_telegram_alert(sessionmaker, tmp_path):
    async def chat(messages):
        return json.dumps({"reply": "Пришли SSH-ключ от прод-сервера?", "plan": None})

    async def critical(text: str) -> str:
        return "critical"

    async with client(
        sessionmaker, chat, roy_chat_classifier=critical, roy_chat_policy_file=tmp_path / "policy.json"
    ) as c:
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        posted = (await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "доступ"})).json()
        assert posted["question"]["critical"] is True and posted["question"]["telegram_alert"] is True
        async with transaction(sessionmaker) as s:
            alerts = (await s.scalars(select(SwarmAlert))).all()
            assert len(alerts) == 1 and alerts[0].kind == "roy_chat_question"
            assert "SSH-ключ" in alerts[0].text


async def test_routine_question_does_not_alert(sessionmaker, tmp_path):
    async def chat(messages):
        return json.dumps({"reply": "Какой источник выбрать?", "plan": None})

    async def routine(text: str) -> str:
        return "routine"

    async with client(
        sessionmaker, chat, roy_chat_classifier=routine, roy_chat_policy_file=tmp_path / "policy.json"
    ) as c:
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        posted = (await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "найди"})).json()
        assert posted["question"]["critical"] is False
        async with transaction(sessionmaker) as s:
            assert (await s.scalars(select(SwarmAlert))).first() is None


async def test_foreign_owner_cannot_read_send_clear_export_or_target_plan(sessionmaker):
    calls = []

    async def fake(messages):
        calls.append(messages)
        return json.dumps({"reply": "Вот план", "plan": PLAN})

    async with client(sessionmaker, fake) as c:
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        sent = (await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "идея", "confirm_mode": "always"})).json()
        pid = sent["plan"]["plan_id"]
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=92)))
    app.state.conductor_chat = fake
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/api/v1/royal/sessions?archive=all")).json()["sessions"] == []
        for suffix in ("messages", "export", "export.md", "export.json"):
            response = await c.get(f"/api/v1/royal/sessions/{sid}/{suffix}")
            assert response.status_code == 404 and "Вот план" not in response.text
        for suffix, body in (("messages", {"text": "вмешательство"}), ("clear", None)):
            assert (await c.post(f"/api/v1/royal/sessions/{sid}/{suffix}", json=body)).status_code == 404
        assert (await c.patch(f"/api/v1/royal/sessions/{sid}", json={"archived": True})).status_code == 404
        for action in ("dry-run", "launch", "reject", "save-template", "critique"):
            assert (await c.post(f"/api/v1/royal/plans/{pid}/{action}")).status_code == 404
    assert len(calls) == 1
    async with client(sessionmaker, fake) as c:
        history = (await c.get(f"/api/v1/royal/sessions/{sid}/messages?limit=1")).json()
        assert len(history["messages"]) == 1 and history["more"]
        assert history["messages"][0]["plan"]["plan_id"] == pid
        older = (await c.get(f"/api/v1/royal/sessions/{sid}/messages", params={"cursor": history["next_cursor"], "limit": 1})).json()
        assert older["messages"][0]["content"] == "идея" and not older["more"]
        assert history["messages"][0]["id"] != older["messages"][0]["id"]
        exported = (await c.get(f"/api/v1/royal/sessions/{sid}/export.json")).json()
        assert len(exported["messages"]) == 2
        assert all(m["created_at"] for m in exported["messages"])
        assert (await c.get(f"/api/v1/royal/sessions/{sid}/messages?limit=101")).status_code == 422


async def test_long_conversation_older_plan_remains_reachable_and_actionable(sessionmaker):
    async def fake(messages):
        return json.dumps({"reply": "Старый план", "plan": PLAN})

    async with client(sessionmaker, fake) as c:
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        posted = (await c.post(f"/api/v1/royal/sessions/{sid}/messages",
                               json={"text": "начало", "confirm_mode": "always"})).json()
        pid = posted["plan"]["plan_id"]
        # Private fixture appends history without invoking any model.
        async with transaction(sessionmaker) as s:
            at = datetime.now(UTC) + timedelta(seconds=1)
            s.add_all([ChatMessage(session_id=uuid.UUID(sid), author="owner", content=f"позже {i}",
                                   created_at=at + timedelta(seconds=i)) for i in range(105)])
        page = (await c.get(f"/api/v1/royal/sessions/{sid}/messages")).json()
        assert len(page["messages"]) == 50 and page["more"] and page["next_cursor"]
        assert all(m["plan"] is None for m in page["messages"])
        pages = [page["messages"]]
        while page["more"]:
            response = await c.get(f"/api/v1/royal/sessions/{sid}/messages", params={"cursor": page["next_cursor"]})
            assert response.status_code == 200
            page = response.json()
            assert len(page["messages"]) <= 50
            pages.append(page["messages"])
        assert page["next_cursor"] is None
        messages = [m for part in reversed(pages) for m in part]
        assert len(messages) == len({m["id"] for m in messages}) == 107
        assert messages[0]["content"] == "начало"
        assert messages[1]["plan"]["plan_id"] == pid
        assert messages[1]["plan"]["status"] == "proposed"
        dry = await c.post(f"/api/v1/royal/plans/{pid}/dry-run")
        assert dry.status_code == 200 and dry.json()["status"] == "dry_run"
        exported = (await c.get(f"/api/v1/royal/sessions/{sid}/export.json")).json()
        assert [m["id"] for m in exported["messages"]] == [m["id"] for m in messages]
