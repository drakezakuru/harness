"""idealswarm: дерево, роли, пауза ветки, повтор на модели, тревоги, кадры, SSE, прецеденты, инкубатор (PostgreSQL)."""

import io
import json
import uuid

import httpx
import pytest
from PIL import Image
from sqlalchemy import select, text, update

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.royal import SwarmAlert, SwarmPlan
from swarmdeck.services import frames, jobs, swarm_ops, tasks

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=81)
PLAN = {"title": "Ключи для LLM", "goal": "найти бесплатные ключи", "agents": [{"role": "finder", "goal": "искать", "count": 2}]}


def client(sessionmaker, **state):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    for k, v in state.items():
        setattr(app.state, k, v)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def png(color, size=(1280, 1600)):
    out = io.BytesIO()
    img = Image.new("RGB", size, color)
    for x in range(0, size[0] // 2):  # половина полотна другого цвета: хэш заметно отличается между двумя «экранами»
        for y in range(0, 40):
            img.putpixel((x, y), (255 - color[0], 255 - color[1], 255 - color[2]))
    img.save(out, "PNG")
    return out.getvalue()


async def make_task(sessionmaker, role="finder", goal="искать"):
    async with transaction(sessionmaker) as s:
        return uuid.UUID((await tasks.create_task(s, goal=goal, created_by=OWNER, role=role)).task_id)


async def test_frames_are_webp_720p_deduplicated(sessionmaker, owner_sessionmaker):
    tid = await make_task(sessionmaker, "browser")
    async with transaction(sessionmaker) as s:
        first = await frames.capture(s, tid, png((10, 10, 10)))
        same = await frames.capture(s, tid, png((10, 10, 10)))
        junk = await frames.capture(s, tid, b"not an image")
        assert first is not None and same is None and junk is None
        data = await frames.get_frame(s, first, owner_id=OWNER)
    img = Image.open(io.BytesIO(data))
    assert img.format == "WEBP" and img.height == 720
    async with transaction(sessionmaker) as s:
        assert len(await frames.list_frames(s, tid, owner_id=OWNER)) == 1
        assert await frames.purge_old(s) == 0  # свежий кадр хранится
    async with transaction(owner_sessionmaker) as s:  # владелец схемы: состарить кадр; удаляет в проде роль retention
        await s.execute(text("UPDATE task_frames SET created_at = now() - interval '8 days'"))
        assert await frames.purge_old(s) == 1


async def test_tree_costs_and_branch_pause_resume(sessionmaker):
    root = await make_task(sessionmaker, "recruiter")
    async with transaction(sessionmaker) as s:
        for i in range(2):
            c = Task(id=uuid.uuid4(), parent_id=root, root_id=root, depth=1, role="finder", source="spawn", goal=f"дитя {i}", params={},
                     important=False, priority=3, state="queued", revision=1, created_by=OWNER, input_artifact_ids=[], artifact_ids=[])
            s.add(c)
        await s.flush()
    async with client(sessionmaker) as c:
        tree = (await c.get(f"/api/v1/royal/tasks/{root}/tree")).json()
        assert tree["total"] == 3 and len(tree["tree"]["children"]) == 2 and tree["total_cost_usd"] == 0
        paused = (await c.post(f"/api/v1/royal/tasks/{root}/pause-branch")).json()
        assert paused["paused"] == 3
        async with transaction(sessionmaker) as s:
            assert {r.state for r in (await s.scalars(select(Task))).all()} == {"paused"}
        resumed = (await c.post(f"/api/v1/royal/tasks/{root}/resume-branch")).json()
        assert resumed["resumed"] == 3
        async with transaction(sessionmaker) as s:
            assert {r.state for r in (await s.scalars(select(Task))).all()} == {"queued"}


async def test_roles_catalog_and_manual_launch(sessionmaker):
    async with client(sessionmaker) as c:
        roles = {r["role"]: r for r in (await c.get("/api/v1/royal/roles")).json()["roles"]}
        assert roles["finder"]["launchable"] and not roles["reviewer"]["launchable"] and "tools.search" in roles["finder"]["capabilities"]
        ok = await c.post("/api/v1/royal/roles/browser/launch", json={"goal": "открой страницу"})
        assert ok.status_code == 200
        assert (await c.post("/api/v1/royal/roles/claim/launch", json={"goal": "x"})).status_code == 422
        assert (await c.post("/api/v1/royal/roles/reviewer/launch", json={"goal": "x"})).status_code == 422
    async with transaction(sessionmaker) as s:
        assert (await s.scalars(select(Task.role))).all() == ["browser"]


async def test_replay_needs_terminal_task_and_sets_model(sessionmaker):
    tid = await make_task(sessionmaker)
    async with client(sessionmaker) as c:
        assert (await c.post(f"/api/v1/royal/tasks/{tid}/replay", json={"model": "m-2"})).status_code == 409
        async with transaction(sessionmaker) as s:
            await s.execute(update(Task).values(state="failed", result_outcome="failed", result={"summary": "x"}))
        assert (await c.post(f"/api/v1/royal/tasks/{tid}/replay", json={"model": "bad model!"})).status_code == 422
        new = (await c.post(f"/api/v1/royal/tasks/{tid}/replay", json={"model": "provider/m-2"})).json()["task_id"]
    async with transaction(sessionmaker) as s:
        t = await s.get(Task, uuid.UUID(new))
        assert t.params["model_override"] == "provider/m-2" and t.params["replay_of"] == str(tid)


async def test_alerts_are_created_once_and_sent_once(sessionmaker):
    tid = await make_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        await s.execute(text("UPDATE tasks SET queued_at = now() - interval '45 minutes'"))
    async with transaction(sessionmaker) as s:
        # Две тревоги: застрявшая задача и вставший сбор (в сцене нет постов Telegram).
        assert await swarm_ops.collect_alerts(s) == 2
        assert await swarm_ops.collect_alerts(s) == 0  # повторно не создаются
        pending = await swarm_ops.pending_alerts(s)
        assert len(pending) == 2
        queue = [body for _id, body in pending if "30 минут" in body]
        assert len(queue) == 1, pending
        stale = [body for _id, body in pending if "Сбор Telegram встал" in body]
        assert len(stale) == 1, pending
        for alert_id, _body in pending:
            await swarm_ops.mark_alert_sent(s, alert_id)
    async with transaction(sessionmaker) as s:
        assert await swarm_ops.pending_alerts(s) == [] and await swarm_ops.collect_alerts(s) == 0
        assert await swarm_ops.daily_extras(s) >= 1 and await swarm_ops.daily_extras(s) == 0
        assert await swarm_ops.weekly_review(s) is True and await swarm_ops.weekly_review(s) is False
    assert tid


async def test_precedents_critique_and_incubator(sessionmaker):
    root = await make_task(sessionmaker, "recruiter")
    async with transaction(sessionmaker) as s:
        s.add(SwarmPlan(id=uuid.uuid4(), created_by=OWNER, status="launched", plan=PLAN, estimated_agents=3, estimated_cost_usd=0.1, estimated_minutes=5, root_task_id=root))
        await s.execute(update(Task).values(state="done", result_outcome="completed"))
    seen = []

    async def chat(messages):
        seen.append(messages)
        return json.dumps({"reply": "ок", "plan": None}) if "Главный агент" in messages[0]["content"] else "1. Слишком размыто"

    async with client(sessionmaker, conductor_chat=chat) as c:
        found = (await c.get("/api/v1/royal/cases", params={"q": "найти бесплатные ключи"})).json()["cases"]
        assert found and found[0]["title"] == "Ключи для LLM"
        assert (await c.get("/api/v1/royal/cases", params={"q": "совсем другое"})).json()["cases"] == []
        sid = (await c.post("/api/v1/royal/sessions")).json()["session_id"]
        await c.post(f"/api/v1/royal/sessions/{sid}/messages", json={"text": "нужны бесплатные ключи"})
        assert "Ключи для LLM" in seen[-1][0]["content"]
        async with transaction(sessionmaker) as s:
            plan_id = (await s.scalar(select(SwarmPlan.id)))
        assert "размыто" in (await c.post(f"/api/v1/royal/plans/{plan_id}/critique")).json()["critique"]
        draft = (await c.post("/api/v1/royal/roles/incubate", json={"need": "следить за ценами", "base_role": "researcher"})).json()
        assert draft["published"] is False
        assert (await c.post("/api/v1/royal/roles/incubate", json={"need": "x", "base_role": "claim"})).status_code == 422
        assert len((await c.get("/api/v1/royal/roles/drafts")).json()["drafts"]) == 1


def test_similar_groups_and_fallback_parsing():
    items = [{"id": "a", "text": "Acme free credits for new accounts"}, {"id": "b", "text": "acme FREE credits new accounts"}, {"id": "c", "text": "Totally other service pricing"}]
    assert swarm_ops.similar_groups(items) == [["a", "b"]]
    from swarmdeck.services.conductor_bridge import parse_fallbacks

    assert parse_fallbacks("http://a/v1|m1, junk, http://b/v1|m2,|x") == [("http://a/v1", "m1"), ("http://b/v1", "m2")]


async def test_stream_replays_state_entries_and_frames_then_ends(sessionmaker):
    tid = await make_task(sessionmaker, "browser")
    async with transaction(sessionmaker) as s:
        await frames.capture(s, tid, png((20, 20, 20), (800, 600)))
        await s.execute(update(Task).values(state="cancelled", result_outcome="cancelled", result={"summary": "x"}))
    async with client(sessionmaker, stream_poll=0.01) as c:
        body = (await c.get(f"/api/v1/royal/tasks/{tid}/stream")).text
        assert "event: state" in body and "event: frame" in body and body.rstrip().endswith('"state": "cancelled"}')
        fid = json.loads(body.split("event: frame\ndata: ")[1].split("\n")[0])["frame_id"]
        img = await c.get(f"/api/v1/royal/frames/{fid}")
        assert img.headers["content-type"] == "image/webp"
        assert (await c.get(f"/api/v1/royal/tasks/{uuid.uuid4()}/stream")).status_code == 404


async def test_jobs_registered(sessionmaker):
    reg = jobs.build_registry(sessionmaker, OWNER, swarm=True)
    assert {"swarm_alerts", "swarm_daily", "weekly_review", "findings_followup"} <= set(reg)
    async with transaction(sessionmaker) as s:
        assert (await s.scalars(select(SwarmAlert))).all() == []
