from __future__ import annotations

import uuid

import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.journal import (
    assert_can_read_session,
    assert_summary_size,
    assert_truncation_metadata,
)


def test_summary_limit_counts_utf8_bytes() -> None:
    assert_summary_size("я" * 2048)
    with pytest.raises(GuardViolation) as exc:
        assert_summary_size("я" * 2049)
    assert exc.value.code == "payload_too_large"


def test_truncation_requires_artifact_and_keeps_sequence_bounds() -> None:
    assert_truncation_metadata(
        entries_truncated=True,
        payload_truncated=True,
        entry_count=5,
        first_seq=1,
        last_seq=5,
        payload_artifact_id=uuid.uuid4(),
        payload_digest="sha256:" + "a" * 64,
        payload_bytes=5000,
    )
    with pytest.raises(GuardViolation):
        assert_truncation_metadata(
            entries_truncated=True,
            payload_truncated=False,
            entry_count=5,
            first_seq=None,
            last_seq=5,
        )
    with pytest.raises(GuardViolation):
        assert_truncation_metadata(
            entries_truncated=False,
            payload_truncated=True,
            entry_count=5,
            first_seq=1,
            last_seq=5,
        )


def test_agent_cannot_read_another_run_even_with_valid_uuid() -> None:
    own = uuid.uuid4()
    other = uuid.uuid4()
    assert_can_read_session(owner=False, actor_run_id=own, session_run_id=own)
    with pytest.raises(GuardViolation) as exc:
        assert_can_read_session(owner=False, actor_run_id=own, session_run_id=other)
    assert exc.value.code == "not_found"
    with pytest.raises(GuardViolation) as missing:
        assert_can_read_session(owner=False, actor_run_id=own, session_run_id=None)
    assert missing.value.code == "not_found"
