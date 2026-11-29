"""Чистые помощники отката: разбор id и ревизий, цель согласия, DTO точки и квитанции."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from swarmdeck.services import approvals, rollback
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

NOW = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)
POINT, REVERT = uuid.UUID(int=1), uuid.UUID(int=2)


def test_uuid_accepts_none_objects_and_strings_only():
    assert rollback._uuid(None) is None
    assert rollback._uuid(POINT) is POINT
    assert rollback._uuid(str(POINT)) == POINT
    for bad in ("не-uuid", 5):
        with pytest.raises(SwarmError) as caught:
            rollback._uuid(bad)
        assert caught.value.code is ErrorCode.validation_error


@pytest.mark.parametrize("value", ["0", "12"])
def test_revision_accepts_canonical_non_negative_integers(value):
    assert rollback._positive_or_zero_revision(value) == int(value)


@pytest.mark.parametrize("value", ["-1", "01", "+3", " 4", "1.0", "x", None])
def test_revision_rejects_everything_else(value):
    with pytest.raises(SwarmError) as caught:
        rollback._positive_or_zero_revision(value)
    assert caught.value.code is ErrorCode.validation_error


def test_approval_target_binds_point_revision_mode_and_revert_id():
    target = rollback.revert_approval_target(REVERT, POINT, "3")
    expected = approvals.hash_action(ApprovalKind.revert, POINT, 3, {"mode": "safe", "revert_id": str(REVERT)})
    assert (target.action_kind, target.target_id, target.target_revision, target.payload_hash) == (ApprovalKind.revert, POINT, 3, expected)
    assert rollback.revert_approval_target(REVERT, POINT, "3", mode="full").payload_hash != expected
    assert rollback.revert_approval_target(uuid.UUID(int=9), POINT, "3").payload_hash != expected
    for bad_revision, bad_mode in (("03", "safe"), ("3", "force")):
        with pytest.raises(SwarmError) as caught:
            rollback.revert_approval_target(REVERT, POINT, bad_revision, mode=bad_mode)
        assert caught.value.code is ErrorCode.validation_error


def point_row(**over):
    base = dict(
        rollback_point_id=POINT, revision=2, scope="task", reason="перед правкой", trigger="manual", trigger_operation_id=None,
        task_id=uuid.UUID(int=5), run_id=None, release_id=None, consistency_epoch=4, state="ready", domains=["files"],
        manifest_artifact_id=None, db_watermark=None, file_snapshot_ref=None, bytes=10, inodes=1, expires_at=None,
        captured_at=NOW, consumed_by_revert_id=None, target_revision=2,
    )
    return SimpleNamespace(**{**base, **over})


def test_point_dto_serializes_ids_and_optional_fields():
    plain = rollback._point_dto(point_row())
    assert plain.task_id == str(uuid.UUID(int=5)) and plain.run_id is None and plain.expires_at is None and plain.db_watermark is None
    full = rollback._point_dto(
        point_row(run_id=uuid.UUID(int=6), release_id=uuid.UUID(int=7), trigger_operation_id=uuid.UUID(int=8), manifest_artifact_id=uuid.UUID(int=9),
                  db_watermark=11, file_snapshot_ref="snap/1", expires_at=NOW, consumed_by_revert_id=REVERT)
    )
    assert full.run_id == str(uuid.UUID(int=6)) and full.consumed_by_revert_id == str(REVERT) and full.file_snapshot_ref == "snap/1"
    assert full.expires_at is not None and full.db_watermark is not None


def test_point_dto_maps_a_schema_violation_to_a_swarm_error():
    with pytest.raises(SwarmError):
        rollback._point_dto(point_row(scope="galaxy"))


def receipt_row(**over):
    base = dict(
        revert_id=REVERT, rollback_point_id=POINT, state="partial", reverted_domains=["files"],
        skipped_domains=[{"domain": "db_rows", "reason": "row_changed_after_point"}], unreverted_effect_ids=[uuid.UUID(int=3)],
        new_epoch=None, resumed_state="paused", operation_id=None, created_at=NOW,
    )
    return SimpleNamespace(**{**base, **over})


def test_receipt_dto_keeps_partial_outcome_details():
    receipt = rollback._receipt_dto(receipt_row())
    assert receipt.state == "partial" and receipt.unreverted_effect_ids == [str(uuid.UUID(int=3))]
    assert receipt.skipped_domains[0].domain == "db_rows" and receipt.new_epoch is None and receipt.operation_id is None
    done = rollback._receipt_dto(receipt_row(state="reverted", new_epoch=5, operation_id=uuid.UUID(int=4), skipped_domains=[]))
    assert done.new_epoch is not None and done.operation_id == str(uuid.UUID(int=4))


def test_receipt_dto_maps_a_schema_violation_to_a_swarm_error():
    with pytest.raises(SwarmError):
        rollback._receipt_dto(receipt_row(state="weird"))


class FakeSession:
    def __init__(self, **objects):
        self.objects = objects

    async def get(self, model, key):
        return self.objects.get(model.__name__)


def capture_request(**over):
    from swarmdeck.wire import c21_rollback as dto

    base = dict(scope="task", reason="r", trigger="manual", consistency_epoch="1", expected_revision="3", domains=["files"])
    return dto.RollbackCaptureDTO.model_validate({**base, **over})


async def scope(session, **over):
    return await rollback._scope_rows(session, capture_request(**over))


async def refused(session, code, **over):
    with pytest.raises(SwarmError) as caught:
        await scope(session, **over)
    assert caught.value.code is code


TASK, RUN, RELEASE = uuid.UUID(int=11), uuid.UUID(int=12), uuid.UUID(int=13)


async def test_task_scope_needs_an_existing_task_at_the_expected_revision():
    task = SimpleNamespace(revision=3)
    assert await scope(FakeSession(Task=task), task_id=str(TASK)) == (TASK, None, None, 3)
    await refused(FakeSession(Task=task), ErrorCode.validation_error)
    await refused(FakeSession(), ErrorCode.not_found, task_id=str(TASK))
    await refused(FakeSession(Task=SimpleNamespace(revision=4)), ErrorCode.stale_revision, task_id=str(TASK))


async def test_run_scope_needs_a_run_of_the_same_task():
    task = SimpleNamespace(revision=3)
    ok = FakeSession(Task=task, AgentRun=SimpleNamespace(task_id=TASK))
    assert await scope(ok, scope="run", task_id=str(TASK), run_id=str(RUN)) == (TASK, RUN, None, 3)
    await refused(ok, ErrorCode.validation_error, scope="run", task_id=str(TASK))
    await refused(FakeSession(Task=task), ErrorCode.not_found, scope="run", task_id=str(TASK), run_id=str(RUN))
    foreign = FakeSession(Task=task, AgentRun=SimpleNamespace(task_id=uuid.UUID(int=99)))
    await refused(foreign, ErrorCode.not_found, scope="run", task_id=str(TASK), run_id=str(RUN))


async def test_release_and_system_scopes_validate_their_identifiers():
    assert await scope(FakeSession(), scope="release", release_id=str(RELEASE)) == (None, None, RELEASE, 3)
    await refused(FakeSession(), ErrorCode.validation_error, scope="release")
    assert await scope(FakeSession(), scope="system") == (None, None, None, 3)
    await refused(FakeSession(), ErrorCode.validation_error, scope="system", release_id=str(RELEASE))
