"""Isolated disk SQLite projection of REAL backend ORM, NOT a second backend.

No PostgreSQL connection; this verifies commits/reopen and repository semantics,
not PG JSONB, constraints or concurrency/row locks. C01 authorization is real;
only DB clock retrieval is replaced because SQLite lacks clock_timestamp().
"""
import asyncio
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from harness.profile import ServerProfile

pytestmark = pytest.mark.server_deps


def uid(n):
    return str(UUID(int=n))


def fixture_value(column, now):
    """Synthetic values by SQL type, with explicit JSON container semantics."""
    from sqlalchemy import ARRAY, JSON, Boolean, DateTime, Integer, String, Uuid

    typ = column.type
    if isinstance(typ, (ARRAY, JSON)):
        # Includes ARRAY columns projected to JSON by the SQLite-only fixture.
        containers = {
            ("tasks", "params"): dict,
            ("tasks", "input_artifact_ids"): list,
            ("tasks", "artifact_ids"): list,
            ("agent_runs", "capabilities"): list,
        }
        factory = containers.get((column.table.name, column.name))
        if factory is not None:
            return factory()
    elif isinstance(typ, Uuid):
        return UUID(int=90)
    elif isinstance(typ, Boolean):
        return False
    elif isinstance(typ, Integer):
        return 1
    elif isinstance(typ, String):
        return "fixture"
    elif isinstance(typ, DateTime):
        return now
    raise TypeError(f"No synthetic fixture value for {column.table.name}.{column.name}: {typ!r}")


def fixture_row(model, now, **fields):
    data = {c.name: fixture_value(c, now) for c in model.__table__.columns
            if not c.nullable and c.name not in fields}
    return model(**{**data, **fields})


class Fixture:
    def __init__(self, path, monkeypatch):
        from sqlalchemy import ARRAY, JSON
        from swarmdeck.core.models.core import AgentRun, Task
        from swarmdeck.services import harness_bindings as hb, leases

        self.path = path
        self.now = datetime(2026, 1, 1)
        self.b = hb.Binding(owner_id=uid(1), server_id=uid(2), task_id=uid(3), run_id=uid(4),
                            chat_session_id=uid(5), runtime_session_id=uid(6), workspace_ref=uid(3),
                            workspace_revision="fixture-1", attempt_no=1, run_epoch=1, lease_id=uid(7),
                            stop_epoch=0, restore_epoch=0)
        self.auth = dict(owner_id=uid(1), server_id=uid(2))
        async def now(session):
            return self.now
        monkeypatch.setattr(leases, "_db_now", now)
        # Fixture-scoped dialect projection, restored by monkeypatch after each test.
        for model in (Task, AgentRun):
            for column in model.__table__.columns:
                if isinstance(column.type, ARRAY):
                    monkeypatch.setattr(column, "type", JSON())
        self.open()

    def open(self):
        from sqlalchemy import event
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.path}")
        @event.listens_for(self.engine.sync_engine, "connect")
        def clock(conn, _):
            conn.create_function("clock_timestamp", 0, lambda: self.now.isoformat(" "))
            conn.execute("PRAGMA foreign_keys=ON")
        self.sm = async_sessionmaker(self.engine, expire_on_commit=False)

    async def seed(self):
        from sqlalchemy import ARRAY, JSON, MetaData
        from sqlalchemy.dialects.postgresql import JSONB
        from swarmdeck.core.models.core import AgentRun, LeaderLease, SystemControl, Task, TaskHold
        from swarmdeck.core.models.royal import ChatSession, Project
        from swarmdeck.services import leases

        metadata = MetaData()
        for model in (SystemControl, LeaderLease, Task, TaskHold, AgentRun, ChatSession, Project):  # Project: chat_sessions.project_id → projects.id (0090)
            table = model.__table__.to_metadata(metadata)
            for c in table.columns:
                if isinstance(c.type, (ARRAY, JSONB)):
                    c.type = JSON()
                c.server_default = None
        async with self.engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        def row(model, **fields):
            return fixture_row(model, self.now, **fields)
        async with self.sm.begin() as s:
            s.add(row(SystemControl, id=1, dispatch_ready=True, paused=False, stop_epoch=0, restore_epoch=0))
            s.add(row(LeaderLease, name="orchestrator", holder_id=UUID(int=8), leader_epoch=1,
                      expires_at=self.now + timedelta(hours=1)))
            s.add(row(Task, id=UUID(int=9), root_id=UUID(int=9), created_by=UUID(int=1), state="running"))
            await s.flush()
            s.add(row(Task, id=UUID(int=3), root_id=UUID(int=9), parent_id=UUID(int=9),
                      created_by=UUID(int=88), active_run_id=UUID(int=4), run_epoch=1, state="running"))
            s.add(row(ChatSession, id=UUID(int=5), created_by=UUID(int=1)))
            await s.flush()
            s.add(row(AgentRun, run_id=UUID(int=4), task_id=UUID(int=3), lease_id=UUID(int=7),
                      holder_id=UUID(int=8), attempt_no=1, run_epoch=1, stop_epoch=0, restore_epoch=0,
                      leader_epoch=1, lease_state="active", status="running",
                      token_hash=leases._token_digest("synthetic-token"),
                      expires_at=self.now + timedelta(minutes=1), adapter={"digest": "keep", "foreign": {"x": 1}}))

    async def call(self, method, b=None, **kw):
        async with self.sm.begin() as s:
            return await method(s, b or self.b, **self.auth, **kw)

    async def begin(self):
        from swarmdeck.services import harness_bindings as hb

        await self.call(hb.bind, run_token="synthetic-token")
        return await self.call(hb.begin_execution, run_token="synthetic-token")

    async def mutate(self, model, key, **fields):
        async with self.sm.begin() as s:
            r = await s.get(model, key)
            for k, v in fields.items():
                setattr(r, k, v)

    async def ack(self, receipt, **kw):
        from swarmdeck.services import harness_bindings as hb

        return await self.call(hb.acknowledge_quiescence, receipt_id=receipt.receipt_id,
                               observation_id=uid(20), **kw)


@pytest.fixture
def run(tmp_path, monkeypatch):
    def run(coro):
        async def scenario():
            f = Fixture(tmp_path / "isolated.db", monkeypatch)
            try:
                await f.seed()
                await coro(f)
            finally:
                await f.engine.dispose()
        asyncio.run(scenario())
    return run


def test_fixture_values_for_real_mappings():
    from swarmdeck.core.models.core import AgentRun, LeaderLease, SystemControl, Task, TaskHold
    from swarmdeck.core.models.royal import ChatSession, Project

    now = datetime(2026, 1, 1)
    for model in (SystemControl, LeaderLease, Task, TaskHold, AgentRun, ChatSession, Project):  # Project: chat_sessions.project_id → projects.id (0090)
        row = fixture_row(model, now)
        assert type(row) is model
        for column in model.__table__.columns:
            if not column.nullable:
                assert getattr(row, column.name) is not None, str(column)
    task = fixture_row(Task, now)
    assert task.params == {} and type(task.params) is dict
    assert task.input_artifact_ids == [] and type(task.input_artifact_ids) is list
    assert task.artifact_ids == [] and type(task.artifact_ids) is list
    assert fixture_row(AgentRun, now).capabilities == []
    assert task.id == UUID(int=90) and task.created_at == now
    assert task.important is False and type(task.depth) is int
    task.params["isolated"] = True
    task.input_artifact_ids.append(UUID(int=91))
    fresh = fixture_row(Task, now, goal="explicit goal")
    assert fresh.params == {} and fresh.input_artifact_ids == []
    assert fresh.goal == "explicit goal"


@pytest.mark.parametrize("type_name", ["NullType", "TypeEngine", "JSON"],
                         ids=["null-type", "object-python-type", "unknown-json-semantics"])
def test_fixture_unknown_type_is_diagnostic(type_name):
    from sqlalchemy import Column, MetaData, Table, types

    typ = getattr(types, type_name)()
    table = Table("unexpected", MetaData(), Column("payload", typ, nullable=False))
    with pytest.raises(TypeError, match=r"No synthetic fixture value for unexpected\.payload:") as exc:
        fixture_value(table.c.payload, datetime(2026, 1, 1))
    assert repr(typ) in str(exc.value)


def test_fixture_roundtrip_and_projection_isolation(tmp_path):
    from sqlalchemy import ARRAY, JSON
    from swarmdeck.core.models.core import AgentRun, LeaderLease, SystemControl, Task, TaskHold
    from swarmdeck.core.models.royal import ChatSession
    from swarmdeck.services import leases

    models = (SystemControl, LeaderLease, Task, TaskHold, AgentRun, ChatSession)
    original = [(c, c.type) for model in models for c in model.__table__.columns]
    original_clock = leases._db_now

    async def scenario():
        with pytest.MonkeyPatch.context() as patch:
            f = Fixture(tmp_path / "fixture-regression.db", patch)
            try:
                await f.seed()
                await f.engine.dispose()
                f.open()
                async with f.sm() as s:
                    task = await s.get(Task, UUID(int=3))
                    run = await s.get(AgentRun, UUID(int=4))
                    assert task.params == {} and type(task.params) is dict
                    assert task.input_artifact_ids == [] and type(task.input_artifact_ids) is list
                    assert task.artifact_ids == [] and type(task.artifact_ids) is list
                    assert run.capabilities == [] and type(run.capabilities) is list
                    assert run.adapter == {"digest": "keep", "foreign": {"x": 1}}
                    assert task.created_by == UUID(int=88) and task.important is False
                    assert task.created_at == f.now
                # Only ARRAY bindings are projected; JSONB/mappings remain real.
                for column, typ in original:
                    if isinstance(typ, ARRAY) and column.table.name in ("tasks", "agent_runs"):
                        assert type(column.type) is JSON
                    else:
                        assert column.type is typ
            finally:
                await f.engine.dispose()
        assert leases._db_now is original_clock
        assert all(column.type is typ for column, typ in original)

    asyncio.run(scenario())


def test_commit_reopen_duplicate_unknown_and_namespace(run):
    from swarmdeck.core.models.core import AgentRun
    from swarmdeck.services import harness_bindings as hb

    async def scenario(f):
        r, first = await f.begin()
        assert first and r.state == "execution_unknown"
        await f.engine.dispose()
        f.open()
        assert await f.call(hb.recover) == r
        replay, first = await f.call(hb.begin_execution, run_token="wrong-token")
        assert not first and replay == r  # replay is evidence, not authority
        async with f.sm() as s:
            row = await s.get(AgentRun, UUID(int=4))
            assert row.adapter["foreign"] == {"x": 1} and row.adapter["digest"] == "keep"
            assert "synthetic-token" not in str(row.adapter)
    run(scenario)


@pytest.mark.parametrize("field,value", [("owner_id", uid(22)), ("server_id", uid(22)),
                                        ("chat_session_id", uid(22)), ("attempt_no", 2),
                                        ("run_epoch", 2), ("lease_id", uid(22)),
                                        ("stop_epoch", 1), ("restore_epoch", 1),
                                        ("workspace_ref", uid(22)), ("workspace_revision", "other")])
def test_owner_conflict_and_stale_fencing(run, field, value):
    from swarmdeck.services import harness_bindings as hb

    async def scenario(f):
        await f.begin()
        b = hb.Binding.model_validate({**f.b.model_dump(), field: value})
        with pytest.raises(hb.BindingError):
            await f.call(hb.recover, b)
    run(scenario)


def test_root_and_chat_owner_isolation(run):
    from swarmdeck.core.models.core import Task
    from swarmdeck.core.models.royal import ChatSession
    from swarmdeck.services import harness_bindings as hb

    async def scenario(f):
        # Child.created_by is deliberately not the owner; correct root ownership works.
        await f.begin()
        await f.mutate(ChatSession, UUID(int=5), created_by=UUID(int=22))
        with pytest.raises(hb.BindingError):
            await f.call(hb.recover)
        await f.mutate(ChatSession, UUID(int=5), created_by=UUID(int=1))
        await f.mutate(Task, UUID(int=9), created_by=UUID(int=22))
        with pytest.raises(hb.BindingError):
            await f.call(hb.recover)
    run(scenario)


@pytest.mark.parametrize("exited,inventory", [(False, set()), (True, None), (True, {"orphan"})])
def test_ack_requires_physical_exit_and_known_empty_inventory(run, exited, inventory):
    from swarmdeck.services import harness_bindings as hb

    async def scenario(f):
        r, _ = await f.begin()
        with pytest.raises(hb.BindingError):
            await f.ack(r, exited=exited, inventory=inventory)
        assert (await f.call(hb.recover)).state == "execution_unknown"
    run(scenario)


def test_ack_after_logical_cancel_no_false_status_and_duplicate(run):
    from swarmdeck.core.models.core import AgentRun, Task
    from swarmdeck.services import harness_bindings as hb

    async def scenario(f):
        r, _ = await f.begin()
        await f.mutate(Task, UUID(int=3), state="cancelled", active_run_id=None)
        await f.mutate(AgentRun, UUID(int=4), lease_state="revoked", status="stopping")
        f.now += timedelta(hours=2)
        ack = await f.ack(r, exited=True, inventory=set())
        assert ack.state == "quiescent"
        assert await f.ack(r, exited=True, inventory=set()) == ack
        async with f.sm() as s:
            assert (await s.get(Task, UUID(int=3))).state == "cancelled"
            assert (await s.get(AgentRun, UUID(int=4))).status == "stopping"
        with pytest.raises(hb.BindingError):
            await f.call(hb.acknowledge_quiescence, receipt_id=uid(99), observation_id=uid(20),
                         exited=True, inventory=set())
    run(scenario)


def test_missing_receipt_or_expired_binding_never_claims(run):
    from swarmdeck.services import harness_bindings as hb

    async def scenario(f):
        with pytest.raises(hb.BindingError):
            await f.call(hb.recover)
        f.now += timedelta(hours=2)
        with pytest.raises(Exception) as e:
            await f.call(hb.bind, run_token="synthetic-token")
        assert e.value.__class__.__name__ == "SwarmError"
    run(scenario)


@pytest.mark.parametrize("orphan", [False, True])
def test_old_unknown_blocks_new_attempt(run, orphan):
    from swarmdeck.core.models.core import AgentRun, Task
    from swarmdeck.services import harness_bindings as hb

    async def scenario(f):
        await f.begin()
        if orphan:
            await f.mutate(AgentRun, UUID(int=4), adapter={}, status="cancelled", lease_state="revoked")
        async with f.sm.begin() as s:
            old = await s.get(AgentRun, UUID(int=4))
            fields = {c.name: getattr(old, c.name) for c in AgentRun.__table__.columns}
            fields.update(run_id=UUID(int=30), attempt_no=2, run_epoch=2, lease_id=UUID(int=31),
                          adapter={}, status="running", lease_state="active")
            s.add(AgentRun(**fields))
            task = await s.get(Task, UUID(int=3))
            task.active_run_id, task.run_epoch = UUID(int=30), 2
        b = hb.Binding.model_validate({**f.b.model_dump(), "run_id": uid(30), "attempt_no": 2,
                                      "run_epoch": 2, "lease_id": uid(31)})
        with pytest.raises(hb.BindingError, match="prior execution"):
            await f.call(hb.bind, b, run_token="synthetic-token")
    run(scenario)


def test_driver_runtime_session_and_restart_no_reexecution(run, tmp_path):
    from swarmdeck.wire.c02_commands import CreateTaskPayload

    from harness.offline_worker import Assignment, FakeRuntime, FakeTransport, OfflineWorker
    from harness.persistent_worker import PersistentOfflineWorker

    async def scenario(f):
        profile = ServerProfile(uid(1), uid(2), "example.invalid", "worker", str(tmp_path / "server"),
                                "SHA256:" + "A" * 43, "unresolved-test-key")
        a = Assignment(uid(1), uid(2), uid(3), uid(4), uid(5), uid(7), 1, 1, 100,
                       CreateTaskPayload(goal="synthetic", role="coder", important=False,
                                         input_artifact_ids=[], template_id=None, template_revision=None))
        runtime = FakeRuntime()
        driver = PersistentOfflineWorker(f.sm, OfflineWorker(FakeTransport(clock=lambda: 0), profile, runtime))
        receipt = await driver.execute(a, f.b, run_token="synthetic-token")
        assert receipt.state == "quiescent" and runtime.calls == 1
        assert list((tmp_path / "server" / "sessions").rglob(f"{uid(6)}/session.jsonl"))
        await f.engine.dispose()
        f.open()
        fresh = FakeRuntime()
        driver = PersistentOfflineWorker(f.sm, OfflineWorker(FakeTransport(clock=lambda: 0), profile, fresh))
        assert await driver.execute(a, f.b, run_token="synthetic-token") == receipt
        assert fresh.calls == 0
    run(scenario)


def test_driver_unknown_after_crash_does_not_repeat(run, tmp_path):
    from swarmdeck.wire.c02_commands import CreateTaskPayload

    from harness.offline_worker import Assignment, FakeRuntime, FakeTransport, OfflineWorker
    from harness.persistent_worker import PersistentOfflineWorker

    async def scenario(f):
        r, _ = await f.begin()  # crash after commit, before/during unknown runtime effects
        profile = ServerProfile(uid(1), uid(2), "example.invalid", "worker", str(tmp_path / "server"),
                                "SHA256:" + "A" * 43, "unresolved-test-key")
        runtime = FakeRuntime()
        driver = PersistentOfflineWorker(f.sm, OfflineWorker(FakeTransport(clock=lambda: 0), profile, runtime))
        a = Assignment(uid(1), uid(2), uid(3), uid(4), uid(5), uid(7), 1, 1, 100,
                       CreateTaskPayload(goal="synthetic", role="coder", important=False,
                                         input_artifact_ids=[], template_id=None, template_revision=None))
        assert await driver.execute(a, f.b, run_token="synthetic-token") == r
        assert runtime.calls == 0 and not (tmp_path / "server").exists()
    run(scenario)


def test_claim_transaction_rollback_leaves_no_execution_receipt(run):
    from swarmdeck.services import harness_bindings as hb

    async def scenario(f):
        await f.call(hb.bind, run_token="synthetic-token")
        with pytest.raises(RuntimeError):
            async with f.sm.begin() as s:
                await hb.begin_execution(s, f.b, **f.auth, run_token="synthetic-token")
                raise RuntimeError("synthetic interrupted transaction")
        assert (await f.call(hb.recover)).state == "bound"
        _, first = await f.call(hb.begin_execution, run_token="synthetic-token")
        assert first
    run(scenario)
