"""Owner API and PostgreSQL persistence for unique agent names."""

import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentName
from swarmdeck.core.models.roy_control import RoyAuditLog
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=21)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


def command(payload, *, revision=None):
    return {
        "schema_version": "0.2",
        "command_id": str(uuid.uuid4()),
        "expected_revision": revision,
        "payload": payload,
    }


def task_payload(goal):
    return {
        "goal": goal, "role": "researcher", "important": False,
        "input_artifact_ids": [], "template_id": None, "template_revision": None,
    }


async def create_task(client, goal):
    response = await client.post("/api/tasks", json=command(task_payload(goal)))
    assert response.status_code == 201
    return response.json()["result"]


async def test_names_are_assigned_unique_listed_and_renamed_with_revision_audit(client, sessionmaker):
    first = await create_task(client, "найти первый источник")
    assert first["agent_name"]

    listed = await client.get("/api/agent-names")
    assert listed.status_code == 200
    first_name = next(item for item in listed.json()["items"] if item["task_id"] == first["task_id"])
    assert first_name["name"] == first["agent_name"]
    assert first_name["role"] == "researcher" and first_name["revision"] == "1"

    renamed = await client.patch(
        f"/api/agent-names/{first_name['id']}", json=command({"name": "Кузя"}, revision="1")
    )
    assert renamed.status_code == 200
    assert renamed.json()["result"]["name"] == "Кузя"
    assert renamed.json()["result"]["revision"] == "2"

    stale = await client.patch(
        f"/api/agent-names/{first_name['id']}", json=command({"name": "Кузьма"}, revision="1")
    )
    assert stale.status_code == 409 and stale.json()["error"]["code"] == ErrorCode.stale_revision.value
    async with transaction(sessionmaker) as session:
        # После 0071 журнал един: старая форма лежит в payload `roy_audit_log`.
        audits = (await session.scalars(select(RoyAuditLog).where(
            RoyAuditLog.payload["entity_type"].astext == "agent_name",
            RoyAuditLog.payload["entity_id"].astext == first_name["id"],
        ))).all()
        assert len(audits) == 1 and audits[0].payload["before_state"] == {"name": first_name["name"]}
        record = await session.scalar(select(AgentName).where(AgentName.id == uuid.UUID(first_name["id"])))
        assert record.previous_names == [first_name["name"]]


async def test_agent_names_are_unique_and_not_reused_after_rename(client):
    first = await create_task(client, "первая задача")
    items = (await client.get("/api/agent-names")).json()["items"]
    record = next(item for item in items if item["task_id"] == first["task_id"])
    old_name = record["name"]
    response = await client.patch(
        f"/api/agent-names/{record['id']}", json=command({"name": "Свежак"}, revision="1")
    )
    assert response.status_code == 200
    second = await create_task(client, "вторая задача")
    assert second["agent_name"] != old_name
    assert second["agent_name"] != "Свежак"

    items = (await client.get("/api/agent-names")).json()["items"]
    second_record = next(item for item in items if item["task_id"] == second["task_id"])
    conflict = await client.patch(
        f"/api/agent-names/{record['id']}",
        json=command({"name": second_record["name"]}, revision="2"),
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == ErrorCode.state_conflict.value


async def test_replaying_task_creation_does_not_allocate_another_name(client):
    body = command(task_payload("одна операция создания"))
    first = await client.post("/api/tasks", json=body)
    again = await client.post("/api/tasks", json=body)
    assert first.status_code == again.status_code == 201
    assert first.json()["result"]["agent_name"] == again.json()["result"]["agent_name"]
    assert again.json()["replayed"] is True
    listed = await client.get("/api/agent-names")
    assert len(listed.json()["items"]) == 1


async def test_starting_a_run_attaches_it_to_the_existing_task_name(sessionmaker):
    run = await start_run(sessionmaker, first_heartbeat=False)
    async with transaction(sessionmaker) as session:
        named = await session.scalar(select(AgentName).where(AgentName.task_id == uuid.UUID(run.task_id)))
        assert named is not None
        assert named.run_id == uuid.UUID(run.run_id) and named.role == "researcher"
