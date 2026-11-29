"""revert_rollback_point: что видит владелец, когда обработчик домена падает, и порядок отказов до применения."""

import uuid

import pytest
from sqlalchemy import select
from test_rollback_points import _seed_task_run

from swarmdeck.core.models.journal import RevertReceipt
from swarmdeck.services import rollback
from swarmdeck.services.rollback import DomainCapture, DomainRevert
from swarmdeck.wire.c21_rollback import RollbackCaptureDTO
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


class Handler:
    """Снимает пустой манифест; поведение отката задаёт тест."""

    def __init__(self, revert):
        self._revert, self.calls = revert, 0

    async def capture(self, session, context):
        return DomainCapture(manifest={"ok": True})

    async def revert(self, session, context, manifest):
        self.calls += 1
        return await self._revert()


def request(task_id, domains):
    return RollbackCaptureDTO(
        scope="task", reason="тест", trigger="pre_config", task_id=str(task_id), run_id=None, release_id=None,
        consistency_epoch="1", expected_revision="1", domains=domains,
    )


async def point(sessionmaker, task_id, handlers, domains):
    async with sessionmaker.begin() as session:
        return await rollback.capture_rollback_point(session, request(task_id, domains), handlers=handlers)


async def revert(sessionmaker, point_dto, handlers, **over):
    kwargs = {"revert_id": uuid.uuid4(), "rollback_point_id": uuid.UUID(point_dto.rollback_point_id), "expected_revision": "1", "handlers": handlers, **over}
    async with sessionmaker.begin() as session:
        return await rollback.revert_rollback_point(session, **kwargs)


async def ok():
    return DomainRevert(True)


async def raises(exc):
    raise exc


def failing(exc):
    async def run():
        raise exc

    return run


async def test_a_handler_that_fails_cleanly_is_reported_as_apply_failed_and_the_next_domain_still_runs(owner_engine, sessionmaker, recorded_events):
    task_id, _ = await _seed_task_run(owner_engine)
    handlers = {"bad": Handler(failing(OSError("диск"))), "good": Handler(ok)}
    receipt = await revert(sessionmaker, await point(sessionmaker, task_id, handlers, ["bad", "good"]), handlers)
    assert receipt.state == "partial" and receipt.reverted_domains == ["good"]
    assert [item.model_dump() for item in receipt.skipped_domains] == [{"domain": "bad", "reason": "apply_failed"}]
    assert handlers["bad"].calls == 1 and handlers["good"].calls == 1


@pytest.mark.parametrize("exc", [ValueError("x"), SwarmError(ErrorCode.state_conflict)])
async def test_expected_handler_errors_are_apply_failed_too(owner_engine, sessionmaker, recorded_events, exc):
    task_id, _ = await _seed_task_run(owner_engine)
    handlers = {"bad": Handler(failing(exc))}
    receipt = await revert(sessionmaker, await point(sessionmaker, task_id, handlers, ["bad"]), handlers)
    assert receipt.state == "partial" and [item.reason for item in receipt.skipped_domains] == ["apply_failed"]


async def test_an_unexpected_handler_crash_makes_the_outcome_unknown_and_stops_the_remaining_domains(owner_engine, sessionmaker, recorded_events):
    task_id, _ = await _seed_task_run(owner_engine)
    handlers = {"first": Handler(ok), "crash": Handler(failing(RuntimeError("неожиданно"))), "after": Handler(ok)}
    receipt = await revert(sessionmaker, await point(sessionmaker, task_id, handlers, ["first", "crash", "after"]), handlers)
    assert receipt.state == "unknown"  # не «откатилось» и не «не откатилось»
    assert receipt.reverted_domains == ["first"] and handlers["after"].calls == 0
    assert [(item.domain, item.reason) for item in receipt.skipped_domains] == [("crash", "unknown_result")]


async def test_a_handler_that_says_it_did_not_revert_is_skipped_with_its_reason(owner_engine, sessionmaker, recorded_events):
    task_id, _ = await _seed_task_run(owner_engine)

    async def declines():
        return DomainRevert(False, "owner_changed_it")

    handlers = {"soft": Handler(declines)}
    receipt = await revert(sessionmaker, await point(sessionmaker, task_id, handlers, ["soft"]), handlers)
    assert receipt.state == "partial" and receipt.reverted_domains == []
    assert [(item.domain, item.reason) for item in receipt.skipped_domains] == [("soft", "owner_changed_it")]


async def test_the_guards_refuse_before_any_handler_runs(owner_engine, sessionmaker, recorded_events):
    task_id, _ = await _seed_task_run(owner_engine)
    handlers = {"d": Handler(ok)}
    created = await point(sessionmaker, task_id, handlers, ["d"])

    async def refused(**over):
        with pytest.raises(SwarmError) as info:
            await revert(sessionmaker, created, handlers, **over)
        return info.value.code

    assert await refused(owner_action=False) == ErrorCode.forbidden
    assert await refused(mode="full") == ErrorCode.unsupported_feature
    assert await refused(expected_revision="7") == ErrorCode.stale_revision
    assert await refused(rollback_point_id=uuid.uuid4()) == ErrorCode.not_found
    assert handlers["d"].calls == 0


async def test_replaying_a_revert_returns_the_same_receipt_and_a_different_request_conflicts(owner_engine, sessionmaker, recorded_events):
    task_id, _ = await _seed_task_run(owner_engine)
    handlers = {"d": Handler(ok)}
    created = await point(sessionmaker, task_id, handlers, ["d"])
    revert_id = uuid.uuid4()
    first = await revert(sessionmaker, created, handlers, revert_id=revert_id)
    again = await revert(sessionmaker, created, handlers, revert_id=revert_id)
    assert again == first and handlers["d"].calls == 1  # повтор не применяет откат второй раз
    other_point = await point(sessionmaker, task_id, handlers, ["d"])
    with pytest.raises(SwarmError) as info:
        await revert(sessionmaker, other_point, handlers, revert_id=revert_id)  # тот же id, другая точка
    assert info.value.code == ErrorCode.idempotency_conflict
    async with sessionmaker.begin() as session:
        assert len((await session.execute(select(RevertReceipt))).scalars().all()) == 1


async def test_capture_refuses_empty_duplicate_and_overlong_domain_lists(owner_engine, sessionmaker, recorded_events):
    task_id, _ = await _seed_task_run(owner_engine)
    for domains in ([], ["a", "a"], ["я" * 41], [""]):
        with pytest.raises(SwarmError) as info:
            await point(sessionmaker, task_id, {}, domains)
        assert info.value.code == ErrorCode.validation_error
