"""C09: строгие feed DTO, подписанный cursor и функции SSE-форматирования."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from swarmdeck.wire.c08_outbox import SCHEMA_VERSION, EntityRef, EntityType, EventType
from swarmdeck.wire.canonical import canonical_json, strict_json_loads
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation
from swarmdeck.wire.types import (
    ID,
    Cursor,
    Digest,
    Revision,
    Sequence,
    Time,
    decode_cursor,
    encode_cursor,
    format_time,
    text_max,
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InvalidationReason(StrEnum):
    changed = "changed"
    deleted = "deleted"
    settled = "settled"
    reconciled = "reconciled"


class LogLevel(StrEnum):
    debug = "debug"
    info = "info"
    warning = "warning"
    error = "error"


class InvalidatePayload(_Strict):
    invalidate: Literal[True]
    reason: InvalidationReason


class LogPayload(_Strict):
    level: LogLevel
    message: text_max(4096)
    service: text_max(128)


class FeedFilter(_Strict):
    event_types: list[EventType] = Field(default_factory=list)
    entity_types: list[EntityType] = Field(default_factory=list)
    task_id: ID | None = None
    run_id: ID | None = None

    @field_validator("event_types", "entity_types", mode="before")
    @classmethod
    def _normalize_set(cls, value: Any) -> Any:
        if value is None:
            return []
        values = list(value)
        names = [str(getattr(item, "value", item)) for item in values]
        if len(set(names)) != len(names):
            raise ValueError("повтор значения фильтра")
        return [item for _, item in sorted(zip(names, values, strict=True))]


class FeedEvent(_Strict):
    schema_version: Literal["0.2"] = SCHEMA_VERSION
    event_id: ID
    cursor: Cursor
    event_type: EventType
    entity_ref: EntityRef
    entity_revision: Revision
    occurred_at: Time
    task_id: ID | None
    run_id: ID | None
    correlation_id: ID
    payload: InvalidatePayload | LogPayload

    @model_validator(mode="after")
    def _payload_matches_type(self) -> FeedEvent:
        if (self.event_type is EventType.log_appended) != isinstance(self.payload, LogPayload):
            raise ValueError("payload не соответствует event_type")
        return self


class FeedPage(_Strict):
    schema_version: Literal["0.2"] = SCHEMA_VERSION
    items: list[FeedEvent]
    next_cursor: Cursor
    has_more: StrictBool


class SnapshotScope(StrEnum):
    system = "system"
    task = "task"


class Snapshot(_Strict):
    schema_version: Literal["0.2"] = SCHEMA_VERSION
    scope: SnapshotScope
    task_id: ID | None
    as_of: Time
    cursor: Cursor
    entities: dict[str, Any]

    @model_validator(mode="after")
    def _scope_matches_task(self) -> Snapshot:
        if (self.scope is SnapshotScope.task) != (self.task_id is not None):
            raise ValueError("task_id обязателен только для task scope")
        return self


class FeedResetRequired(_Strict):
    event: Literal["feed.reset_required"] = "feed.reset_required"
    watermark: Sequence


class CursorClaims(_Strict):
    schema_version: Literal["0.2"] = SCHEMA_VERSION
    feed_id: text_max(64)
    principal_id: ID
    filter_digest: Digest
    generation: Revision
    seq: Sequence
    expires_at: Time


def filter_digest(filters: FeedFilter | None = None) -> str:
    normalized = filters or FeedFilter()
    body = canonical_json(normalized.model_dump(mode="json"))
    return "sha256:" + hashlib.sha256(body).hexdigest()


def sign_cursor(
    *,
    signing_key: bytes,
    feed_id: str,
    principal_id: str,
    filter_hash: str,
    generation: int,
    seq: int,
    expires_at: datetime,
) -> str:
    """Подписывает scope и позицию; ключ передаёт вызывающий, он не хранится в коде."""
    if not isinstance(signing_key, bytes) or len(signing_key) < 32:
        raise SwarmError(ErrorCode.validation_error)
    try:
        claims = CursorClaims(
            feed_id=feed_id,
            principal_id=principal_id,
            filter_digest=filter_hash,
            generation=str(generation),
            seq=str(seq),
            expires_at=format_time(expires_at),
        )
        raw = canonical_json(claims.model_dump(mode="json"))
        token = encode_cursor(raw + hmac.digest(signing_key, raw, "sha256"))
        TypeAdapter(Cursor).validate_python(token)
        return token
    except (TypeError, ValueError, ValidationError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def verify_cursor(
    cursor: str,
    *,
    signing_key: bytes,
    feed_id: str,
    principal_id: str,
    filter_hash: str,
) -> CursorClaims:
    """Проверяет подпись до чтения claims; несовпавший подписанный scope запрещён."""
    if not isinstance(signing_key, bytes) or len(signing_key) < 32:
        raise SwarmError(ErrorCode.validation_error)
    try:
        TypeAdapter(Cursor).validate_python(cursor)
        raw = decode_cursor(cursor)
        if len(raw) <= 32:
            raise ValueError("cursor")
        body, signature = raw[:-32], raw[-32:]
        if not hmac.compare_digest(signature, hmac.digest(signing_key, body, "sha256")):
            raise ValueError("signature")
        claims = CursorClaims.model_validate(strict_json_loads(body))
    except (TypeError, ValueError, UnicodeDecodeError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            raise error_from_validation(exc) from exc
        raise SwarmError(ErrorCode.validation_error) from exc
    if (
        claims.feed_id != feed_id
        or claims.principal_id != principal_id
        or claims.filter_digest != filter_hash
    ):
        raise SwarmError(ErrorCode.forbidden)
    return claims


def reconcile_last_event_id(last_event_id: str | None, cursor: str | None) -> str | None:
    """SSE `Last-Event-ID` и query cursor обязаны указывать на одну позицию."""
    try:
        if last_event_id is not None:
            TypeAdapter(Cursor).validate_python(last_event_id)
        if cursor is not None:
            TypeAdapter(Cursor).validate_python(cursor)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    if last_event_id is not None and cursor is not None and last_event_id != cursor:
        raise SwarmError(ErrorCode.validation_error)
    return last_event_id if last_event_id is not None else cursor


def format_sse_frame(event: FeedEvent) -> str:
    data = canonical_json(event.model_dump(mode="json")).decode("utf-8")
    return f"event: {event.event_type.value}\nid: {event.cursor}\ndata: {data}\n\n"


def format_reset_required(watermark: int | str) -> str:
    dto = FeedResetRequired(watermark=str(watermark))
    data = canonical_json(dto.model_dump(mode="json")).decode("utf-8")
    return f"event: feed.reset_required\ndata: {data}\n\n"


__all__ = [
    "CursorClaims", "FeedEvent", "FeedFilter", "FeedPage", "FeedResetRequired", "InvalidatePayload",
    "InvalidationReason", "LogLevel", "LogPayload", "Snapshot", "SnapshotScope", "filter_digest",
    "format_reset_required", "format_sse_frame", "reconcile_last_event_id", "sign_cursor", "verify_cursor",
]
