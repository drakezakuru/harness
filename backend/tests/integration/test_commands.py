"""C03: идемпотентность и квитанции команд на настоящем PostgreSQL (под ролью runtime)."""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select, text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import CommandReceipt, Task
from swarmdeck.services.commands import (
    STORED_REJECTIONS,
    CommandSpec,
    Outcome,
    PrincipalKind,
    lookup_command,
    lookup_owner_command,
    run_command,
)
from swarmdeck.testing.factories import make_task
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=1)
OTHER_OWNER = uuid.UUID(int=2)


def make_spec(**kw) -> CommandSpec:
    base = {
        "principal_id": OWNER,
        "principal_kind": PrincipalKind.owner,
        "command_kind": "task.create",
        "target_scope": "owner",
        "command_id": uuid.uuid4(),
        "expected_revision": None,
        "target_id": None,
        "payload": {"goal": "собрать данные"},
    }
    return CommandSpec(**{**base, **kw})


class Counter:
    """Обработчик-создатель задачи: считает вызовы, чтобы доказать «эффект ровно один раз»."""

    def __init__(self) -> None:
        self.calls = 0

    async def create_task(self, session) -> Outcome:
        self.calls += 1
        task_id = await make_task(await session.connection())
        return Outcome(entity_type="task", entity_id=task_id, revision=1, result={"task_id": str(task_id)})


async def count(sessionmaker, model) -> int:
    async with transaction(sessionmaker) as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def receipt_of(sessionmaker, spec: CommandSpec) -> CommandReceipt | None:
    async with transaction(sessionmaker) as session:
        return (
            await session.execute(select(CommandReceipt).where(CommandReceipt.command_id == spec.command_id))
        ).scalar_one_or_none()


async def test_first_call_executes_and_repeat_returns_stored_receipt(sessionmaker):
    spec, h = make_spec(), Counter()
    first = await run_command(sessionmaker, spec, h.create_task)
    again = await run_command(sessionmaker, spec, h.create_task)

    assert h.calls == 1
    assert (first.replayed, again.replayed) == (False, True)
    assert first.model_dump(exclude={"replayed"}) == again.model_dump(exclude={"replayed"})
    assert first.status is CommandStatus.completed and first.revision == "1"
    assert first.entity_ref.type == "task"
    assert await count(sessionmaker, Task) == 1

    row = await receipt_of(sessionmaker, spec)
    assert row.state == "completed" and row.request_hash == spec.request_hash()
    assert row.hash_version == "cmdhash-1" and row.pinned is False and row.expires_at is not None
    assert row.entity_id == uuid.UUID(first.entity_ref.id)


async def test_same_id_with_different_content_conflicts_and_changes_nothing(sessionmaker):
    spec, h = make_spec(), Counter()
    await run_command(sessionmaker, spec, h.create_task)
    changed = make_spec(command_id=spec.command_id, payload={"goal": "другое"})
    with pytest.raises(SwarmError) as caught:
        await run_command(sessionmaker, changed, h.create_task)
    assert caught.value.code is ErrorCode.idempotency_conflict
    assert h.calls == 1 and await count(sessionmaker, Task) == 1
    assert (await receipt_of(sessionmaker, spec)).request_hash == spec.request_hash()


async def test_concurrent_duplicate_waits_for_first_and_replays_without_second_effect(sessionmaker):
    spec, h = make_spec(), Counter()
    started, gate = asyncio.Event(), asyncio.Event()

    async def slow(session):
        started.set()
        await gate.wait()
        return await h.create_task(session)

    first = asyncio.create_task(run_command(sessionmaker, spec, slow))
    await started.wait()
    second = asyncio.create_task(run_command(sessionmaker, spec, h.create_task))
    done, _ = await asyncio.wait({second}, timeout=0.5)
    assert not done  # второй ждёт уникальный индекс квитанции, а не исполняется параллельно

    gate.set()
    r1, r2 = await asyncio.gather(first, second)
    assert h.calls == 1 and await count(sessionmaker, Task) == 1
    assert (r1.replayed, r2.replayed) == (False, True)
    assert r1.entity_ref == r2.entity_ref


async def test_stale_revision_is_stored_as_rejected_and_effects_are_rolled_back(sessionmaker):
    spec, h = make_spec(command_kind="task.pause", target_scope="task:x", expected_revision="3"), Counter()

    async def reject(session):
        await make_task(await session.connection())  # побочный эффект до отказа
        raise SwarmError(ErrorCode.stale_revision, current_revision="9")

    first = await run_command(sessionmaker, spec, reject)
    assert first.status is CommandStatus.rejected and first.replayed is False
    assert first.error.code is ErrorCode.stale_revision and first.error.current_revision == "9"
    uuid.UUID(first.error.correlation_id)
    assert await count(sessionmaker, Task) == 0
    assert (await receipt_of(sessionmaker, spec)).state == "rejected"

    again = await run_command(sessionmaker, spec, h.create_task)
    assert again.replayed is True and again.status is CommandStatus.rejected
    assert again.error == first.error and h.calls == 0 and await count(sessionmaker, Task) == 0


@pytest.mark.parametrize(
    "code",
    [ErrorCode.system_paused, ErrorCode.budget_unknown, ErrorCode.forbidden, ErrorCode.rate_limited,
     ErrorCode.authority_unavailable, ErrorCode.operation_unknown],
)
async def test_environment_dependent_errors_are_not_stored(sessionmaker, code):
    assert code not in STORED_REJECTIONS
    spec, h = make_spec(), Counter()

    async def refuse(session):
        raise SwarmError(code)

    with pytest.raises(SwarmError) as caught:
        await run_command(sessionmaker, spec, refuse)
    assert caught.value.code is code
    assert await receipt_of(sessionmaker, spec) is None

    retried = await run_command(sessionmaker, spec, h.create_task)  # тот же command_id сработал
    assert retried.status is CommandStatus.completed and retried.replayed is False and h.calls == 1


async def test_unexpected_crash_leaves_no_receipt_and_no_effect(sessionmaker):
    spec = make_spec()

    async def crash(session):
        await make_task(await session.connection())
        raise RuntimeError("сбой обработчика")

    with pytest.raises(RuntimeError):
        await run_command(sessionmaker, spec, crash)
    assert await receipt_of(sessionmaker, spec) is None and await count(sessionmaker, Task) == 0


async def test_owner_command_id_cannot_be_reused_for_another_command(sessionmaker):
    cid, h = uuid.uuid4(), Counter()
    await run_command(sessionmaker, make_spec(command_id=cid), h.create_task)
    other = make_spec(command_id=cid, command_kind="task.pause", target_scope="task:x")
    with pytest.raises(SwarmError) as caught:
        await run_command(sessionmaker, other, h.create_task)
    assert caught.value.code is ErrorCode.idempotency_conflict and h.calls == 1


async def test_run_principals_are_scope_separated(sessionmaker):
    cid, run_id, h = uuid.uuid4(), uuid.uuid4(), Counter()
    base = {"principal_id": run_id, "principal_kind": PrincipalKind.run, "command_id": cid}
    a = await run_command(sessionmaker, make_spec(**base, command_kind="agent.spawn", target_scope="run:1"), h.create_task)
    b = await run_command(sessionmaker, make_spec(**base, command_kind="agent.finish", target_scope="run:1"), h.create_task)
    assert a.replayed is False and b.replayed is False and h.calls == 2


async def test_lookup_is_scoped_to_the_actor(sessionmaker):
    spec, h = make_spec(), Counter()
    result = await run_command(sessionmaker, spec, h.create_task)
    async with transaction(sessionmaker) as session:
        mine = await lookup_owner_command(session, principal_id=OWNER, command_id=spec.command_id)
        theirs = await lookup_owner_command(session, principal_id=OTHER_OWNER, command_id=spec.command_id)
        missing = await lookup_owner_command(session, principal_id=OWNER, command_id=uuid.uuid4())
        wrong_scope = await lookup_command(
            session, principal_id=OWNER, command_kind=spec.command_kind,
            target_scope="task:other", command_id=spec.command_id,
        )
    assert mine == result and theirs is None and missing is None and wrong_scope is None


async def test_accepted_async_command_replays_with_same_operation(sessionmaker):
    spec, op_id = make_spec(command_kind="system.stop"), uuid.uuid4()
    calls = []

    async def accept(session):
        calls.append(1)
        return Outcome(status=CommandStatus.accepted, entity_type="stop_barrier", entity_id=uuid.uuid4(), operation_id=op_id)

    first = await run_command(sessionmaker, spec, accept)
    again = await run_command(sessionmaker, spec, accept)
    assert len(calls) == 1 and first.status is CommandStatus.accepted
    assert again.replayed is True and again.status is CommandStatus.accepted
    assert again.operation_id == str(op_id) == first.operation_id
    assert (await receipt_of(sessionmaker, spec)).operation_id == op_id


async def test_destroyed_full_response_points_to_the_operation_instead_of_resending(sessionmaker, owner_sessionmaker):
    spec, op_id = make_spec(command_kind="claim.start", pinned=True), uuid.uuid4()

    async def accept(session):
        return Outcome(status=CommandStatus.accepted, operation_id=op_id)

    await run_command(sessionmaker, spec, accept)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE command_receipts SET response = NULL"))
    with pytest.raises(SwarmError) as caught:
        await run_command(sessionmaker, spec, accept)
    assert caught.value.code is ErrorCode.state_conflict and caught.value.operation_id == str(op_id)
    assert (await receipt_of(sessionmaker, spec)).pinned is True


async def test_secret_in_result_is_refused_and_nothing_persists(sessionmaker):
    spec = make_spec()
    leaked = "sk-" + "a1B2" * 8

    async def leak(session):
        await make_task(await session.connection())
        return Outcome(result={"note": leaked})

    with pytest.raises(SwarmError) as caught:
        await run_command(sessionmaker, spec, leak)
    assert caught.value.code is ErrorCode.validation_error and leaked not in str(caught.value)
    assert await receipt_of(sessionmaker, spec) is None and await count(sessionmaker, Task) == 0


async def test_stored_codes_are_exactly_the_deterministic_ones():
    assert STORED_REJECTIONS == {
        ErrorCode.stale_revision, ErrorCode.stale_run, ErrorCode.state_conflict, ErrorCode.not_found,
        ErrorCode.validation_error, ErrorCode.unsupported_feature, ErrorCode.payload_too_large,
    }
