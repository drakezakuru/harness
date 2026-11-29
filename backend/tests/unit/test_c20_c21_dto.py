from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from swarmdeck.wire.c20_journal import JournalEntryDTO, SessionRunDTO
from swarmdeck.wire.c21_rollback import RevertReceiptDTO, RollbackPointDTO


def test_journal_dtos_are_strict_and_expose_only_artifact_refs() -> None:
    run_id = str(uuid.uuid4())
    session = SessionRunDTO(
        session_id=str(uuid.uuid4()),
        task_id=str(uuid.uuid4()),
        run_id=run_id,
        run_epoch="1",
        parent_session_id=None,
        root_task_id=str(uuid.uuid4()),
        role="coder",
        subrole=None,
        adapter={},
        prompt_bundle_id=None,
        prompt_bundle_revision=None,
        started_at="2026-10-08T12:00:00.000000Z",
        finished_at=None,
        outcome=None,
        entry_count=0,
        first_seq=None,
        last_seq=None,
        entries_truncated=False,
        transcript_artifact_id=None,
        last_rollback_point_id=None,
        retention_class="pinned",
        created_at="2026-10-08T12:00:00.000000Z",
    )
    entry = JournalEntryDTO(
        entry_id=str(uuid.uuid4()),
        session_id=session.session_id,
        seq="1",
        kind="llm_response",
        occurred_at="2026-10-08T12:00:01.000000Z",
        actor_run_id=run_id,
        operation_id=None,
        attempt_id=None,
        summary="ключ вырезан",
        payload_artifact_id=str(uuid.uuid4()),
        payload_digest="sha256:" + "a" * 64,
        payload_bytes=12,
        payload_truncated=False,
        classification="secret_redacted",
        redaction_state="partial",
        correlation_id=str(uuid.uuid4()),
    )
    assert session.outcome is None and session.finished_at is None
    assert "payload" not in JournalEntryDTO.model_fields
    assert "payload_content" not in entry.model_dump_json()
    with pytest.raises(ValidationError):
        JournalEntryDTO.model_validate({**entry.model_dump(), "secret": "ignored"})


def test_rollback_dtos_do_not_expose_manifest_contents() -> None:
    point = RollbackPointDTO(
        rollback_point_id=str(uuid.uuid4()),
        revision="1",
        scope="task",
        reason="до изменения workspace",
        trigger="pre_write",
        trigger_operation_id=None,
        task_id=str(uuid.uuid4()),
        run_id=None,
        release_id=None,
        consistency_epoch="2",
        state="ready",
        domains=["files"],
        manifest_artifact_id=None,
        db_watermark=None,
        file_snapshot_ref="snap://fixture",
        bytes=10,
        inodes=2,
        expires_at=None,
        captured_at="2026-10-08T12:00:00.000000Z",
        consumed_by_revert_id=None,
        expected_revision="1",
    )
    receipt = RevertReceiptDTO(
        revert_id=str(uuid.uuid4()),
        rollback_point_id=point.rollback_point_id,
        state="partial",
        reverted_domains=["files"],
        skipped_domains=[{"domain": "db_schema", "reason": "incompatible_schema"}],
        unreverted_effect_ids=[],
        new_epoch=None,
        resumed_state="paused",
        operation_id=None,
        created_at="2026-10-08T12:05:00.000000Z",
    )
    assert "manifest" not in RollbackPointDTO.model_fields
    assert receipt.state == "partial"
    with pytest.raises(ValidationError):
        RevertReceiptDTO.model_validate({**receipt.model_dump(), "secret": "not allowed"})
