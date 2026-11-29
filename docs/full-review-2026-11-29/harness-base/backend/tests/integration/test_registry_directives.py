"""Synthetic private-PG regression of registry intents, fences, receipts and retention."""

import asyncio
import hashlib
import uuid

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.agents.service_port import ServicePort
from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.agent_registry import AgentRegistryEntry
from swarmdeck.core.models.core import AgentRun, CommandReceipt, Task
from swarmdeck.core.models.registry_directives import RegistryDirective
from swarmdeck.core.models.royal import TaskOverride
from swarmdeck.serve import ADAPTER_DIGEST
from swarmdeck.services import agent_registry, leases, steering
from swarmdeck.services import registry_directives as directives
from swarmdeck.testing.factories import make_run, make_task
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=831)
OTHER = uuid.UUID(int=832)
TOKEN = "synthetic-registry-run-token"
# Deliberately independent of the current adapter constant: real pre-consumer workers.
LEGACY_LOOP_DIGEST = "sha256:" + hashlib.sha256(b"swarmdeck-loop-adapter-1").hexdigest()


async def seed(owner_engine, sessionmaker, tmp_path, *, adapter_digest=ADAPTER_DIGEST):
    holder = uuid.uuid4()
    async with owner_engine.begin() as conn:
        tid = await make_task(conn, created_by=OWNER, state="running", run_epoch=1)
        rid = await make_run(
            conn, tid, token_hash=leases._token_digest(TOKEN), holder_id=holder, ttl_seconds=600
        )
        await conn.execute(
            text("UPDATE tasks SET active_run_id=:r WHERE id=:t"), {"r": rid, "t": tid}
        )
        await conn.execute(
            text(
                "UPDATE agent_runs SET adapter=jsonb_build_object('digest', CAST(:d AS text)) WHERE run_id=:r"
            ),
            {"d": adapter_digest, "r": rid},
        )
        await conn.execute(text("UPDATE system_control SET dispatch_ready=true, paused=false"))
        await conn.execute(
            text(
                "INSERT INTO leader_leases(name,holder_id,leader_epoch,expires_at) VALUES ('orchestrator',:h,1,now()+interval '10 minutes')"
            ),
            {"h": holder},
        )
    path = tmp_path / "agent.log"
    path.write_text("unchanged\n")
    async with transaction(sessionmaker) as s:
        entry = await agent_registry.register(
            s,
            name="synthetic-loop",
            role="researcher",
            launch_method="backend",
            task_id=tid,
            log_path=str(path),
            log_roots=(str(tmp_path) + "/",),
        )
        await agent_registry.heartbeat(s, entry["agent_id"], status="running")
    return (
        uuid.UUID(entry["agent_id"]),
        {"task_id": str(tid), "run_id": str(rid), "run_epoch": "1", "text": "Synthetic directive"},
        path,
    )


async def submit(sm, aid, body, cid=None, owner=OWNER):
    async with transaction(sm) as s:
        return await directives.dispatch(
            s, owner_id=owner, agent_id=aid, command_id=cid or uuid.uuid4(), payload=body
        )


async def consume(sm, body, **kwargs):
    async with transaction(sm) as s:
        return await directives.consume(
            s,
            task_id=uuid.UUID(body["task_id"]),
            run_id=uuid.UUID(body["run_id"]),
            run_token=TOKEN,
            **kwargs,
        )


async def view(sm, aid, cid, owner=OWNER):
    async with transaction(sm) as s:
        return await directives.status(s, owner_id=owner, agent_id=aid, command_id=cid)


def client(sm, owner=OWNER):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(sm, FixedOwnerAuthenticator(owner))),
        base_url="http://test",
    )


async def test_http_lost_response_receipt_and_consumed_not_applied(
    owner_engine, sessionmaker, tmp_path
):
    aid, body, path = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    async with client(sessionmaker) as c:
        capability = (await c.get(f"/api/agent-registry/{aid}/directive")).json()
        assert capability["supported"] and capability["target"] == {
            k: body[k] for k in ("task_id", "run_id", "run_epoch")
        }
        envelope = {
            "schema_version": "0.2",
            "command_id": str(cid),
            "expected_revision": None,
            "payload": body,
        }
        sent = await c.post(f"/api/agent-registry/{aid}/directive", json=envelope)
        assert sent.status_code == 200, sent.text
        assert sent.json()["status"] == "completed"
        recovered = await c.get(f"/api/commands/{cid}")
        assert recovered.json() == sent.json()
        replay = await c.post(f"/api/agent-registry/{aid}/directive", json=envelope)
        assert replay.json()["replayed"]
        assert (await c.get(f"/api/agent-registry/{aid}/directive/{cid}")).json()[
            "delivery"
        ] == "queued"
    assert (
        await consume(sessionmaker, body)
        == "[УКАЗАНИЯ ВЛАДЕЛЬЦА ИЗ РЕЕСТРА]\n- Synthetic directive"
    )
    assert await consume(sessionmaker, body) is None
    state = await view(sessionmaker, aid, cid)
    assert state["delivery"] == "consumed" and state["applied"] is None and state["consumed_at"]
    assert path.read_text() == "unchanged\n"
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(TaskOverride)) == 0
    async with client(sessionmaker, OTHER) as c:
        assert (await c.get(f"/api/commands/{cid}")).status_code == 404
        assert (await c.get(f"/api/agent-registry/{aid}/directive/{cid}")).status_code == 404


async def test_duplicate_concurrency_and_hash_conflict(owner_engine, sessionmaker, tmp_path):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    first, second = await asyncio.gather(
        submit(sessionmaker, aid, body, cid), submit(sessionmaker, aid, body, cid)
    )
    assert first.entity_ref == second.entity_ref
    assert first.replayed != second.replayed
    for changed in ({**body, "text": "different"}, {**body, "run_id": str(uuid.uuid4())}):
        with pytest.raises(SwarmError) as exc:
            await submit(sessionmaker, aid, changed, cid)
        assert exc.value.code == ErrorCode.idempotency_conflict
    with pytest.raises(SwarmError):
        await submit(sessionmaker, uuid.uuid4(), body, cid)
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(RegistryDirective)) == 1


async def test_rollback_has_no_external_effect_or_receipt(owner_engine, sessionmaker, tmp_path):
    aid, body, path = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    with pytest.raises(RuntimeError):
        async with transaction(sessionmaker) as s:
            await directives.dispatch(s, owner_id=OWNER, agent_id=aid, command_id=cid, payload=body)
            raise RuntimeError("crash before commit")
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(RegistryDirective)) == 0
        assert await s.scalar(select(func.count()).select_from(CommandReceipt)) == 0
    assert path.read_text() == "unchanged\n"
    assert not (await submit(sessionmaker, aid, body, cid)).replayed


@pytest.mark.parametrize(
    "change",
    [
        "task",
        "run",
        "epoch",
        "terminal_task",
        "terminal_agent",
        "owner",
        "adapter",
        "lease",
        "harness",
    ],
)
async def test_admission_fences(owner_engine, sessionmaker, tmp_path, change):
    aid, body, path = await seed(owner_engine, sessionmaker, tmp_path)
    async with transaction(sessionmaker) as s:
        task = await s.get(Task, uuid.UUID(body["task_id"]))
        run = await s.get(AgentRun, uuid.UUID(body["run_id"]))
        entry = await s.get(AgentRegistryEntry, aid)
        if change == "task":
            body = {**body, "task_id": str(uuid.uuid4())}
        elif change == "run":
            body = {**body, "run_id": str(uuid.uuid4())}
        elif change == "epoch":
            body = {**body, "run_epoch": "2"}
        elif change == "terminal_task":
            task.state = "done"
            task.result_outcome = "completed"
        elif change == "terminal_agent":
            entry.status = "done"
        elif change == "adapter":
            run.adapter = {"digest": "unknown"}
        elif change == "lease":
            run.lease_state = "revoked"
        elif change == "harness":
            task.params = {"harness_v1": {}}
    result = await submit(sessionmaker, aid, body, owner=OTHER if change == "owner" else OWNER)
    assert result.status == CommandStatus.rejected
    assert path.read_text() == "unchanged\n"
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(RegistryDirective)) == 0


async def test_run_change_after_enqueue_retains_stale_and_replay(
    owner_engine, sessionmaker, tmp_path
):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    original = await submit(sessionmaker, aid, body, cid)
    async with owner_engine.begin() as c:
        await c.execute(
            text("UPDATE agent_runs SET lease_state='revoked' WHERE run_id=:r"),
            {"r": uuid.UUID(body["run_id"])},
        )
        newer = await make_run(
            c, uuid.UUID(body["task_id"]), attempt_no=2, token_hash=leases._token_digest("next")
        )
        await c.execute(
            text("UPDATE tasks SET active_run_id=:r,run_epoch=2 WHERE id=:t"),
            {"r": newer, "t": uuid.UUID(body["task_id"])},
        )
    with pytest.raises(SwarmError) as exc:
        await consume(sessionmaker, body)
    assert exc.value.code == ErrorCode.stale_run
    assert (await view(sessionmaker, aid, cid))["delivery"] == "stale_target"
    replay = await submit(sessionmaker, aid, body, cid)
    assert replay.replayed and replay.result == original.result
    async with transaction(sessionmaker) as s:
        row = await s.scalar(select(RegistryDirective))
        assert row.consumed_at is None
        assert await steering.take_pending(s, uuid.UUID(body["task_id"])) is None


async def test_concurrent_consumers_only_one_read(owner_engine, sessionmaker, tmp_path):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    await submit(sessionmaker, aid, body)
    values = await asyncio.gather(consume(sessionmaker, body), consume(sessionmaker, body))
    assert sum(v is not None for v in values) == 1


async def test_changed_agent_binding_and_malformed_receipt_fail_closed(
    owner_engine, sessionmaker, tmp_path
):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    await submit(sessionmaker, aid, body, cid)
    async with transaction(sessionmaker) as s:
        receipt = await s.scalar(select(CommandReceipt).where(CommandReceipt.command_id == cid))
        receipt.response = {"result": {"run_id": "corrupt"}}
    assert await consume(sessionmaker, body) is None
    with pytest.raises(SwarmError) as exc:
        await view(sessionmaker, aid, cid)
    assert exc.value.code == ErrorCode.not_found


async def test_identity_immutable_and_downgrade_refuses_history(
    owner_engine, sessionmaker, tmp_path
):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    await submit(sessionmaker, aid, body)
    for sql in ("UPDATE registry_directives SET text='changed'", "DELETE FROM registry_directives"):
        with pytest.raises(DBAPIError):
            async with owner_engine.begin() as conn:
                await conn.execute(text(sql))
    await consume(sessionmaker, body)
    with pytest.raises(DBAPIError):
        async with owner_engine.begin() as conn:
            await conn.execute(text("UPDATE registry_directives SET consumed_at=NULL"))
    async with owner_engine.begin() as conn:
        import importlib.util
        from pathlib import Path

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        path = Path(__file__).parents[2] / "alembic/versions/0087_registry_directives.py"
        spec = importlib.util.spec_from_file_location("registry_migration", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        def downgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                module.downgrade()

        with pytest.raises(RuntimeError, match="history"):
            await conn.run_sync(downgrade)


async def test_log_only_legacy_is_unsupported_without_append(owner_engine, sessionmaker, tmp_path):
    log = tmp_path / "output.log"
    log.write_text("output only")
    async with transaction(sessionmaker) as s:
        entry = await agent_registry.register(
            s,
            name="bash",
            role="coder",
            launch_method="roy-bash",
            log_path=str(log),
            log_roots=(str(tmp_path) + "/",),
        )
    async with client(sessionmaker) as c:
        response = await c.post(
            f"/api/agent-registry/{entry['agent_id']}/steer", json={"text": "do not append"}
        )
        assert response.json()["error"]["code"] == "unsupported_feature"
        capability = (await c.get(f"/api/agent-registry/{entry['agent_id']}/directive")).json()
        assert (
            capability["reason"] == "runtime_no_directive_channel" and not capability["supported"]
        )
    assert log.read_text() == "output only"


@pytest.mark.parametrize("damage", ["missing_receipt", "changed_agent", "changed_owner", "expired", "wrong_token"])
async def test_consumer_retains_unmatched_directives(owner_engine, sessionmaker, tmp_path, damage):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    await submit(sessionmaker, aid, body, cid)
    async with owner_engine.begin() as conn:
        if damage == "missing_receipt":
            await conn.execute(text("DELETE FROM command_receipts WHERE command_id=:c"), {"c": cid})
        elif damage == "changed_agent":
            await conn.execute(text("UPDATE agent_registry SET task_id=NULL WHERE agent_id=:a"), {"a": aid})
        elif damage == "changed_owner":
            await conn.execute(text("UPDATE tasks SET created_by=:o WHERE id=:t"), {"o": OTHER, "t": uuid.UUID(body["task_id"])})
        elif damage == "expired":
            await conn.execute(text("UPDATE agent_runs SET expires_at=now()-interval '1 second' WHERE run_id=:r"), {"r": uuid.UUID(body["run_id"])})
    if damage in {"expired", "wrong_token"}:
        with pytest.raises(SwarmError):
            async with transaction(sessionmaker) as s:
                await directives.consume(s, task_id=uuid.UUID(body["task_id"]), run_id=uuid.UUID(body["run_id"]),
                                         run_token="wrong" if damage == "wrong_token" else TOKEN)
    else:
        assert await consume(sessionmaker, body) is None
    async with transaction(sessionmaker) as s:
        assert (await s.scalar(select(RegistryDirective))).consumed_at is None


async def test_consume_rollback_preserves_queue_and_legacy_task_steer(owner_engine, sessionmaker, tmp_path):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    await submit(sessionmaker, aid, body)
    with pytest.raises(RuntimeError):
        async with transaction(sessionmaker) as s:
            assert await directives.consume(s, task_id=uuid.UUID(body["task_id"]), run_id=uuid.UUID(body["run_id"]), run_token=TOKEN)
            raise RuntimeError("consumer crashed before commit")
    assert await consume(sessionmaker, body)
    async with transaction(sessionmaker) as s:
        legacy = await steering.add(s, uuid.UUID(body["task_id"]), "steer", "ordinary", override_id=uuid.uuid4())
        assert legacy["pending"]
        assert "ordinary" in await steering.take_pending(s, uuid.UUID(body["task_id"]))


def service_port(sessionmaker, body):
    from swarmdeck.agents.journaling import JournalingPort

    port = object.__new__(ServicePort)
    port._sm, port._task, port._run, port._token = sessionmaker, uuid.UUID(body["task_id"]), uuid.UUID(body["run_id"]), TOKEN
    return JournalingPort(port, sessionmaker, task_id=port._task, run_id=port._run)


async def test_service_port_reads_registry_queue(owner_engine, sessionmaker, tmp_path):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    await submit(sessionmaker, aid, body, cid)
    assert (await view(sessionmaker, aid, cid))["delivery"] == "queued"
    port = service_port(sessionmaker, body)
    assert "Synthetic directive" in await port.steer_note()
    assert await port.steer_note() is None
    state = await view(sessionmaker, aid, cid)
    assert state["delivery"] == "consumed" and state["consumed_at"] and state["applied"] is None


async def test_legacy_adapter_active_lease_rejects_http_directive_without_queue(
    owner_engine, sessionmaker, tmp_path
):
    aid, body, path = await seed(owner_engine, sessionmaker, tmp_path, adapter_digest=LEGACY_LOOP_DIGEST)
    async with transaction(sessionmaker) as s:
        auth = await leases.authenticate_run(s, run_id=uuid.UUID(body["run_id"]), run_token=TOKEN)
        assert auth.run_epoch == body["run_epoch"]
    cid = uuid.uuid4()
    async with client(sessionmaker) as c:
        capability = await c.get(f"/api/agent-registry/{aid}/directive")
        assert capability.status_code == 200
        assert capability.json()["supported"] is False
        assert capability.json()["reason"] == "runtime_no_directive_channel"
        assert capability.json()["target"] is None
        result = await c.post(f"/api/agent-registry/{aid}/directive", json={
            "schema_version": "0.2", "command_id": str(cid), "expected_revision": None, "payload": body,
        })
        assert result.status_code == 422
        assert result.json()["error"]["code"] == "unsupported_feature"
        receipt = await c.get(f"/api/commands/{cid}")
        assert receipt.status_code == 200 and receipt.json()["status"] == "rejected"
    state = await view(sessionmaker, aid, cid)
    assert state["command_status"] == "rejected" and state["applied"] is None
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(RegistryDirective)) == 0
        assert await s.scalar(select(func.count()).select_from(TaskOverride)) == 0
        assert (await s.get(AgentRun, uuid.UUID(body["run_id"]))).adapter["digest"] == LEGACY_LOOP_DIGEST
    assert path.read_text() == "unchanged\n"


@pytest.mark.parametrize("historical_queue", [False, True])
async def test_legacy_adapter_retains_old_queue_and_task_steering(
    owner_engine, sessionmaker, tmp_path, monkeypatch, historical_queue
):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path, adapter_digest=LEGACY_LOOP_DIGEST)
    cid = uuid.uuid4()
    if historical_queue:
        # Simulate an intent accepted by the pre-fix API, without rewriting any run.
        with monkeypatch.context() as old_api:
            old_api.setattr(directives, "LOOP_DIGEST", LEGACY_LOOP_DIGEST)
            result = await submit(sessionmaker, aid, body, cid)
            assert result.status == CommandStatus.completed
        state = await view(sessionmaker, aid, cid)
        assert state["delivery"] == "stale_target" and state["applied"] is None
        assert state["consumed_at"] is None
    async with transaction(sessionmaker) as s:
        await agent_registry.steer(s, aid, "ordinary legacy task steer")
    port = service_port(sessionmaker, body)
    note = await port.steer_note()
    assert "ordinary legacy task steer" in note and "Synthetic directive" not in note
    assert await port.steer_note() is None
    async with transaction(sessionmaker) as s:
        assert (await s.get(AgentRun, uuid.UUID(body["run_id"]))).adapter["digest"] == LEGACY_LOOP_DIGEST
        if historical_queue:
            assert (await s.scalar(select(RegistryDirective))).consumed_at is None
    if historical_queue:
        state = await view(sessionmaker, aid, cid)
        assert state["delivery"] == "stale_target" and state["applied"] is None
        assert state["consumed_at"] is None


@pytest.mark.parametrize("adapter_digest", [ADAPTER_DIGEST, LEGACY_LOOP_DIGEST], ids=["current", "legacy"])
async def test_runtime_wrapped_loop_delivers_ordered_notes_once_without_journaling_text(
    owner_engine, sessionmaker, tmp_path, adapter_digest
):
    from types import SimpleNamespace

    from swarmdeck.agents.journaling import JournalingPort
    from swarmdeck.agents.loop import RunStopped, run_agent
    from swarmdeck.config import load_settings
    from swarmdeck.core.models.journal import JournalEntry
    from swarmdeck.serve import Runtime
    from tests.unit.test_agent_loop import bootstrap
    from tests.unit.test_harness_runtime_wiring import worker_env

    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path, adapter_digest=adapter_digest)
    tids = uuid.UUID(body["task_id"])
    rids = uuid.UUID(body["run_id"])
    registry_ids = []
    texts = ["private synthetic legacy first", "private synthetic legacy second"]
    for note in texts:
        async with transaction(sessionmaker) as s:
            await agent_registry.steer(s, aid, note)
    if adapter_digest == ADAPTER_DIGEST:
        for note in ("private synthetic registry first", "private synthetic registry second"):
            texts.append(note)
            cid = uuid.uuid4()
            await submit(sessionmaker, aid, {**body, "text": note}, cid)
            registry_ids.append(cid)
            assert (await view(sessionmaker, aid, cid))["delivery"] == "queued"

    runtime = Runtime(load_settings(worker_env(tmp_path)))
    try:
        # Use the actual composition root factory, not a manually unwrapped port.
        runtime.sessionmaker = sessionmaker
        async with transaction(sessionmaker) as s:
            task = await s.get(Task, tids)
        boot = bootstrap(task_id=str(tids), run_id=str(rids), capabilities=["task.control", "llm.free"])
        started = SimpleNamespace(run_id=str(rids), run_epoch="1", run_token=TOKEN)
        wrapped = runtime.worker._actuator._port_factory(started, task, boot)
        assert isinstance(wrapped, JournalingPort) and isinstance(wrapped._inner, ServicePort)
        snapshots = []

        async def synthetic_chat(messages):
            snapshots.append([dict(message) for message in messages])
            if len(snapshots) == 2:
                raise RunStopped()
            return "{}"  # local protocol-error turn: exercise another poll, no tool/model call

        wrapped._inner._chat = synthetic_chat
        result = await run_agent(boot, "synthetic system", wrapped)
        assert result.status == "stopped" and len(snapshots) == 2
        expected = "[УКАЗАНИЯ ВЛАДЕЛЬЦА]\n- " + "\n- ".join(texts[:2])
        if registry_ids:
            expected += "\n\n[УКАЗАНИЯ ВЛАДЕЛЬЦА ИЗ РЕЕСТРА]\n- " + "\n- ".join(texts[2:])
        for snapshot in snapshots:
            assert sum(message["content"] == expected for message in snapshot) == 1
        assert await wrapped.steer_note() is None
        for cid in registry_ids:
            state = await view(sessionmaker, aid, cid)
            assert state["delivery"] == "consumed" and state["consumed_at"] and state["applied"] is None
        async with transaction(sessionmaker) as s:
            overrides = list((await s.scalars(select(TaskOverride))).all())
            assert len(overrides) == 2 and all(row.consumed_at for row in overrides)
            entries = list((await s.scalars(select(JournalEntry))).all())
            assert any(entry.kind == "llm_request" for entry in entries)
            assert all(note not in entry.summary for note in texts for entry in entries)
            assert all(entry.payload_artifact_id is None for entry in entries)
            assert (await s.get(AgentRun, rids)).adapter["digest"] == adapter_digest
    finally:
        await runtime.engine.dispose()


async def test_run_change_commits_while_old_consumer_waits(owner_engine, sessionmaker, tmp_path):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    await submit(sessionmaker, aid, body, cid)
    async with transaction(sessionmaker) as s:
        task = await s.get(Task, uuid.UUID(body["task_id"]), with_for_update=True)
        pending = asyncio.create_task(consume(sessionmaker, body))
        done, _ = await asyncio.wait({pending}, timeout=0.1)
        assert not done
        task.run_epoch += 1
    with pytest.raises(SwarmError) as exc:
        await asyncio.wait_for(pending, timeout=5)
    assert exc.value.code == ErrorCode.stale_run
    assert (await view(sessionmaker, aid, cid))["delivery"] == "stale_target"


async def test_empty_downgrade_and_upgrade(owner_engine):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path = Path(__file__).parents[2] / "alembic/versions/0087_registry_directives.py"
    spec = importlib.util.spec_from_file_location("registry_empty_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    async with owner_engine.begin() as conn:
        def cycle(sync):
            with Operations.context(MigrationContext.configure(sync)):
                module.downgrade()
                assert sync.exec_driver_sql("SELECT to_regclass('registry_directives')").scalar() is None
        await conn.run_sync(cycle)
        # asyncpg cannot prepare multi-statement migration SQL; normal alembic
        # upgrade uses psycopg. Execute the same DDL using its simple protocol.
        raw = await conn.get_raw_connection()
        await raw.driver_connection.execute(module.UPGRADE_SQL)
        assert await conn.scalar(text("SELECT count(*) FROM registry_directives")) == 0


async def wait_blocked(observer, blocked_pid, blocker_pid):
    for _ in range(200):
        blockers = await observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": blocked_pid})
        if blocker_pid in blockers:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("expected PostgreSQL lock wait was not observed")


@pytest.mark.parametrize("first_action", ["submit", "consume"])
@pytest.mark.parametrize("control_action", ["stop", "steer"])
async def test_registry_crosspath_lock_hierarchy(owner_engine, sessionmaker, tmp_path, first_action, control_action):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    if first_action == "consume":
        await submit(sessionmaker, aid, body)
    ready = asyncio.Event()
    second_pid = []

    async def control():
        async with transaction(sessionmaker) as s:
            second_pid.append(await s.scalar(text("SELECT pg_backend_pid()")))
            ready.set()
            if control_action == "stop":
                return await agent_registry.stop(s, aid)
            return await agent_registry.steer(s, aid, "legacy concurrent")

    second = None
    try:
        async with transaction(sessionmaker) as first:
            # Freeze the exact task boundary, then let the other path reach its
            # first conflicting lock. Under the old registry->task order it
            # held registry here and deadlocked the submit/consume below.
            await agent_registry._lock_task_target(first, uuid.UUID(body["task_id"]))
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            second = asyncio.create_task(control())
            await ready.wait()
            async with owner_engine.connect() as observer:
                await wait_blocked(observer, second_pid[0], first_pid)
            await first.execute(text("SET LOCAL lock_timeout='1500ms'"))
            if first_action == "submit":
                result = await directives.dispatch(first, owner_id=OWNER, agent_id=aid,
                    command_id=uuid.uuid4(), payload=body)
                assert result.status == CommandStatus.completed
            else:
                assert await directives.consume(first, task_id=uuid.UUID(body["task_id"]),
                    run_id=uuid.UUID(body["run_id"]), run_token=TOKEN)
        await asyncio.wait_for(second, timeout=5)
    finally:
        if second is not None and not second.done():
            second.cancel()
            await asyncio.gather(second, return_exceptions=True)


async def test_downgrade_waits_for_inflight_enqueue_then_refuses(owner_engine, sessionmaker, tmp_path):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    spec = importlib.util.spec_from_file_location("registry_concurrent_migration",
        Path(__file__).parents[2] / "alembic/versions/0087_registry_directives.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    ready = asyncio.Event()
    downgrade_pid = []

    async def downgrade():
        async with owner_engine.begin() as conn:
            downgrade_pid.append(await conn.scalar(text("SELECT pg_backend_pid()")))
            ready.set()
            def execute(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    module.downgrade()
            await conn.run_sync(execute)

    pending = None
    try:
        async with transaction(sessionmaker) as s:
            await directives.dispatch(s, owner_id=OWNER, agent_id=aid, command_id=cid, payload=body)
            enqueue_pid = await s.scalar(text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(downgrade())
            await ready.wait()
            async with owner_engine.connect() as observer:
                await wait_blocked(observer, downgrade_pid[0], enqueue_pid)
        with pytest.raises(RuntimeError, match="history"):
            await asyncio.wait_for(pending, timeout=5)
        assert (await view(sessionmaker, aid, cid))["delivery"] == "queued"
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def rejected(sm, aid):
    cid = uuid.uuid4()
    result = await submit(sm, aid, {}, cid)
    assert result.status == CommandStatus.rejected
    return cid


async def test_rejected_projection_survives_deleted_agent_and_expired_pinned_receipt(owner_engine, sessionmaker, tmp_path):
    aid, _, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = await rejected(sessionmaker, aid)
    async with owner_engine.begin() as conn:
        await conn.execute(text("DELETE FROM agent_registry WHERE agent_id=:a"), {"a": aid})
        await conn.execute(text("UPDATE command_receipts SET expires_at=now()-interval '60 days' WHERE command_id=:c"), {"c": cid})
    async with client(sessionmaker) as c:
        response = await c.get(f"/api/agent-registry/{aid}/directive/{cid}")
    assert response.status_code == 200
    assert response.json() == {"schema_version": "0.2", "command_id": str(cid), "agent_id": str(aid),
        "command_status": "rejected", "delivery": None, "task_id": None, "run_id": None,
        "run_epoch": None, "directive_id": None, "applied": None, "error_code": "validation_error"}


@pytest.mark.parametrize("damage", ["owner", "scope", "kind", "missing", "malformed", "command", "state", "expired_unpinned", "unexpected_result"])
async def test_rejected_projection_negative_binding(owner_engine, sessionmaker, tmp_path, damage):
    aid, _, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = await rejected(sessionmaker, aid)
    async with transaction(sessionmaker) as s:
        receipt = await s.scalar(select(CommandReceipt).where(CommandReceipt.command_id == cid))
        if damage == "scope":
            receipt.target_scope = f"registry:{uuid.uuid4()}"
        elif damage == "kind":
            receipt.command_kind = "other.command"
        elif damage == "missing":
            receipt.response = None
        elif damage == "malformed":
            receipt.response = {"status": "rejected"}
        elif damage == "command":
            receipt.response = {**receipt.response, "command_id": str(uuid.uuid4())}
        elif damage == "state":
            receipt.state = "completed"
        elif damage == "unexpected_result":
            receipt.response = {**receipt.response, "result": {"text": "never expose"}}
        elif damage == "expired_unpinned":
            receipt.pinned = False
            await s.execute(text("UPDATE command_receipts SET expires_at=now()-interval '60 days' WHERE command_id=:c"), {"c": cid})
    async with client(sessionmaker, OTHER if damage == "owner" else OWNER) as c:
        response = await c.get(f"/api/agent-registry/{aid}/directive/{cid}")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert "never expose" not in response.text


async def test_completed_projection_discriminator_and_pinned_retention(owner_engine, sessionmaker, tmp_path):
    aid, body, _ = await seed(owner_engine, sessionmaker, tmp_path)
    cid = uuid.uuid4()
    await submit(sessionmaker, aid, body, cid)
    async with owner_engine.begin() as conn:
        await conn.execute(text("UPDATE command_receipts SET expires_at=now()-interval '60 days' WHERE command_id=:c"), {"c": cid})
    state = await view(sessionmaker, aid, cid)
    assert state["command_status"] == "completed" and state["error_code"] is None
    assert state["delivery"] == "queued" and state["consumed_at"] is None and state["applied"] is None
