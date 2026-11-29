"""Плотный режим (L8-DENSE) на PostgreSQL: runtime задачи, раздельные слоты, declaration.

Приёмка: задача требует runtime=process|in-process; узел объявляет ёмкость лёгких/тяжёлых
слотов в реестре; планировщик не отдаёт задачу узлу без свободного слота нужного типа.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.roy_control import RoyJobSpec, RoyNode
from swarmdeck.roy_control import nodes, queue
from swarmdeck.roy_control.routes import router as roy_router
from swarmdeck.services.common import db_now
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=101)


@pytest.fixture
async def client(sessionmaker, monkeypatch):
    import swarmdeck.api.app as app_module

    monkeypatch.setattr(app_module, "discover_routers", lambda: [])
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.include_router(roy_router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as value:
        yield value


async def make_node(sessionmaker, *, name="chi1", roles=("swarmdeck",), max_agents=1, max_light_agents=0):
    async with transaction(sessionmaker) as session:
        return await nodes.register(
            session,
            name=name,
            host="127.0.0.1",
            api_base="http://127.0.0.1:8001",
            roles=list(roles),
            max_agents=max_agents,
            max_light_agents=max_light_agents,
            owner_id=OWNER,
        )


async def enqueue(sessionmaker, prompt="задача", **kwargs):
    async with transaction(sessionmaker) as session:
        return await queue.enqueue(session, prompt=prompt, owner_id=OWNER, **kwargs)


async def claim(sessionmaker, node, *, runtime=None, **capacity):
    async with transaction(sessionmaker) as session:
        return await queue.claim(
            session, node_id=uuid.UUID(node["node_id"]), capacity=capacity, runtime=runtime
        )


async def node_row(sessionmaker, node):
    async with transaction(sessionmaker) as session:
        return await session.scalar(
            select(RoyNode).where(RoyNode.node_id == uuid.UUID(node["node_id"]))
        )


async def test_enqueue_runtime_view_and_validation(sessionmaker):
    light = await enqueue(sessionmaker, "разведай", runtime="in-process", params={"light_kind": "recon"})
    assert light["runtime"] == "in-process"
    assert light["light_kind"] == "recon"
    heavy = await enqueue(sessionmaker, "тяжёлая")
    assert heavy["runtime"] == "process"
    assert heavy["light_kind"] is None
    with pytest.raises(SwarmError) as caught:
        await enqueue(sessionmaker, "x", runtime="threads")
    assert caught.value.code is ErrorCode.validation_error
    with pytest.raises(SwarmError) as caught:
        await enqueue(sessionmaker, "x", runtime="in-process", params={"light_kind": "nope"})
    assert caught.value.code is ErrorCode.validation_error
    with pytest.raises(SwarmError) as caught:
        await enqueue(sessionmaker, "x", runtime="process", params={"light_kind": "recon"})
    assert caught.value.code is ErrorCode.validation_error


async def test_enqueue_idempotency_runtime_conflict(sessionmaker):
    await enqueue(sessionmaker, "одна", runtime="process", idempotency_key="k1")
    with pytest.raises(SwarmError) as caught:
        await enqueue(sessionmaker, "одна", runtime="in-process", idempotency_key="k1")
    assert caught.value.code is ErrorCode.idempotency_conflict
    replay = await enqueue(sessionmaker, "одна", runtime="process", idempotency_key="k1")
    assert replay["replayed"] is True


async def test_light_job_not_claimed_without_declared_light_slots(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=2, max_light_agents=0)
    await enqueue(sessionmaker, "лёгкая", runtime="in-process")
    result = await claim(sessionmaker, node)
    assert result.job is None
    assert result.reason == "node_at_capacity"


async def test_light_claimed_when_heavy_slots_full(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=1, max_light_agents=2)
    heavy = await enqueue(sessionmaker, "тяжёлая", runtime="process")
    light = await enqueue(sessionmaker, "лёгкая", runtime="in-process")
    taken_heavy = await claim(sessionmaker, node, runtime="process")
    assert taken_heavy.job["job_id"] == heavy["job_id"]
    row = await node_row(sessionmaker, node)
    assert row.active_slots == 1 and row.active_light_slots == 0
    # тяжёлые слоты заняты, но лёгкая задача берётся в свой слот
    taken_light = await claim(sessionmaker, node)
    assert taken_light.job["job_id"] == light["job_id"]
    assert taken_light.job["runtime"] == "in-process"
    row = await node_row(sessionmaker, node)
    assert row.active_slots == 1 and row.active_light_slots == 1


async def test_light_slots_full_blocks_light(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=2, max_light_agents=1)
    await enqueue(sessionmaker, "лёгкая 1", runtime="in-process")
    await enqueue(sessionmaker, "лёгкая 2", runtime="in-process")
    first = await claim(sessionmaker, node)
    assert first.job is not None
    second = await claim(sessionmaker, node)
    assert second.job is None and second.reason == "node_at_capacity"
    row = await node_row(sessionmaker, node)
    assert row.active_light_slots == 1 and row.active_slots == 0


async def test_light_tasks_do_not_consume_heavy_slots(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=1, max_light_agents=50)
    for i in range(50):
        await enqueue(sessionmaker, f"лёгкая {i}", runtime="in-process", params={"light_kind": "check"})
    heavy = await enqueue(sessionmaker, "тяжёлая", runtime="process")
    for i in range(50):
        taken = await claim(sessionmaker, node, runtime="in-process")
        assert taken.job is not None, f"лёгкая {i} не взялась"
    row = await node_row(sessionmaker, node)
    assert row.active_light_slots == 50 and row.active_slots == 0
    # тяжёлый слот свободен, несмотря на 50 лёгких задач
    taken_heavy = await claim(sessionmaker, node, runtime="process")
    assert taken_heavy.job["job_id"] == heavy["job_id"]
    row = await node_row(sessionmaker, node)
    assert row.active_slots == 1 and row.active_light_slots == 50


async def test_complete_and_cancel_release_light_slot(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=1, max_light_agents=2)
    job = await enqueue(sessionmaker, "лёгкая", runtime="in-process")
    taken = await claim(sessionmaker, node)
    assert (await node_row(sessionmaker, node)).active_light_slots == 1
    async with transaction(sessionmaker) as session:
        await queue.complete(
            session,
            job_id=uuid.UUID(job["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken.job["lease_epoch"],
            state="done",
            result={"ok": True},
        )
    assert (await node_row(sessionmaker, node)).active_light_slots == 0

    job2 = await enqueue(sessionmaker, "лёгкая 2", runtime="in-process")
    await claim(sessionmaker, node)
    assert (await node_row(sessionmaker, node)).active_light_slots == 1
    async with transaction(sessionmaker) as session:
        await queue.cancel(session, job_id=uuid.UUID(job2["job_id"]))
    assert (await node_row(sessionmaker, node)).active_light_slots == 0


async def test_claim_declaration_updates_registry(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=1, max_light_agents=0)
    await enqueue(sessionmaker, "лёгкая", runtime="in-process")
    refused = await claim(sessionmaker, node)
    assert refused.job is None
    # воркер объявляет ёмкость лёгких слотов в claim — она сохраняется в реестре
    taken = await claim(sessionmaker, node, light_slots=64)
    assert taken.job is not None and taken.job["runtime"] == "in-process"
    row = await node_row(sessionmaker, node)
    assert row.max_light_agents == 64 and row.active_light_slots == 1


async def test_claim_runtime_filter_selects_type(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=2, max_light_agents=2)
    heavy = await enqueue(sessionmaker, "тяжёлая", runtime="process")
    light = await enqueue(sessionmaker, "лёгкая", runtime="in-process")
    only_light = await claim(sessionmaker, node, runtime="in-process")
    assert only_light.job["job_id"] == light["job_id"]
    only_heavy = await claim(sessionmaker, node, runtime="process")
    assert only_heavy.job["job_id"] == heavy["job_id"]


async def test_explain_light_slot_reasons(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=1, max_light_agents=0)
    job = await enqueue(sessionmaker, "лёгкая", runtime="in-process")
    async with transaction(sessionmaker) as session:
        row = await nodes.get(session, uuid.UUID(node["node_id"]))
        explained = await queue.explain(
            session,
            await session.get(Task, uuid.UUID(job["job_id"])),
            await session.get(RoyJobSpec, uuid.UUID(job["job_id"])),
            row,
        )
    assert "no_light_slots_declared" in explained["reasons"]


async def test_reap_stale_releases_light_slots(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=1, max_light_agents=2)
    await enqueue(sessionmaker, "лёгкая", runtime="in-process")
    taken = await claim(sessionmaker, node)
    assert (await node_row(sessionmaker, node)).active_light_slots == 1
    async with transaction(sessionmaker) as session:
        spec = await session.get(RoyJobSpec, uuid.UUID(taken.job["job_id"]))
        spec.last_heartbeat_at = await db_now(session) - timedelta(hours=1)
    async with transaction(sessionmaker) as session:
        report = await queue.reap_stale(session, minutes=15)
    assert any(item["job_id"] == taken.job["job_id"] for item in report)
    assert (await node_row(sessionmaker, node)).active_light_slots == 0


async def test_http_light_job_lifecycle_with_declaration(client):
    created = await client.post(
        "/api/roy/nodes",
        json={"name": "dense-http", "roles": ["swarmdeck"], "max_agents": 1, "max_light_agents": 0},
    )
    assert created.status_code == 201
    body = created.json()
    token = body["node_token"]
    assert body["node"]["max_light_agents"] == 0

    job = await client.post(
        "/api/roy/jobs",
        json={"prompt": "разведай", "runtime": "in-process", "params": {"light_kind": "check"}},
    )
    assert job.status_code == 201
    assert job.json()["job"]["runtime"] == "in-process"
    job_id = job.json()["job"]["job_id"]

    headers = {"Authorization": f"Bearer {token}"}
    # без объявления лёгких слотов задача не берётся
    refused = await client.post("/api/roy/claim", json={}, headers=headers)
    assert refused.status_code == 204
    assert refused.headers["X-Roy-Reason"] == "node_at_capacity"
    # воркер объявляет ёмкость и просит лёгкий рантайм
    taken = await client.post(
        "/api/roy/claim", json={"light_slots": 100, "runtime": "in-process"}, headers=headers
    )
    assert taken.status_code == 200
    assert taken.json()["job"]["job_id"] == job_id
    assert taken.json()["job"]["runtime"] == "in-process"

    detail = await client.get(f"/api/roy/jobs/{job_id}")
    assert detail.json()["job"]["state"] == "starting"
