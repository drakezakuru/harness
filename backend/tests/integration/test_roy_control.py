"""МАСТЕР-РОЙ, волна 1: очередь поверх tasks, lease/fencing, события, audit hash chain, API."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.roy_control import RoyAuditLog, RoyJobSpec
from swarmdeck.roy_control import audit, events, nodes, queue
from swarmdeck.roy_control.routes import router as roy_router
from swarmdeck.roy_control.routes import stream_events
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=101)


async def make_node(sessionmaker, *, name="chi1", roles=("swarmdeck",), max_agents=2):
    async with transaction(sessionmaker) as session:
        return await nodes.register(
            session,
            name=name,
            host="127.0.0.1",
            api_base="http://127.0.0.1:8000",
            roles=list(roles),
            max_agents=max_agents,
            owner_id=OWNER,
        )


async def enqueue(sessionmaker, prompt="сделай задачу", **kwargs):
    async with transaction(sessionmaker) as session:
        return await queue.enqueue(session, prompt=prompt, owner_id=OWNER, **kwargs)


async def claim(sessionmaker, node, **capacity):
    async with transaction(sessionmaker) as session:
        return await queue.claim(session, node_id=uuid.UUID(node["node_id"]), capacity=capacity)


async def test_enqueue_priority_fifo_idempotency_and_reason(sessionmaker):
    node, _ = await make_node(sessionmaker, roles=("swarmdeck",), max_agents=4)
    low = await enqueue(sessionmaker, "низкий", priority=0)
    high = await enqueue(sessionmaker, "высокий", priority=10, title="high", idempotency_key="k1")
    replay = await enqueue(sessionmaker, "высокий", priority=10, title="high", idempotency_key="k1")
    assert replay["job_id"] == high["job_id"] and replay["replayed"] is True

    with pytest.raises(SwarmError) as conflict:
        await enqueue(sessionmaker, "другой текст", title="high", idempotency_key="k1")
    assert conflict.value.code is ErrorCode.idempotency_conflict

    first = await claim(sessionmaker, node)
    second = await claim(sessionmaker, node)
    assert first.job["job_id"] == high["job_id"]  # priority выше FIFO
    assert second.job["job_id"] == low["job_id"]

    # почему не взято: зона не входит в роли узла
    async with transaction(sessionmaker) as session:
        foreign = await queue.enqueue(session, prompt="сайт", zone="site", owner_id=OWNER)
        listed = await queue.list_jobs(session, state="queued", explain_for=await nodes.get(session, uuid.UUID(node["node_id"])))
    explained = next(item for item in listed if item["job_id"] == foreign["job_id"])
    assert explained["explain"]["reason"] == "zone_not_allowed"


async def test_two_workers_never_take_the_same_job(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=4)
    jobs = [await enqueue(sessionmaker, f"job-{i}") for i in range(2)]

    results = await asyncio.gather(claim(sessionmaker, node), claim(sessionmaker, node))
    claimed = [result.job["job_id"] for result in results if result.job is not None]
    assert sorted(claimed) == sorted(job["job_id"] for job in jobs)
    assert len(set(claimed)) == 2

    async with transaction(sessionmaker) as session:
        epochs = (await session.scalars(select(RoyJobSpec.lease_epoch).where(RoyJobSpec.task_id.in_([uuid.UUID(x) for x in claimed])))).all()
    assert all(epoch >= 1 for epoch in epochs)


async def test_heartbeat_complete_and_stale_lease_fencing(sessionmaker, owner_sessionmaker):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, "долгая")
    taken = await claim(sessionmaker, node)
    epoch = taken.job["lease_epoch"]

    async with transaction(sessionmaker) as session:
        beat = await queue.heartbeat(
            session, job_id=uuid.UUID(job["job_id"]), node_id=uuid.UUID(node["node_id"]), lease_epoch=epoch
        )
    assert beat["state"] == "running"

    # пульс пропал → задача вернулась в очередь, epoch сменился
    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE roy_job_specs SET last_heartbeat_at = now() - interval '16 minutes' WHERE task_id = :id"),
            {"id": uuid.UUID(job["job_id"])},
        )
        await session.commit()
    async with transaction(sessionmaker) as session:
        report = await queue.reap_stale(session)
    assert len(report) == 1
    assert report[0]["job_id"] == job["job_id"]
    assert report[0]["action"] == "requeued"
    assert report[0]["stale_epoch"] == epoch
    assert report[0]["retry_count"] == 1
    assert report[0]["delay_minutes"] == 1

    with pytest.raises(SwarmError) as stale:
        async with transaction(sessionmaker) as session:
            await queue.complete(
                session,
                job_id=uuid.UUID(job["job_id"]),
                node_id=uuid.UUID(node["node_id"]),
                lease_epoch=epoch,
                state="done",
                result={"ok": True},
            )
    assert stale.value.code is ErrorCode.stale_run

    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE tasks SET run_now_at = now() - interval '1 second' WHERE id = :id"),
            {"id": uuid.UUID(job["job_id"])},
        )
        await session.commit()
    retaken = await claim(sessionmaker, node)
    async with transaction(sessionmaker) as session:
        done = await queue.complete(
            session,
            job_id=uuid.UUID(job["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=retaken.job["lease_epoch"],
            state="done",
            result={"ok": True},
        )
    assert done["state"] == "done" and done["result"] == {"ok": True}


async def test_two_stale_leases_retry_twice_then_failed(sessionmaker, owner_sessionmaker):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, "умрёт")
    job_id = uuid.UUID(job["job_id"])
    taken = await claim(sessionmaker, node)

    # complete(failed) сам ставит первый повтор с задержкой 1 минута
    async with transaction(sessionmaker) as session:
        retried = await queue.complete(
            session,
            job_id=job_id,
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken.job["lease_epoch"],
            state="failed",
            result={"reason": "boom"},
        )
    assert retried["state"] == "queued" and retried["retry_count"] == 1
    with pytest.raises(SwarmError) as conflict:
        async with transaction(sessionmaker) as session:
            await queue.retry(session, job_id=job_id)  # задача уже в очереди
    assert conflict.value.code is ErrorCode.state_conflict

    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE tasks SET run_now_at = now() - interval '1 second' WHERE id = :id"),
            {"id": job_id},
        )
        await session.commit()
    await claim(sessionmaker, node)
    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE roy_job_specs SET last_heartbeat_at = now() - interval '16 minutes' WHERE task_id = :id"),
            {"id": job_id},
        )
        await session.commit()
    async with transaction(sessionmaker) as session:
        report = await queue.reap_stale(session)
    assert report[0]["action"] == "requeued" and report[0]["retry_count"] == 2

    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE tasks SET run_now_at = now() - interval '1 second' WHERE id = :id"),
            {"id": job_id},
        )
        await session.commit()
    await claim(sessionmaker, node)
    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE roy_job_specs SET last_heartbeat_at = now() - interval '16 minutes' WHERE task_id = :id"),
            {"id": job_id},
        )
        await session.commit()
    async with transaction(sessionmaker) as session:
        report = await queue.reap_stale(session)
    assert report[0]["action"] == "failed"
    async with transaction(sessionmaker) as session:
        task = await session.scalar(select(Task).where(Task.id == job_id))
        assert task.state == "failed" and task.result["reason"] == "stale_lease"


async def test_stop_all_cancels_and_bumps_stop_epoch(sessionmaker):
    node, _ = await make_node(sessionmaker)
    await enqueue(sessionmaker, "1")
    await enqueue(sessionmaker, "2")
    taken = await claim(sessionmaker, node)
    async with transaction(sessionmaker) as session:
        cancelled = await queue.stop_all(session)
    assert cancelled == 2
    async with transaction(sessionmaker) as session:
        spec = await session.scalar(select(RoyJobSpec).where(RoyJobSpec.task_id == uuid.UUID(taken.job["job_id"])))
        assert spec.stop_epoch == 1
        task = await session.scalar(select(Task).where(Task.id == uuid.UUID(taken.job["job_id"])))
        assert task.state == "cancelled" and task.result_outcome == "cancelled"


async def test_event_parser_dedup_and_stream_cursor(sessionmaker):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, "лог")
    lines = ["step 1: читаю файл", "error: boom", "done: REPORT.md готов"]
    async with transaction(sessionmaker) as session:
        assert await events.ingest_lines(session, job_id=uuid.UUID(job["job_id"]), node_id=uuid.UUID(node["node_id"]), lines=lines, offset=0) == 3
    async with transaction(sessionmaker) as session:
        assert await events.ingest_lines(session, job_id=uuid.UUID(job["job_id"]), node_id=uuid.UUID(node["node_id"]), lines=lines, offset=0) == 0
    async with transaction(sessionmaker) as session:
        page = await events.list_since(session, job_id=uuid.UUID(job["job_id"]))
    assert [item["kind"] for item in page] == ["step", "error", "done"]
    frame = events.format_sse(page[0])
    assert frame.startswith(f"id: {page[0]['event_id']}\nevent: roy\ndata: ")


async def test_audit_hash_chain_detects_tampering(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        for index in range(3):
            await audit.append(
                session,
                actor_kind="owner",
                actor_id=OWNER,
                action="roy.test",
                target=str(index),
                payload={"index": index},
            )
    async with transaction(sessionmaker) as session:
        assert await audit.verify(session) == {"ok": True, "checked": 3, "broken_at": None, "reason": None}

    async with owner_sessionmaker() as session:
        rows = (await session.scalars(select(RoyAuditLog).order_by(RoyAuditLog.seq))).all()
        rows[1].payload = {"index": "подменено"}
        # 0071 включила append-only триггер на roy_audit_log (dontdo B21): подмена запрещена.
        with pytest.raises(IntegrityError):
            await session.commit()
    async with transaction(sessionmaker) as session:
        assert await audit.verify(session) == {"ok": True, "checked": 3, "broken_at": None, "reason": None}


@pytest.fixture
async def client(sessionmaker, monkeypatch):
    import swarmdeck.api.app as app_module

    # Волны 2/3 монтируют те же пути (/nodes, /jobs); здесь проверяем именно API ядра волны 1.
    monkeypatch.setattr(app_module, "discover_routers", lambda: [])
    from swarmdeck.api.routes.roy_control import NodeList, get_nodes

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.include_router(roy_router)
    # Единственный маршрут списка узлов живёт в панельном роутере (owner-scoped); ядро его не дублирует.
    app.add_api_route("/api/roy/nodes", get_nodes, methods=["GET"], response_model=NodeList)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


async def test_api_full_cycle_and_node_token_is_not_leaked(client, sessionmaker):
    created = await client.post(
        "/api/roy/nodes",
        json={"name": "chi1", "host": "127.0.0.1", "roles": ["swarmdeck"], "max_agents": 2},
    )
    assert created.status_code == 201
    body = created.json()
    token = body["node_token"]
    assert "token_hash" not in body["node"]

    listed = await client.get("/api/roy/nodes")
    assert listed.status_code == 200 and "node_token" not in listed.text

    job = await client.post("/api/roy/jobs", json={"prompt": "сделай", "title": "api", "priority": 3})
    assert job.status_code == 201
    job_id = job.json()["job"]["job_id"]

    unauthorized = await client.post("/api/roy/claim", json={})
    assert unauthorized.status_code == 401

    headers = {"Authorization": f"Bearer {token}"}
    claimed = await client.post("/api/roy/claim", json={"free_ram_mb": 4096, "disk_free_gb": 50}, headers=headers)
    assert claimed.status_code == 200
    taken = claimed.json()["job"]
    assert taken["job_id"] == job_id

    beat = await client.post(
        f"/api/roy/jobs/{job_id}/heartbeat", json={"lease_epoch": taken["lease_epoch"]}, headers=headers
    )
    assert beat.status_code == 200 and beat.json()["job"]["state"] == "running"

    log = await client.post(
        f"/api/roy/jobs/{job_id}/events",
        json={"lines": ["step: работаю", "done: REPORT.md"], "offset": 0},
        headers=headers,
    )
    assert log.status_code == 200 and log.json()["inserted"] == 2

    done = await client.post(
        f"/api/roy/jobs/{job_id}/complete",
        json={"state": "done", "lease_epoch": taken["lease_epoch"], "result": {"tests": "passed"}},
        headers=headers,
    )
    assert done.status_code == 200 and done.json()["job"]["state"] == "done"

    detail = await client.get(f"/api/roy/jobs/{job_id}")
    assert detail.status_code == 200 and detail.json()["job"]["result"] == {"tests": "passed"}

    verified = await client.get("/api/roy/audit/verify")
    assert verified.json()["chain"]["ok"] is True
    audit_items = (await client.get("/api/roy/audit")).json()["items"]
    assert [item["action"] for item in audit_items][:2] == ["roy.job.enqueued", "roy.node.created"]

async def test_sse_stream_resumes_from_last_event_id(sessionmaker):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, "sse")
    async with transaction(sessionmaker) as session:
        await events.ingest_lines(
            session,
            job_id=uuid.UUID(job["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lines=["step: один", "step: два"],
            offset=0,
        )
    async with transaction(sessionmaker) as session:
        page = await events.list_since(session, job_id=uuid.UUID(job["job_id"]))
    first_id = page[0]["event_id"]

    class FakeRequest:
        def __init__(self, headers):
            self.headers = headers
            self.app = SimpleNamespace(state=SimpleNamespace(sessionmaker=sessionmaker))

        async def is_disconnected(self):
            return False

    auth = AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.owner, owner_id=OWNER)
    response = await stream_events(
        FakeRequest({"last-event-id": str(first_id)}),
        since=0,
        job_id=uuid.UUID(job["job_id"]),
        auth=auth,
    )
    iterator = response.body_iterator
    assert await anext(iterator) == ": heartbeat\n\n"
    frame = await anext(iterator)
    await iterator.aclose()
    assert f"id: {page[1]['event_id']}" in frame and "step: два" in frame
