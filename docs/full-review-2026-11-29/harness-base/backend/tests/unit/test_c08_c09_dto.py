import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from swarmdeck.wire.c08_outbox import (
    Consumer,
    Delivery,
    DeliveryState,
    EntityRef,
    EntityType,
    EventType,
    OutboxEvent,
)
from swarmdeck.wire.c09_feed import (
    FeedEvent,
    FeedFilter,
    FeedResetRequired,
    InvalidatePayload,
    InvalidationReason,
    Snapshot,
    SnapshotScope,
    filter_digest,
    format_reset_required,
    format_sse_frame,
    reconcile_last_event_id,
    sign_cursor,
    verify_cursor,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

KEY = bytes(range(32))
PRINCIPAL = str(uuid.uuid4())


def cursor_for(*, principal_id: str = PRINCIPAL, filter_hash: str | None = None) -> str:
    return sign_cursor(
        signing_key=KEY,
        feed_id="system",
        principal_id=principal_id,
        filter_hash=filter_hash or filter_digest(),
        generation=1,
        seq=4,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )


def test_outbox_dtos_reject_extra_fields_bad_state_and_duplicate_artifacts():
    now = format_time(datetime.now(UTC))
    event = OutboxEvent(
        event_id=str(uuid.uuid4()),
        event_type=EventType.task_changed.value,
        entity_ref=EntityRef(type=EntityType.task, id=str(uuid.uuid4())),
        entity_revision="1",
        occurred_at=now,
        payload_ref=None,
        artifact_ids=[],
        correlation_id=str(uuid.uuid4()),
    )
    assert event.schema_version == "0.2"
    with pytest.raises(ValidationError):
        Delivery(
            event_id=event.event_id,
            consumer="unknown",
            state=DeliveryState.pending,
            attempt_no=0,
            available_at=now,
            lease_id=None,
            lease_epoch="0",
            lease_expires_at=None,
            last_error_code=None,
            remote_message_ref=None,
        )
    with pytest.raises(ValidationError):
        Delivery(
            event_id=event.event_id,
            consumer=Consumer.telegram,
            state=DeliveryState.inflight,
            attempt_no=1,
            available_at=now,
            lease_id=None,
            lease_epoch="1",
            lease_expires_at=None,
            last_error_code=None,
            remote_message_ref=None,
        )
    with pytest.raises(ValidationError):
        OutboxEvent(
            **{
                **event.model_dump(),
                "artifact_ids": [str(uuid.uuid4()), str(uuid.uuid4())],
                "extra": True,
            }
        )


def test_feed_dtos_are_strict_and_filters_have_canonical_set_order():
    task = FeedFilter(event_types=[EventType.task_changed, EventType.usage_changed])
    reverse = FeedFilter(event_types=[EventType.usage_changed, EventType.task_changed])
    assert filter_digest(task) == filter_digest(reverse)
    with pytest.raises(ValidationError):
        FeedFilter(event_types=[EventType.task_changed, EventType.task_changed])
    with pytest.raises(ValidationError):
        Snapshot(
            scope=SnapshotScope.task,
            task_id=None,
            as_of=format_time(datetime.now(UTC)),
            cursor=cursor_for(),
            entities={},
        )
    with pytest.raises(ValidationError):
        InvalidatePayload(invalidate=True, reason=InvalidationReason.changed, extra="x")


def test_scoped_hmac_cursor_distinguishes_forgery_and_foreign_scope():
    selected = FeedFilter(event_types=[EventType.task_changed])
    digest = filter_digest(selected)
    cursor = cursor_for(filter_hash=digest)
    claims = verify_cursor(
        cursor,
        signing_key=KEY,
        feed_id="system",
        principal_id=PRINCIPAL,
        filter_hash=digest,
    )
    assert claims.seq == "4"
    assert "=" not in cursor
    with pytest.raises(SwarmError) as caught:
        verify_cursor(
            cursor,
            signing_key=KEY,
            feed_id="system",
            principal_id=str(uuid.uuid4()),
            filter_hash=digest,
        )
    assert caught.value.code is ErrorCode.forbidden
    with pytest.raises(SwarmError) as caught:
        verify_cursor(
            cursor,
            signing_key=KEY,
            feed_id="system",
            principal_id=PRINCIPAL,
            filter_hash=filter_digest(),
        )
    assert caught.value.code is ErrorCode.forbidden

    replacement = "A" if cursor[0] != "A" else "B"
    with pytest.raises(SwarmError) as caught:
        verify_cursor(
            replacement + cursor[1:],
            signing_key=KEY,
            feed_id="system",
            principal_id=PRINCIPAL,
            filter_hash=digest,
        )
    assert caught.value.code is ErrorCode.validation_error


def test_sse_cursor_reconciliation_and_frames_are_unambiguous():
    cursor = cursor_for()
    assert reconcile_last_event_id(cursor, cursor) == cursor
    assert reconcile_last_event_id(None, cursor) == cursor
    with pytest.raises(SwarmError) as caught:
        reconcile_last_event_id(cursor, cursor + "A")
    assert caught.value.code is ErrorCode.validation_error

    event = FeedEvent(
        event_id=str(uuid.uuid4()),
        cursor=cursor,
        event_type=EventType.task_changed,
        entity_ref=EntityRef(type=EntityType.task, id=str(uuid.uuid4())),
        entity_revision="2",
        occurred_at=format_time(datetime.now(UTC)),
        task_id=None,
        run_id=None,
        correlation_id=str(uuid.uuid4()),
        payload={"invalidate": True, "reason": "changed"},
    )
    frame = format_sse_frame(event)
    assert frame.startswith(f"event: task.changed\nid: {cursor}\ndata: ")
    assert frame.endswith("\n\n")
    reset = format_reset_required(12)
    assert reset.startswith("event: feed.reset_required\ndata: ")
    assert "\nid:" not in reset
    assert FeedResetRequired(watermark="12").watermark == "12"
