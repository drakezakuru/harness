"""G1 additive wire compatibility, closed admission and exclusive routing."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from swarmdeck.agents.contracts import parse_bootstrap, verify_bootstrap
from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes import roy_control, roy_nodes
from swarmdeck.services import conductor, harness_context, orchestrator, planning, tasks
from swarmdeck.services.commands import CommandSpec, PrincipalKind
from swarmdeck.wire.c02_commands import CreateTaskPayload
from swarmdeck.wire.canonical import command_hash
from swarmdeck.wire.errors import ErrorCode, SwarmError

OWNER, NODE, CHAT = (uuid.UUID(int=i) for i in (901, 902, 903))
OLD = dict(goal="Check docs", role="coder", important=False, input_artifact_ids=[],
           template_id=None, template_revision=None)
CONTEXT = dict(execution="harness", server_id=str(NODE), chat_session_id=str(CHAT), workspace_revision="rev-test")


def spec(payload, kind="task.create"):
    return CommandSpec(OWNER, PrincipalKind.owner, kind, "tasks", uuid.uuid4(), None, None, payload)


@pytest.mark.parametrize("extension", [{}, dict(execution="default"),
    dict(execution="default", server_id=None, chat_session_id=None, workspace_revision=None)])
def test_pre_extension_hash_is_unchanged(extension):
    parsed = CreateTaskPayload.model_validate(OLD | extension)
    assert spec(parsed.model_dump(mode="json")).request_hash() == command_hash(
        command_kind="task.create", target_id=None, expected_revision=None, payload=OLD)
    assert spec(parsed.model_dump(mode="json"), "other.create").request_hash() != spec(OLD, "other.create").request_hash()


@pytest.mark.parametrize("bad", [dict(execution=None), dict(execution="future"),
    dict(server_id=str(NODE)), dict(execution="harness"), CONTEXT | dict(server_id=None),
    CONTEXT | dict(chat_session_id="opaque"), CONTEXT | dict(workspace_revision=" "),
    CONTEXT | dict(workspace_revision="x" * 129), CONTEXT | dict(owner_id=str(OWNER))])
def test_extension_rejects_null_missing_mixed_and_extra_fields(bad):
    with pytest.raises(ValidationError):
        CreateTaskPayload.model_validate(OLD | bad)


@pytest.mark.parametrize("field,value", [
    ("server_id", str(uuid.UUID(int=904))), ("chat_session_id", str(uuid.UUID(int=905))),
    ("workspace_revision", "rev-other"),
])
def test_harness_hash_includes_all_context(field, value):
    payload = CreateTaskPayload.model_validate(OLD | CONTEXT).model_dump(mode="json")
    assert spec(payload).request_hash() != spec(payload | {field: value}).request_hash()
    assert spec(payload).request_hash() != spec(OLD).request_hash()


@pytest.mark.asyncio
async def test_admission_without_registry_does_not_add_task(monkeypatch):
    monkeypatch.setattr(tasks, "_lock_control", AsyncMock(return_value=SimpleNamespace(paused=False)))
    monkeypatch.setattr(harness_context.roy_nodes, "get_node_profile", AsyncMock(return_value=dict(enabled=True, approval_state="active")))
    session = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(archived_at=None)), add=AsyncMock())
    with pytest.raises(SwarmError) as caught:
        await tasks.create_task(session, goal="Check docs", created_by=OWNER, role="coder", **CONTEXT)
    assert caught.value.code is ErrorCode.unsupported_feature
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_reserved_namespace_cannot_bypass_admission(monkeypatch):
    monkeypatch.setattr(tasks, "_lock_control", AsyncMock(return_value=SimpleNamespace(paused=False)))
    session = SimpleNamespace(add=AsyncMock())
    with pytest.raises(SwarmError) as caught:
        await tasks.create_task(session, goal="Check docs", created_by=OWNER, role="coder", params={"harness_v1": {}})
    assert caught.value.code is ErrorCode.validation_error
    session.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,approval,archived,expected", [
    (False, "active", None, ErrorCode.state_conflict),
    (True, "pending_owner", None, ErrorCode.state_conflict),
    (True, "active", "archived", ErrorCode.state_conflict),
    (True, "active", None, ErrorCode.unsupported_feature),
])
async def test_admission_checks_node_and_chat_state(monkeypatch, enabled, approval, archived, expected):
    monkeypatch.setattr(harness_context.roy_nodes, "get_node_profile",
        AsyncMock(return_value=dict(enabled=enabled, approval_state=approval)))
    session = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(archived_at=archived)))
    with pytest.raises(SwarmError) as caught:
        await harness_context.validate(session, owner_id=OWNER, **CONTEXT)
    assert caught.value.code is expected


@pytest.mark.asyncio
async def test_retry_spawn_and_roy_enqueue_do_not_downgrade_harness(monkeypatch):
    from swarmdeck.roy_control import queue
    task_id = uuid.uuid4()
    task = SimpleNamespace(params={"harness_v1": {}})
    monkeypatch.setattr(tasks, "_lock_control", AsyncMock(return_value=SimpleNamespace(paused=False)))
    monkeypatch.setattr(tasks, "_lock_task_tree", AsyncMock(return_value=(task, {task_id: task})))
    session = SimpleNamespace(add=AsyncMock())
    with pytest.raises(SwarmError) as retry:
        await tasks.retry_task(session, task_id, expected_revision="1")
    assert retry.value.code is ErrorCode.unsupported_feature
    with pytest.raises(SwarmError) as spawn:
        await tasks.spawn_child(session, task_id, run_id=uuid.uuid4(), run_token="synthetic",
            expected_revision="1", child_request_id=uuid.uuid4(), role="coder", goal="child")
    assert spawn.value.code is ErrorCode.unsupported_feature
    with pytest.raises(SwarmError) as enqueue:
        await queue.enqueue(session, prompt="Harness", params=task.params)
    assert enqueue.value.code is ErrorCode.unsupported_feature
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_real_app_has_one_control_list_and_export_precedes_uuid(monkeypatch):
    @asynccontextmanager
    async def transaction(_):
        yield object()
    monkeypatch.setattr(roy_control, "transaction", transaction)
    monkeypatch.setattr(roy_nodes, "transaction", transaction)
    metrics = dict.fromkeys(roy_control.NodeMetrics.model_fields)
    listing = AsyncMock(return_value=[dict(node_id=str(NODE), name="node", host="203.0.113.1", roles=[],
        max_agents=2, enabled=True, online=False, queue_depth=0, metrics=metrics, source="database")])
    monkeypatch.setattr(roy_nodes.roy_nodes, "list_control_nodes", listing)
    export_listing = AsyncMock(return_value=[])
    monkeypatch.setattr(roy_nodes.roy_nodes, "list_nodes", export_listing)
    auth = SimpleNamespace(authenticate=AsyncMock(return_value=AuthContext(
        principal_id=OWNER, principal_kind=PrincipalKind.owner, owner_id=OWNER)))
    app = create_app(object(), auth)
    # FastAPI 0.143 stores included routers lazily. Its effective contexts retain
    # inclusion order, prefixes and duplicates; older versions expose flat routes.
    effective_routes = [
        effective
        for route in app.routes
        for effective in (route.effective_route_contexts()
                          if hasattr(route, "effective_route_contexts") else [route])
    ]
    routes = [r for r in effective_routes if getattr(r, "path", None) == "/api/roy/nodes"
              and "GET" in getattr(r, "methods", ())]
    assert len(routes) == 1 and routes[0].endpoint is roy_control.get_nodes
    paths = [r.path for r in effective_routes if hasattr(r, "path")]
    assert paths.index("/api/roy/nodes/export") < paths.index("/api/roy/nodes/{node_id}")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/roy/nodes")
        assert response.status_code == 200, response.text
        roy_control.NodeList.model_validate(response.json())
        assert set(response.json()) == {"schema_version", "items"}
        assert response.json()["schema_version"] == "0.2"
        assert response.json()["items"][0]["source"] == "database"
        exported = await client.get("/api/roy/nodes/export")
        assert exported.status_code == 200 and exported.json()["schema_version"] == "0.1"
        # A synthetic non-owner must still hit the real owner guard, not the service.
        auth.authenticate.return_value = AuthContext(
            principal_id=OWNER, principal_kind=PrincipalKind.service, owner_id=OWNER)
        denied = await client.get("/api/roy/nodes")
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "forbidden"
    listing.assert_awaited_once()
    assert listing.call_args.kwargs == {"owner_id": OWNER}
    export_listing.assert_awaited_once()


@pytest.mark.asyncio
async def test_harness_dispatch_never_calls_planner_or_runtime(monkeypatch):
    @asynccontextmanager
    async def transaction(_):
        yield object()
    monkeypatch.setattr(orchestrator, "transaction", transaction)
    monkeypatch.setattr(orchestrator, "_closed_gate", AsyncMock(return_value=None))
    candidate = orchestrator.Candidate(str(uuid.uuid4()), "1", "coder", 5, 5, datetime.now(UTC), "harness")
    monkeypatch.setattr(orchestrator, "list_candidates", AsyncMock(return_value=[candidate]))
    monkeypatch.setattr(orchestrator.preemption, "preempt_cycle", AsyncMock(return_value=SimpleNamespace(preempted=[])))
    planner, launcher = SimpleNamespace(plan=AsyncMock()), SimpleNamespace(launch=AsyncMock())
    report = await orchestrator.dispatch_cycle(object(), object(), planner, launcher)
    assert not report.started and report.skipped == 1
    assert report.outcomes[candidate.task_id].reason == "harness adapter unavailable"
    planner.plan.assert_not_called()
    launcher.launch.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_rechecks_persisted_discriminator_under_locks(monkeypatch):
    @asynccontextmanager
    async def transaction(_):
        yield object()
    task_id = uuid.uuid4()
    monkeypatch.setattr(orchestrator, "transaction", transaction)
    monkeypatch.setattr(orchestrator, "_closed_gate", AsyncMock(return_value=None))
    candidate = orchestrator.Candidate(str(task_id), "1", "coder", 5, 5, datetime.now(UTC))
    monkeypatch.setattr(orchestrator, "list_candidates", AsyncMock(return_value=[candidate]))
    monkeypatch.setattr(orchestrator.preemption, "preempt_cycle", AsyncMock(return_value=SimpleNamespace(preempted=[])))
    monkeypatch.setattr(tasks, "_lock_control", AsyncMock())
    monkeypatch.setattr(tasks, "_lock_task_tree", AsyncMock(return_value=(None, {task_id: SimpleNamespace(params={"harness_v1": None})})))
    start = AsyncMock()
    monkeypatch.setattr(orchestrator.leases, "start_task", start)
    planner = SimpleNamespace(plan=AsyncMock(return_value=orchestrator.LaunchSpec(uuid.uuid4(), "sha256:" + "a" * 64)))
    launcher = SimpleNamespace(launch=AsyncMock())
    report = await orchestrator.dispatch_cycle(object(), object(), planner, launcher)
    assert report.skipped == 1 and not report.started
    tasks._lock_task_tree.assert_awaited_once()
    start.assert_not_called()
    launcher.launch.assert_not_called()


@pytest.mark.asyncio
async def test_role_planner_rejects_persisted_harness_before_capabilities(monkeypatch):
    @asynccontextmanager
    async def transaction(_):
        yield SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(params={"harness_v1": {}})))
    monkeypatch.setattr(planning, "transaction", transaction)
    assert await planning.RolePlanner(object(), adapter_digest="sha256:" + "a" * 64).plan(SimpleNamespace(task_id=str(uuid.uuid4()))) is None


@pytest.mark.asyncio
async def test_conductor_harness_uses_shared_create_and_default_uses_roy(monkeypatch):
    create = AsyncMock(side_effect=SwarmError(ErrorCode.unsupported_feature))
    queue = AsyncMock(return_value={"job_id": str(NODE)})
    monkeypatch.setattr(conductor.tasks, "create_task", create)
    monkeypatch.setattr(conductor.roy_queue, "enqueue", queue)
    with pytest.raises(SwarmError):
        await conductor.quick_start(object(), OWNER, "Check docs", **CONTEXT)
    create.assert_awaited_once()
    queue.assert_not_called()
    assert await conductor.quick_start(object(), OWNER, "Check docs") == {"task_id": str(NODE)}
    queue.assert_awaited_once()
    plan = SimpleNamespace(id=uuid.uuid4(), created_by=OWNER, session_id=CHAT, status="proposed", plan={"goal": "Harness plan"})
    monkeypatch.setattr(conductor, "_plan", AsyncMock(return_value=plan))
    queue.reset_mock()
    with pytest.raises(SwarmError) as caught:
        await conductor.launch_plan(object(), OWNER, plan.id, **CONTEXT)
    assert caught.value.code is ErrorCode.unsupported_feature
    assert create.await_count == 2 and plan.status == "proposed"
    queue.assert_not_called()


def harness_bootstrap():
    task, run, bundle = (str(uuid.UUID(int=i)) for i in (910, 911, 912))
    digest = "sha256:" + "a" * 64
    return dict(schema_version="0.2", task_id=task, run_id=run, run_epoch="1", task_revision="1",
        role="coder", subrole=None, goal="Check docs", workspace_ref=task,
        prompt_bundle=dict(bundle_id=bundle, revision="1", common_version_id=bundle,
            role_version_id=bundle, subrole_version_id=None, content_digest=digest, policy_revision="1"),
        adapter_ref=dict(name="harness", version="1", image_digest=digest), capabilities=[],
        checkpoint_artifact_id=None, execution="harness", harness_v1=dict(execution="harness",
            owner_id=str(OWNER), server_id=str(NODE), chat_session_id=str(CHAT), workspace_revision="rev-test",
            input_digest=digest, run_id=run, run_epoch="1", lease_epoch="2", stop_epoch="0", restore_epoch="0"))


def test_bootstrap_roundtrip_and_authenticated_fences():
    boot = parse_bootstrap(harness_bootstrap())
    assert parse_bootstrap(boot.model_dump(mode="json")) == boot
    verify_bootstrap(boot, run_id=boot.run_id, task_id=boot.task_id, execution="harness", harness_context=boot.harness_v1)
    with pytest.raises(SwarmError):
        verify_bootstrap(boot, run_id=boot.run_id, task_id=boot.task_id)
    with pytest.raises(SwarmError):
        verify_bootstrap(boot, run_id=boot.run_id, task_id=boot.task_id, execution="harness",
            harness_context=boot.harness_v1.model_copy(update={"lease_epoch": "3"}))


@pytest.mark.parametrize("field,value", [
    ("owner_id", str(uuid.UUID(int=920))), ("server_id", str(uuid.UUID(int=921))),
    ("chat_session_id", str(uuid.UUID(int=922))), ("workspace_revision", "rev-other"),
    ("input_digest", "sha256:" + "b" * 64), ("run_id", str(uuid.UUID(int=923))),
    ("run_epoch", "2"), ("lease_epoch", "3"), ("stop_epoch", "1"), ("restore_epoch", "1"),
])
def test_bootstrap_compares_entire_server_resolved_context(field, value):
    boot = parse_bootstrap(harness_bootstrap())
    trusted = boot.harness_v1.model_copy(update={field: value})
    with pytest.raises(SwarmError) as caught:
        verify_bootstrap(boot, run_id=boot.run_id, task_id=boot.task_id,
            execution="harness", harness_context=trusted)
    assert caught.value.code is ErrorCode.forbidden


@pytest.mark.parametrize("field,value", [("workspace_ref", str(CHAT)), ("harness_v1", None),
    ("execution", "default"), ("adapter_ref", dict(name="harness", version="", image_digest="sha256:" + "a" * 64))])
def test_bootstrap_rejects_inconsistent_context(field, value):
    with pytest.raises(SwarmError):
        parse_bootstrap(harness_bootstrap() | {field: value})
