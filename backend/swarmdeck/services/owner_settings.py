"""Настройки владельца, управляющие безопасностью claim."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.services import events
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

ClaimTrustMode = Literal["auto", "confirm"]
_CLAIM_TRUST_ENTITY_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/claim-trust-settings")


@dataclass(frozen=True)
class ClaimTrustSettings:
    mode: ClaimTrustMode
    revision: int
    updated_at: str

    def as_dict(self) -> dict[str, str]:
        return {"mode": self.mode, "revision": int_to_rev(self.revision), "updated_at": self.updated_at}


def confirmation_required(mode: str, card_requirement: str) -> bool:
    if mode not in ("auto", "confirm"):
        raise ValueError("mode")
    return mode == "confirm" or getattr(card_requirement, "value", card_requirement) != "none"


async def get_claim_trust(session: AsyncSession) -> ClaimTrustSettings:
    row = (
        await session.execute(
            text("SELECT mode, revision, updated_at FROM claim_trust_settings WHERE singleton_id = 1")
        )
    ).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return ClaimTrustSettings(mode=row.mode, revision=row.revision, updated_at=format_time(row.updated_at))


async def set_claim_trust(
    session: AsyncSession,
    mode: ClaimTrustMode,
    *,
    expected_revision: int,
    actor_id: uuid.UUID,
    correlation_id: uuid.UUID,
) -> ClaimTrustSettings:
    if mode not in ("auto", "confirm"):
        raise SwarmError(ErrorCode.validation_error)

    current = (
        await session.execute(
            text("SELECT mode, revision FROM claim_trust_settings WHERE singleton_id = 1 FOR UPDATE")
        )
    ).one_or_none()
    if current is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    if current.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    if current.mode == mode:
        return await get_claim_trust(session)

    updated = (
        await session.execute(
            text("""
UPDATE claim_trust_settings
SET mode = :mode, revision = revision + 1, updated_at = transaction_timestamp()
WHERE singleton_id = 1
RETURNING mode, revision, updated_at
"""),
            {"mode": mode},
        )
    ).one()
    await roy_audit.append_legacy(
        session,
        actor_id=actor_id,
        action="claim_trust.changed",
        entity_type="owner_settings",
        entity_id=_CLAIM_TRUST_ENTITY_ID,
        before={"mode": current.mode},
        after={"mode": updated.mode},
        revision=updated.revision,
    )
    await events.emit(
        session,
        events.DomainEvent(
            event_type="system.changed",
            entity_type="system",
            entity_id=_CLAIM_TRUST_ENTITY_ID,
            entity_revision=updated.revision,
            correlation_id=correlation_id,
            payload={"invalidate": True, "reason": "changed"},
        ),
    )
    return ClaimTrustSettings(mode=updated.mode, revision=updated.revision, updated_at=format_time(updated.updated_at))


async def claim_requires_confirmation(session: AsyncSession, card_requirement: str) -> bool:
    settings = await get_claim_trust(session)
    return confirmation_required(settings.mode, card_requirement)


_NOTIFICATION_ENTITY_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/owner-notification-settings")


@dataclass(frozen=True)
class NotificationSettings:
    quiet_start_utc_minute: int | None
    quiet_end_utc_minute: int | None
    owner_utc_offset_minutes: int
    digest_enabled: bool
    revision: int
    updated_at: str

    def as_dict(self) -> dict:
        return {
            "quiet_start_utc_minute": self.quiet_start_utc_minute,
            "quiet_end_utc_minute": self.quiet_end_utc_minute,
            "owner_utc_offset_minutes": self.owner_utc_offset_minutes,
            "digest_enabled": self.digest_enabled,
            "revision": int_to_rev(self.revision),
            "updated_at": self.updated_at,
        }


def _notification_settings(row) -> NotificationSettings:
    if row is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return NotificationSettings(
        quiet_start_utc_minute=row.quiet_start_utc_minute,
        quiet_end_utc_minute=row.quiet_end_utc_minute,
        owner_utc_offset_minutes=row.owner_utc_offset_minutes,
        digest_enabled=row.digest_enabled,
        revision=row.revision,
        updated_at=format_time(row.updated_at),
    )


async def get_notifications(session: AsyncSession) -> NotificationSettings:
    row = (await session.execute(text("SELECT * FROM owner_settings WHERE singleton_id = 1"))).one_or_none()
    return _notification_settings(row)


async def set_notifications(
    session: AsyncSession,
    *,
    quiet_start_utc_minute: int | None,
    quiet_end_utc_minute: int | None,
    owner_utc_offset_minutes: int,
    digest_enabled: bool,
    expected_revision: int,
    actor_id: uuid.UUID,
) -> NotificationSettings:
    if (quiet_start_utc_minute is None) != (quiet_end_utc_minute is None):
        raise SwarmError(ErrorCode.validation_error)
    if quiet_start_utc_minute is not None and any(
        isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 1440
        for value in (quiet_start_utc_minute, quiet_end_utc_minute)
    ):
        raise SwarmError(ErrorCode.validation_error)
    if isinstance(owner_utc_offset_minutes, bool) or not isinstance(owner_utc_offset_minutes, int) or not -720 <= owner_utc_offset_minutes <= 840:
        raise SwarmError(ErrorCode.validation_error)
    if not isinstance(digest_enabled, bool) or isinstance(expected_revision, bool) or expected_revision < 1:
        raise SwarmError(ErrorCode.validation_error)

    current = (await session.execute(text("SELECT * FROM owner_settings WHERE singleton_id = 1 FOR UPDATE"))).one_or_none()
    before = _notification_settings(current)
    if before.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(before.revision))
    values = {
        "quiet_start_utc_minute": quiet_start_utc_minute,
        "quiet_end_utc_minute": quiet_end_utc_minute,
        "owner_utc_offset_minutes": owner_utc_offset_minutes,
        "digest_enabled": digest_enabled,
    }
    if all(getattr(before, key) == value for key, value in values.items()):
        return before
    row = (await session.execute(text("""
UPDATE owner_settings SET quiet_start_utc_minute = :quiet_start_utc_minute,
    quiet_end_utc_minute = :quiet_end_utc_minute, owner_utc_offset_minutes = :owner_utc_offset_minutes,
    digest_enabled = :digest_enabled, revision = revision + 1, updated_by = :actor_id,
    updated_at = transaction_timestamp()
WHERE singleton_id = 1 RETURNING *
"""), {**values, "actor_id": actor_id})).one()
    after = _notification_settings(row)
    await roy_audit.append_legacy(
        session,
        actor_id=actor_id,
        action="notifications.changed",
        entity_type="owner_settings",
        entity_id=_NOTIFICATION_ENTITY_ID,
        before=before.as_dict(),
        after=after.as_dict(),
        revision=after.revision,
    )
    return after
