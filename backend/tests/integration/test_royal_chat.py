"""idealswarm B1: чат с Главным → план → сухой прогон → «Поехали» → шаблон; сводка; лимит ветки (PostgreSQL)."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import select, update

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=77)
PLAN = {"title": "Ключи", "goal": "Найти ключи", "agents": [{"role": "finder", "goal": "искать", "count": 3}]}


def client(sessionmaker, chat=None, authenticator=None):
    app = create_app(sessionmaker, authenticator or FixedOwnerAuthenticator(OWNER))
    if chat is not None:
        app.state.conductor_chat = chat
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_chat_plan_dry_run_launch_and_template(sessionmaker):
    answers = iter([
        json.dumps({"reply": "Уточни источники?", "plan": None}),
        json.dumps({"reply": "Вот план", "plan": PLAN}),
    ])

    async def chat(messages):
        assert messages[0]["role"] == "system"
        return next(answers)

    async with client(sessionmaker, chat) as c:
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        first = (await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "хочу ключи"})).json()
        assert first["plan"] is None
        second = (await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "из форумов"})).json()
        plan = second["plan"]
        assert plan["agents"] == 4 and plan["status"] == "proposed"
        history = (await c.get(f"/api/v1/royal/sessions/{sid}/messages")).json()["messages"]
        assert [m["author"] for m in history] == ["owner", "conductor", "owner", "conductor"]

        dry = (await c.post(f"/api/v1/royal/plans/{plan['plan_id']}/dry-run")).json()
        assert dry["status"] == "dry_run" and dry["root_task_id"] is None
        async with transaction(sessionmaker) as s:
            assert (await s.scalars(select(Task))).first() is None  # сухой прогон ничего не создал

        launched = (await c.post(f"/api/v1/royal/plans/{plan['plan_id']}/launch")).json()
        again = (await c.post(f"/api/v1/royal/plans/{plan['plan_id']}/launch")).json()
        assert launched["status"] == "launched" and again["root_task_id"] == launched["root_task_id"]
        async with transaction(sessionmaker) as s:
            tasks = (await s.scalars(select(Task))).all()
            assert len(tasks) == 1 and tasks[0].role == "recruiter" and "finder ×3" in tasks[0].goal

        too_early = await c.post(f"/api/v1/royal/plans/{plan['plan_id']}/save-template")
        assert too_early.status_code == 409
        async with transaction(sessionmaker) as s:
            await s.execute(update(Task).values(state="done", result_outcome="completed"))
        tpl = (await c.post(f"/api/v1/royal/plans/{plan['plan_id']}/save-template")).json()
        assert (await c.get("/api/v1/royal/templates")).json()["templates"][0]["template_id"] == tpl["template_id"]
        rerun = (await c.post(f"/api/v1/royal/templates/{tpl['template_id']}/launch")).json()
        assert rerun["status"] == "launched" and rerun["root_task_id"] != launched["root_task_id"]
        assert (await c.get("/api/v1/royal/templates")).json()["templates"][0]["uses"] == 1


async def test_clear_archives_and_blocks_old_session(sessionmaker):
    async def chat(messages):
        return json.dumps({"reply": "ok", "plan": None})

    async with client(sessionmaker, chat) as c:
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        new = (await c.post(f"/api/v1/royal/sessions/{sid}/clear")).json()["session_id"]
        assert new != sid
        assert (await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "привет"})).status_code == 409
        assert (await c.post(f"/api/v1/royal/sessions/{new}/messages", json={"text": "привет"})).status_code == 200


async def test_quick_start_summary_and_access(sessionmaker):
    async with client(sessionmaker) as c:
        assert (await c.post(f"/api/v1/royal/sessions/{uuid.uuid4()}/messages", json={"text": "x"})).status_code == 404
        task_id = (await c.post("/api/v1/royal/quick-start", json={"goal": "найди промо"})).json()["task_id"]
        assert task_id
        summary = (await c.get("/api/v1/royal/summary")).json()
        assert summary["queued"] == 1 and "ждут вас" in summary["text"]
    async with client(sessionmaker, authenticator=DenyAllAuthenticator()) as c:
        assert (await c.get("/api/v1/royal/summary")).status_code in (401, 403)


async def test_untyped_chat_failure_is_nonretryable_unknown_with_legacy_input_rollback(sessionmaker):
    calls = []

    async def broken(messages):
        calls.append(messages)
        # No evidence that dispatch did not occur: an untyped adapter failure
        # cannot safely authorize another provider call.
        raise RuntimeError("мост лёг")

    async with client(sessionmaker, broken) as c:
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        resp = await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "идея"})
        error = resp.json()["error"]
        assert resp.status_code == 409 and error["code"] == "operation_unknown"
        assert error["retryable"] is False and error.get("operation_id") is None
        assert error["correlation_id"] and len(calls) == 1
        assert "мост лёг" not in resp.text
        # Known legacy limitation: the outer transaction rolls back user input.
        # This is NOT durable preservation/recovery; only /commands implements it.
        assert (await c.get(f"/api/v1/royal/sessions/{sid}/messages")).json()["messages"] == []


async def test_session_index_paging_and_archive_http(sessionmaker):
    async with client(sessionmaker) as c:
        ids = []
        for title in ("Первый", "Второй", "Третий"):
            response = await c.post("/api/v1/royal/sessions", json={"title": title})
            assert response.status_code == 200
            ids.append(response.json()["session_id"])
        page = (await c.get("/api/v1/royal/sessions?limit=2")).json()
        assert len(page["sessions"]) == 2 and page["more"]
        older = (await c.get("/api/v1/royal/sessions", params={"cursor": page["next_cursor"], "limit": 2})).json()
        assert not older["more"] and older["next_cursor"] is None
        assert {x["session_id"] for x in page["sessions"] + older["sessions"]} == set(ids)
        updated = await c.patch(f"/api/v1/royal/sessions/{ids[0]}", json={"title": "Архив", "archived": True})
        assert updated.status_code == 200 and updated.json()["title"] == "Архив"
        archived = (await c.get("/api/v1/royal/sessions?archive=archived")).json()
        assert [x["session_id"] for x in archived["sessions"]] == [ids[0]]
        assert archived["sessions"][0]["archived_at"] is not None
        for query in ("limit=0", "limit=101", "cursor=bad", "archive=unknown"):
            assert (await c.get(f"/api/v1/royal/sessions?{query}")).status_code == 422
