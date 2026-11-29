import uuid

import pytest
from pydantic import ValidationError

from swarmdeck.wire.c01_lease import HeartbeatResponse, StartedTaskRun
from swarmdeck.wire.c02_task import Hold, TaskResult, TaskSnapshot, Wait

_ID = str(uuid.uuid4())
_OTHER_ID = str(uuid.uuid4())
_TIME = "2026-10-08T12:00:00.000000Z"


def _snapshot(**overrides):
    data = {
        "task_id": _ID,
        "revision": "1",
        "parent_task_id": None,
        "root_task_id": _ID,
        "retry_of": None,
        "role": "researcher",
        "state": "queued",
        "wait": None,
        "holds": [],
        "watchdog": "ok",
        "active_run_id": None,
        "run_epoch": "0",
        "result_outcome": None,
        "artifact_ids": [],
        "updated_at": _TIME,
    }
    data.update(overrides)
    return data


def test_task_snapshot_is_strict_and_never_contains_auth_storage() -> None:
    snapshot = TaskSnapshot.model_validate(_snapshot())
    assert "token_hash" not in snapshot.model_dump()
    with pytest.raises(ValidationError):
        TaskSnapshot.model_validate(_snapshot(token_hash="sha256:" + "a" * 64))
    with pytest.raises(ValidationError):
        TaskSnapshot.model_validate(_snapshot(state="paused", resume_state="queued"))


def test_hold_and_wait_use_wire_revisions_and_ids() -> None:
    hold = Hold(
        hold_id=_OTHER_ID,
        kind="owner",
        reason="пауза",
        created_at=_TIME,
        stop_epoch=None,
    )
    wait = Wait(
        wait_id=_OTHER_ID,
        generation="1",
        reason="children",
        question_id=None,
        child_task_ids=[_ID],
        completion_policy="all_terminal",
        operation_id=None,
        checkpoint_artifact_id=_ID,
        satisfied=False,
    )
    assert hold.kind == "owner"
    assert wait.generation == "1"
    with pytest.raises(ValidationError):
        Wait(
            wait_id=_OTHER_ID,
            generation="1",
            reason="children",
            question_id=None,
            child_task_ids=[],
            completion_policy="all_terminal",
            operation_id=None,
            checkpoint_artifact_id=None,
            satisfied=False,
        )


def test_result_shape_and_heartbeat_do_not_expose_tokens() -> None:
    result = TaskResult(
        summary="готово",
        reason=None,
        limitations=[],
        artifact_ids=[_ID],
        test_result_ids=[_OTHER_ID],
    )
    heartbeat = HeartbeatResponse(
        lease_expires_at=_TIME,
        task_revision="2",
        run_epoch="1",
        stop_epoch="0",
    )
    started = StartedTaskRun(
        task_id=_ID,
        run_id=_OTHER_ID,
        lease_id=_ID,
        run_epoch="1",
        lease_expires_at=_TIME,
        run_token="one-time-value",
    )
    assert set(result.model_dump()) == {
        "summary", "reason", "limitations", "artifact_ids", "test_result_ids"
    }
    assert set(heartbeat.model_dump()) == {
        "lease_expires_at", "task_revision", "run_epoch", "stop_epoch"
    }
    assert "one-time-value" not in repr(started)
