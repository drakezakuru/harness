"""C08: закрытый registry outbox и строгие DTO доставки."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from swarmdeck.wire.types import ID, Count, Epoch, Revision, Time, text_max

SCHEMA_VERSION = "0.2"


class Consumer(StrEnum):
    telegram = "telegram"
    jsonl = "jsonl"


class DeliveryState(StrEnum):
    pending = "pending"
    inflight = "inflight"
    delivered = "delivered"
    dead_letter = "dead_letter"


class EventType(StrEnum):
    system_changed = "system.changed"
    task_changed = "task.changed"
    approval_changed = "approval.changed"
    operation_changed = "operation.changed"
    finding_changed = "finding.changed"
    credential_changed = "credential.changed"
    usage_changed = "usage.changed"
    verification_changed = "verification.changed"
    browser_changed = "browser.changed"
    release_changed = "release.changed"
    artifact_changed = "artifact.changed"
    prompt_changed = "prompt.changed"
    profile_changed = "profile.changed"
    session_changed = "session.changed"
    rollback_changed = "rollback.changed"
    log_appended = "log.appended"


class EntityType(StrEnum):
    system = "system"
    task = "task"
    approval = "approval"
    operation = "operation"
    finding = "finding"
    credential = "credential"
    attempt = "attempt"
    verification_request = "verification_request"
    browser_session = "browser_session"
    release = "release"
    artifact = "artifact"
    prompt_bundle = "prompt_bundle"
    profile = "profile"
    session_run = "session_run"
    rollback_point = "rollback_point"


EVENT_ENTITY_TYPES: dict[EventType, frozenset[EntityType]] = {
    EventType.system_changed: frozenset({EntityType.system}),
    EventType.task_changed: frozenset({EntityType.task}),
    EventType.approval_changed: frozenset({EntityType.approval}),
    EventType.operation_changed: frozenset({EntityType.operation}),
    EventType.finding_changed: frozenset({EntityType.finding}),
    EventType.credential_changed: frozenset({EntityType.credential}),
    EventType.usage_changed: frozenset({EntityType.attempt}),
    EventType.verification_changed: frozenset({EntityType.verification_request}),
    EventType.browser_changed: frozenset({EntityType.browser_session}),
    EventType.release_changed: frozenset({EntityType.release}),
    EventType.artifact_changed: frozenset({EntityType.artifact}),
    EventType.prompt_changed: frozenset({EntityType.prompt_bundle}),
    EventType.profile_changed: frozenset({EntityType.profile}),
    EventType.session_changed: frozenset({EntityType.session_run}),
    EventType.rollback_changed: frozenset({EntityType.rollback_point}),
    EventType.log_appended: frozenset({EntityType.task, EntityType.session_run}),
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EntityRef(_Strict):
    type: EntityType
    id: ID


class OutboxEvent(_Strict):
    event_id: ID
    schema_version: Literal["0.2"] = SCHEMA_VERSION
    event_type: text_max(128)
    entity_ref: EntityRef
    entity_revision: Revision
    occurred_at: Time
    payload_ref: ID | None
    artifact_ids: list[ID]
    correlation_id: ID

    @model_validator(mode="after")
    def _unique_artifacts(self) -> OutboxEvent:
        if len(set(self.artifact_ids)) != len(self.artifact_ids):
            raise ValueError("повтор artifact_id")
        return self


class Delivery(_Strict):
    event_id: ID
    consumer: Consumer
    state: DeliveryState
    attempt_no: Count
    available_at: Time
    lease_id: ID | None
    lease_epoch: Epoch
    lease_expires_at: Time | None
    last_error_code: text_max(80) | None
    remote_message_ref: text_max(512) | None

    @model_validator(mode="after")
    def _lease_matches_state(self) -> Delivery:
        has_lease = self.lease_id is not None and self.lease_expires_at is not None
        if (self.state is DeliveryState.inflight) != has_lease:
            raise ValueError("lease обязателен только для inflight")
        if (self.lease_id is None) != (self.lease_expires_at is None):
            raise ValueError("поля lease должны быть заполнены вместе")
        return self


class OutboxClaim(_Strict):
    event: OutboxEvent
    consumer: Consumer
    attempt_no: Count
    lease_id: ID
    lease_epoch: Epoch
    lease_expires_at: Time


__all__ = [
    "EVENT_ENTITY_TYPES", "SCHEMA_VERSION", "Consumer", "Delivery", "DeliveryState",
    "EntityRef", "EntityType", "EventType", "OutboxClaim", "OutboxEvent",
]
