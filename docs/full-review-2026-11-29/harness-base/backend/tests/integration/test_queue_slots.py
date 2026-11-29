"""P17/P18/P19: атомарные слоты, draining узла, отмена с stop_epoch и деревом детей."""

from __future__ import annotations

import asyncio
import uuid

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


async def make_node(sessionmaker, *, name="chi1", roles=("swarmdeck",), max_agents=1):
    async with transaction(sessionmaker) as session:
        return await nodes.register(
            session,
            name=name,
            host="127.0.0.1",
            api_base="http://127.0.0.1:8001",
            roles=list(roles),
            max_agents=max_agents,
            owner_id=OWNER,
        )


async def enqueue(sessionmaker, prompt="задача", **kwargs):
    async with transaction(sessionmaker) as session:
        return await queue.enqueue(session, prompt=prompt, owner_id=OWNER, **kwargs)


async def claim(sessionmaker, node, **capacity):
    async with transaction(sessionmaker) as session:
        return await queue.claim(
            session, node_id=uuid.UUID(node["node_id"]), capacity=capacity
        )


async def node_row(sessionmaker, node):
    async with transaction(sessionmaker) as session:
        return await session.scalar(
            select(RoyNode).where(RoyNode.node_id == uuid.UUID(node["node_id"]))
        )


async def test_parallel_claim_at_one_slot_returns_single_claimed(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=1)
    first = await enqueue(sessionmaker, "первая")
    second = await enqueue(sessionmaker, "вторая")

    results = await asyncio.gather(claim(sessionmaker, node), claim(sessionmaker, node))
    taken = [result.job for result in results if result.job is not None]
    reasons = sorted(result.reason for result in results)

    assert len(taken) == 1
    assert taken[0]["job_id"] in {first["job_id"], second["job_id"]}
    assert reasons == ["claimed", "node_at_capacity"]
    assert (await node_row(sessionmaker, node)).active_slots == 1

    async with transaction(sessionmaker) as session:
        await queue.complete(
            session,
            job_id=uuid.UUID(taken[0]["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken[0]["lease_epoch"],
            state="done",
            result={"ok": True},
        )
    assert (await node_row(sessionmaker, node)).active_slots == 0

    retaken = await claim(sessionmaker, node)
    assert retaken.reason == "claimed" and retaken.job is not None
    assert retaken.job["job_id"] != taken[0]["job_id"]


async def test_node_draining_refuses_new_claims_and_keeps_running(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=2)
    running = await enqueue(sessionmaker, "уже идёт")
    taken = await claim(sessionmaker, node)
    assert taken.job["job_id"] == running["job_id"]

    async with transaction(sessionmaker) as session:
        view = await nodes.set_draining(session, uuid.UUID(node["node_id"]), True)
    assert view["draining"] is True

    queued = await enqueue(sessionmaker, "новая")
    refused = await claim(sessionmaker, node)
    assert refused.job is None and refused.reason == "node_draining"

    async with transaction(sessionmaker) as session:
        beat = await queue.heartbeat(
            session,
            job_id=uuid.UUID(taken.job["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken.job["lease_epoch"],
        )
    assert beat["state"] == "running"

    async with transaction(sessionmaker) as session:
        await nodes.set_draining(session, uuid.UUID(node["node_id"]), False)
        listed = await queue.list_jobs(
            session,
            state="queued",
            explain_for=await nodes.get(session, uuid.UUID(node["node_id"])),
        )
    explained = next(item for item in listed if item["job_id"] == queued["job_id"])
    assert explained["explain"]["ready"] is True

    retaken = await claim(sessionmaker, node)
    assert retaken.reason == "claimed" and retaken.job["job_id"] == queued["job_id"]


async def test_cancel_bumps_stop_epoch_and_heartbeat_returns_it(sessionmaker):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, "долгая")
    taken = await claim(sessionmaker, node)
    async with transaction(sessionmaker) as session:
        await queue.heartbeat(
            session,
            job_id=uuid.UUID(job["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken.job["lease_epoch"],
        )

    async with transaction(sessionmaker) as session:
        cancelled = await queue.cancel(session, job_id=uuid.UUID(job["job_id"]))
    assert cancelled["state"] == "cancelled"
    assert cancelled["stop_epoch"] == taken.job["stop_epoch"] + 1
    assert (await node_row(sessionmaker, node)).active_slots == 0

    # Воркер получает stop_epoch штатным heartbeat, а не теряет задачу молча.
    async with transaction(sessionmaker) as session:
        beat = await queue.heartbeat(
            session,
            job_id=uuid.UUID(job["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken.job["lease_epoch"],
        )
    assert beat["state"] == "cancelled"
    assert beat["stop_epoch"] == cancelled["stop_epoch"]


async def test_cancel_parent_cancels_children_and_releases_slots(sessionmaker):
    node, _ = await make_node(sessionmaker, max_agents=2)
    parent = await enqueue(sessionmaker, "родитель")
    parent_taken = await claim(sessionmaker, node)
    assert parent_taken.job["job_id"] == parent["job_id"]

    child = await enqueue(sessionmaker, "ребёнок", node_pin=uuid.UUID(node["node_id"]))
    async with transaction(sessionmaker) as session:
        row = await session.scalar(select(Task).where(Task.id == uuid.UUID(child["job_id"])))
        row.parent_id = uuid.UUID(parent["job_id"])
        row.root_id = uuid.UUID(parent["job_id"])
        row.depth = 1
    child_taken = await claim(sessionmaker, node)
    assert child_taken.job["job_id"] == child["job_id"]

    async with transaction(sessionmaker) as session:
        cancelled = await queue.cancel(session, job_id=uuid.UUID(parent["job_id"]))
    assert cancelled["cancelled_children"] == 1

    async with transaction(sessionmaker) as session:
        tasks = {
            task.id: task
            for task in (
                await session.scalars(
                    select(Task).where(
                        Task.id.in_(
                            [uuid.UUID(parent["job_id"]), uuid.UUID(child["job_id"])]
                        )
                    )
                )
            ).all()
        }
        specs = {
            spec.task_id: spec
            for spec in (
                await session.scalars(
                    select(RoyJobSpec).where(
                        RoyJobSpec.task_id.in_(
                            [uuid.UUID(parent["job_id"]), uuid.UUID(child["job_id"])]
                        )
                    )
                )
            ).all()
        }
    assert all(task.state == "cancelled" for task in tasks.values())
    assert all(spec.stop_epoch == 1 for spec in specs.values())
    assert (await node_row(sessionmaker, node)).active_slots == 0

async def test_draining_route_refuses_claim_over_http(client):
    created = await client.post(
        "/api/roy/nodes",
        json={"name": "chi-http", "roles": ["swarmdeck"], "max_agents": 1},
    )
    assert created.status_code == 201
    body = created.json()
    node_id = body["node"]["node_id"]
    token = body["node_token"]

    drained = await client.post(
        f"/api/roy/nodes/{node_id}/draining", json={"draining": True}
    )
    assert drained.status_code == 200 and drained.json()["node"]["draining"] is True

    job = await client.post("/api/roy/jobs", json={"prompt": "не должна взяться"})
    assert job.status_code == 201

    claimed = await client.post(
        "/api/roy/claim", json={}, headers={"Authorization": f"Bearer {token}"}
    )
    assert claimed.status_code == 204
    assert claimed.headers["X-Roy-Reason"] == "node_draining"
    detail = await client.get(f"/api/roy/jobs/{job.json()['job']['job_id']}")
    assert detail.json()["job"]["state"] == "queued"
