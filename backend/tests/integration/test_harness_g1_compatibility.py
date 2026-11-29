"""G1 compatibility on migrated PostgreSQL and production owner cookie/CSRF auth."""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, update

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, CommandReceipt, Task, TaskHold, TaskWait
from swarmdeck.core.models.roy_control import RoyJobSpec, RoyNode
from swarmdeck.core.models.royal import ChatSession
from swarmdeck.roy_control import queue
from swarmdeck.services import orchestrator
from swarmdeck.testing.factories import make_task
from swarmdeck.wire.canonical import command_hash
from tests.integration.test_harness_owner_auth import (
    FOREIGN_OWNER,
    OWNER,
    credentials,
    login,
)
from tests.integration.test_harness_owner_auth import (
    client as client,
)
from tests.integration.test_harness_owner_auth import (
    nodes as nodes,
)
from tests.integration.test_harness_owner_auth import (
    owner_sessions as owner_sessions,
)

pytestmark = pytest.mark.pg

OLD = dict(goal="Check G1 compatibility", role="coder", important=False, input_artifact_ids=[],
           template_id=None, template_revision=None)


def command(payload):
    return dict(schema_version="0.2", command_id=str(uuid.uuid4()), expected_revision=None, payload=payload)


async def counts(sessionmaker):
    async with transaction(sessionmaker) as session:
        return tuple([await session.scalar(select(func.count()).select_from(model))
                      for model in (Task, AgentRun, RoyJobSpec)])


async def test_pre_extension_receipt_replays_same_task_after_extension(client, sessionmaker, owner_sessionmaker):
    issued = await login(client)
    envelope = command(OLD)
    response = await client.post("/api/tasks", json=envelope, headers=credentials(issued))
    assert response.status_code == 201, response.text
    original = response.json()
    old_hash = command_hash(command_kind="task.create", target_id=None, expected_revision=None, payload=OLD)
    # Seed the saved pre-extension canonical hash independently of the normalizer.
    async with transaction(owner_sessionmaker) as session:
        await session.execute(update(CommandReceipt).where(
            CommandReceipt.command_id == uuid.UUID(envelope["command_id"])
        ).values(request_hash=old_hash))
    envelope["payload"] = OLD | dict(execution="default", server_id=None, chat_session_id=None, workspace_revision=None)
    replay = await client.post("/api/tasks", json=envelope, headers=credentials(issued))
    assert replay.status_code == 201, replay.text
    assert replay.json()["replayed"] is True
    assert replay.json()["entity_ref"] == original["entity_ref"]
    assert await counts(sessionmaker) == (1, 0, 0)
    envelope["payload"]["goal"] = "Changed goal"
    conflict = await client.post("/api/tasks", json=envelope, headers=credentials(issued))
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"
    assert await counts(sessionmaker) == (1, 0, 0)


@pytest.mark.parametrize("node_kind,chat_owner,expected", [
    ("own", OWNER, "unsupported_feature"), ("foreign", OWNER, "not_found"),
    ("unowned", OWNER, "not_found"), ("missing", OWNER, "not_found"),
    ("own", FOREIGN_OWNER, "not_found"),
])
async def test_harness_admission_has_zero_inserts(client, nodes, sessionmaker, owner_sessionmaker, node_kind, chat_owner, expected):
    chat_id = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        session.add(ChatSession(id=chat_id, created_by=chat_owner, title="G1"))
    issued = await login(client)
    payload = OLD | dict(execution="harness", server_id=str(nodes[node_kind]),
        chat_session_id=str(chat_id), workspace_revision="rev-local-receipt-is-not-registry")
    response = await client.post("/api/tasks", json=command(payload), headers=credentials(issued))
    assert response.json()["error"]["code"] == expected, response.text
    assert response.status_code == (404 if expected == "not_found" else 422)
    assert await counts(sessionmaker) == (0, 0, 0)


async def test_harness_create_requires_real_csrf(client, nodes, sessionmaker):
    await login(client)
    payload = OLD | dict(execution="harness", server_id=str(nodes["own"]),
        chat_session_id=str(uuid.uuid4()), workspace_revision="rev-test")
    response = await client.post("/api/tasks", json=command(payload))
    assert response.status_code == 403
    assert await counts(sessionmaker) == (0, 0, 0)


@pytest.mark.parametrize("state", ["disabled", "pending", "archived-chat"])
async def test_harness_state_conflicts_before_insert(client, nodes, sessionmaker, owner_sessionmaker, state):
    from datetime import UTC, datetime
    chat_id = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        session.add(ChatSession(id=chat_id, created_by=OWNER, title="G1",
            archived_at=datetime.now(UTC) if state == "archived-chat" else None))
        if state != "archived-chat":
            values = {"enabled": False} if state == "disabled" else {"approval_state": "pending_owner"}
            await session.execute(update(RoyNode).where(RoyNode.node_id == nodes["own"]).values(**values))
    issued = await login(client)
    payload = OLD | dict(execution="harness", server_id=str(nodes["own"]),
        chat_session_id=str(chat_id), workspace_revision="rev-test")
    response = await client.post("/api/tasks", json=command(payload), headers=credentials(issued))
    assert response.status_code == 409 and response.json()["error"]["code"] == "state_conflict", response.text
    assert await counts(sessionmaker) == (0, 0, 0)


async def test_owner_list_export_and_task_root_scope(client, nodes, owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        own = await make_task(await session.connection(), created_by=OWNER)
        foreign = await make_task(await session.connection(), created_by=FOREIGN_OWNER)
        child = await make_task(await session.connection(), parent_id=own, root_id=own, created_by=FOREIGN_OWNER)
    issued = await login(client)
    listing = await client.get("/api/roy/nodes")
    assert listing.status_code == 200, listing.text
    assert [n["node_id"] for n in listing.json()["items"]] == [str(nodes["own"])]
    assert {"online", "queue_depth", "metrics", "source"} <= listing.json()["items"][0].keys()
    exported = await client.get("/api/roy/nodes/export")
    assert exported.status_code == 200, exported.text
    assert [n["name"] for n in exported.json()["items"]] == ["eauth-own"]
    page = await client.get("/api/tasks")
    assert page.status_code == 200, page.text
    assert {t["task_id"] for t in page.json()["items"]} == {str(own), str(child)}
    assert (await client.get(f"/api/tasks/{child}")).status_code == 200
    for path in (f"/api/tasks/{foreign}", f"/api/tasks/{foreign}/result",
                 f"/api/v1/royal/tasks/{foreign}/steer", f"/api/v1/royal/tasks/{foreign}/stream"):
        response = await client.get(path)
        assert response.status_code == 404, (path, response.text)
    response = await client.post(f"/api/v1/royal/tasks/{foreign}/steer", json={"text": "foreign"}, headers=credentials(issued))
    assert response.status_code == 404
    body = command({"subtree": False}) | {"expected_revision": "1"}
    response = await client.post(f"/api/tasks/{foreign}/cancel", json=body, headers=credentials(issued))
    assert response.status_code == 404


@pytest.mark.parametrize("state", ["waiting", "paused"])
async def test_task_asks_http_is_scoped_to_root_owner(client, owner_sessionmaker, state):
    expected = {}
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        own = await make_task(conn, created_by=OWNER, goal="own-root-goal")
        foreign = await make_task(conn, created_by=FOREIGN_OWNER, goal="foreign-root-goal")
        own_child = await make_task(conn, parent_id=own, root_id=own,
            created_by=FOREIGN_OWNER, goal="own-root-foreign-child-goal")
        foreign_child = await make_task(conn, parent_id=foreign, root_id=foreign,
            created_by=OWNER, goal="foreign-root-own-child-goal")
        for task_id, label in ((own, "own-root"), (foreign, "foreign-root"),
                               (own_child, "own-root-foreign-child"),
                               (foreign_child, "foreign-root-own-child")):
            wait_id, question_id = uuid.uuid4(), uuid.uuid4()
            choices = [{"choice_id": str(uuid.uuid4()), "label": f"{label}-choice"}]
            session.add(TaskWait(wait_id=wait_id, task_id=task_id, generation=1,
                reason="owner", question_id=question_id, question=f"{label}-question",
                choices=choices, satisfied=False))
            await session.flush()
            if state == "paused":
                session.add(TaskHold(hold_id=uuid.uuid4(), task_id=task_id,
                    kind="owner", reason="G1 paused owner question"))
            await session.execute(update(Task).where(Task.id == task_id).values(
                state=state, wait_id=wait_id, wait_generation=1,
                resume_state="waiting" if state == "paused" else None))
            expected[str(task_id)] = dict(goal_preview=f"{label}-goal",
                question_id=str(question_id), question=f"{label}-question", choices=choices)

    def assert_no_leak(response, task_ids):
        for task_id in task_ids:
            item = expected[str(task_id)]
            for value in (str(task_id), item["goal_preview"], item["question_id"],
                          item["question"], item["choices"][0]["choice_id"],
                          item["choices"][0]["label"]):
                assert value not in response.text

    unauthorized = await client.get("/api/tasks/asks")
    assert unauthorized.status_code == 401, unauthorized.text
    assert_no_leak(unauthorized, (own, foreign, own_child, foreign_child))
    await login(client)
    response = await client.get("/api/tasks/asks")
    assert response.status_code == 200, response.text
    assert response.json()["schema_version"] == "0.2"
    items = response.json()["items"]
    assert len(items) == 2
    assert {item["task_id"] for item in items} == {str(own), str(own_child)}
    for item in items:
        assert {key: item[key] for key in expected[item["task_id"]]} == expected[item["task_id"]]
        assert item["state"] == state
    assert_no_leak(response, (foreign, foreign_child))

    # Foreign questions remain open: an owner with no open asks gets an empty list.
    async with transaction(owner_sessionmaker) as session:
        await session.execute(update(TaskWait).where(TaskWait.task_id.in_((own, own_child))).values(
            satisfied=True, satisfied_at=func.now()))
    empty = await client.get("/api/tasks/asks")
    assert empty.status_code == 200, empty.text
    assert empty.json() == {"schema_version": "0.2", "items": []}
    assert_no_leak(empty, (own, foreign, own_child, foreign_child))


async def test_session_lookup_is_owner_scoped(client, owner_sessionmaker):
    foreign = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        session.add(ChatSession(id=foreign, created_by=FOREIGN_OWNER, title="Foreign"))
    await login(client)
    for suffix in ("messages", "export", "export.json"):
        response = await client.get(f"/api/v1/royal/sessions/{foreign}/{suffix}")
        assert response.status_code == 404, (suffix, response.text)


async def test_legacy_claim_and_c01_exclude_persisted_harness_concurrently(sessionmaker, owner_sessionmaker, nodes):
    async with transaction(owner_sessionmaker) as session:
        harness_id = await make_task(await session.connection(), created_by=OWNER, role="coder")
        await session.execute(update(Task).where(Task.id == harness_id).values(params={"harness_v1": {"execution": "harness"}}))
        session.add(RoyJobSpec(task_id=harness_id, owner_id=OWNER, role="coder", zone="swarmdeck"))
        default = await queue.enqueue(session, prompt="Default legacy job", owner_id=OWNER, role="coder")
    async def c01():
        async with transaction(sessionmaker) as session:
            return await orchestrator.list_candidates(session)
    async def legacy():
        async with transaction(sessionmaker) as session:
            return await queue.claim(session, node_id=nodes["own"], capacity={})
    candidates, claim = await asyncio.gather(c01(), legacy())
    assert harness_id not in {uuid.UUID(c.task_id) for c in candidates}
    assert claim.job is not None and claim.job["job_id"] == default["job_id"]
    async with transaction(sessionmaker) as session:
        harness = await session.get(Task, harness_id)
        assert harness.state == "queued" and harness.active_run_id is None
        assert await session.scalar(select(func.count()).select_from(AgentRun)) == 0


async def test_harness_without_roy_spec_is_unavailable_to_both_paths(sessionmaker, owner_sessionmaker, nodes, monkeypatch):
    async with transaction(owner_sessionmaker) as session:
        task_id = await make_task(await session.connection(), created_by=OWNER, role="coder")
        await session.execute(update(Task).where(Task.id == task_id).values(params={"harness_v1": None}))
    async with transaction(sessionmaker) as session:
        candidates = await orchestrator.list_candidates(session)
    assert candidates == []
    # Only global readiness/preemption are bypassed: real SQL excludes the candidate.
    # No planner, launch, start_task or claim SQL is mocked.
    monkeypatch.setattr(orchestrator, "_closed_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(orchestrator.preemption, "preempt_cycle", AsyncMock(return_value=SimpleNamespace(preempted=[])))
    planner, launcher = SimpleNamespace(plan=AsyncMock()), SimpleNamespace(launch=AsyncMock())
    async def c01():
        return await orchestrator.dispatch_cycle(sessionmaker, object(), planner, launcher)
    async def legacy():
        async with transaction(sessionmaker) as session:
            return await queue.claim(session, node_id=nodes["own"], capacity={})
    report, claim = await asyncio.gather(c01(), legacy())
    assert not report.started and report.skipped == 0 and claim.job is None
    planner.plan.assert_not_called()
    launcher.launch.assert_not_called()
    async with transaction(sessionmaker) as session:
        task = await session.get(Task, task_id)
        assert task.state == "queued" and task.active_run_id is None
    assert await counts(sessionmaker) == (1, 0, 0)


async def test_unavailable_harness_backlog_does_not_starve_default_dispatch(
    sessionmaker, owner_sessionmaker, recorded_events,
):
    from datetime import UTC, datetime, timedelta

    from tests.integration.test_orchestrator import FakeActuator, FakePlanner, boot, leader

    unavailable = []
    namespace_values = [None, {}, {"execution": "harness"}, {"execution": "default"}, False, "malformed"]
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        # All unavailable jobs sort ahead of the eligible default job, without RoyJobSpec.
        for index in range(orchestrator.CANDIDATE_LIMIT + 1):
            task_id = await make_task(conn, created_by=OWNER, priority=5,
                queued_at=datetime.now(UTC) - timedelta(hours=1))
            await session.execute(update(Task).where(Task.id == task_id).values(
                params={"harness_v1": namespace_values[index % len(namespace_values)]}))
            unavailable.append(task_id)
        default_id = await make_task(conn, created_by=OWNER, priority=5)
    assert await counts(sessionmaker) == (len(unavailable) + 1, 0, 0)

    await boot(sessionmaker)
    _, leadership = await leader(sessionmaker)
    planner, launcher = FakePlanner(), FakeActuator(sessionmaker)
    # Production SQL, gates, dispatch and start_task; only planner/actuator are local stubs.
    report = await orchestrator.dispatch_cycle(sessionmaker, leadership, planner, launcher)
    assert report.stopped is None and report.skipped == 0 and report.waiting_resource == 0
    assert planner.seen == launcher.launched == [str(default_id)]
    assert [started.task_id for started in report.started] == [str(default_id)]
    async with transaction(sessionmaker) as session:
        default = await session.get(Task, default_id)
        assert default.state == "running" and default.active_run_id is not None
        queued = (await session.scalars(select(Task).where(Task.id.in_(unavailable)))).all()
        assert len(queued) == len(unavailable)
        assert all(task.state == "queued" and task.active_run_id is None for task in queued)
        assert await session.scalar(select(func.count()).select_from(AgentRun).where(
            AgentRun.task_id.in_(unavailable))) == 0
    assert await counts(sessionmaker) == (len(unavailable) + 1, 1, 0)


async def test_candidate_sql_matches_reserved_namespace_discriminator(sessionmaker, owner_sessionmaker):
    from swarmdeck.services.harness_context import is_harness

    expected = set()
    shapes = [
        {}, {"execution": "harness"}, {"nested": {"harness_v1": None}},
        None, [], ["harness_v1"], "harness_v1", 42, False,
        {"harness_v1": None}, {"harness_v1": {}}, {"harness_v1": False},
        {"harness_v1": []}, {"harness_v1": "malformed"},
        {"harness_v1": {"execution": "harness"}}, {"harness_v1": {"execution": "default"}},
    ]
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        for params in shapes:
            task_id = await make_task(conn, created_by=OWNER)
            await session.execute(update(Task).where(Task.id == task_id).values(params=params))
            if not is_harness(params):
                expected.add(str(task_id))
    async with transaction(sessionmaker) as session:
        candidates = await orchestrator.list_candidates(session)
    assert {candidate.task_id for candidate in candidates} == expected
    assert all(candidate.execution == "default" for candidate in candidates)


async def test_legacy_claim_uses_the_same_discriminator_as_c01(sessionmaker, owner_sessionmaker, nodes):
    from swarmdeck.services.harness_context import is_harness

    shapes = [["harness_v1"], "harness_v1", {"harness_v1": None}, {"harness_v1": {"execution": "harness"}}]
    ids = {}
    async with transaction(owner_sessionmaker) as session:
        conn = await session.connection()
        for index, params in enumerate(shapes):
            task_id = await make_task(conn, created_by=OWNER, role="coder")
            await session.execute(update(Task).where(Task.id == task_id).values(params=params))
            session.add(RoyJobSpec(task_id=task_id, owner_id=OWNER, role="coder", zone="swarmdeck"))
            ids[index] = task_id
    claimed = set()
    for _ in shapes:
        async with transaction(sessionmaker) as session:
            result = await queue.claim(session, node_id=nodes["own"], capacity={})
            if result.job is None:
                break
            claimed.add(uuid.UUID(result.job["job_id"]))
    assert claimed == {ids[i] for i, params in enumerate(shapes) if not is_harness(params)}
