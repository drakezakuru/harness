"""Сервис закрытого приёма, хранения и внутреннего чтения credentials."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.credentials import (
    require_harvested_secret_sink,
    require_internal_credential_reader,
    require_safe_live_check,
)
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.crypto import (
    CRYPTO_VERSION,
    CryptoConfigurationError,
    CryptoError,
    CryptoKeyRing,
    EncryptedSecret,
    SecretValue,
    constant_time_equal,
    decrypt_secret,
    encrypt_secret,
    fingerprint_secret,
    fingerprint_secret_request,
    rewrap_secret,
    validate_distinct_keys,
    validate_secret,
)
from swarmdeck.core.models.core import AgentRun
from swarmdeck.core.models.credentials import (
    CredentialAuditRow,
    CredentialCheckRow,
    CredentialIngestionReceiptRow,
    CredentialRow,
    SourceRow,
)
from swarmdeck.services import approvals
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.c18_credentials import CredentialKind, CredentialPurpose, CredentialRead
from swarmdeck.wire.enums import LeaseState, RunStatus
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard
from swarmdeck.wire.types import format_time, int_to_rev, rev_to_int

_PROVIDER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HEALTH_BY_CHECK = {
    "healthy": "healthy",
    "dead": "dead",
    "transient": "transient",
    "unsupported": "unverified",
}


@dataclass(frozen=True, slots=True)
class ClaimApproval:
    """Согласие владельца на claim, под которое принимается или читается секрет harvested-зоны.

    Проверяется и расходуется сервисом согласий (C05) в той же транзакции: непустой идентификатор — не согласие.
    """

    owner_id: uuid.UUID
    approval_id: uuid.UUID
    target: approvals.ActionTarget
    operation_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class CredentialReadContext:
    """Серверный контекст внутренней выдачи секрета, не принимаемый из agent JSON."""

    actor_id: str
    caller_kind: str
    source_id: uuid.UUID
    endpoint_policy_id: uuid.UUID
    credential_revision: int
    secret_version: int
    source_revision: int
    run_id: uuid.UUID | None = None
    run_epoch: int | None = None
    operation_id: uuid.UUID | None = None
    claim_approval: ClaimApproval | None = None
    owner_controlled: bool = False
    selected_owner_request: bool = False
    live_environment: bool = False


@dataclass(frozen=True, slots=True)
class ExpirationWarning:
    credential_id: uuid.UUID
    expires_at: datetime
    days_remaining: int


def _guard_error(violation: GuardViolation) -> SwarmError:
    return error_from_guard(violation)


def _validate_metadata(values: dict[str, Any]) -> None:
    try:
        assert_no_secrets(values)
    except GuardViolation as violation:
        raise _guard_error(violation) from None


def _validation_error(field: str, code: str = "invalid") -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def _require_actor(actor_id: str) -> None:
    if not isinstance(actor_id, str) or not actor_id or len(actor_id) > 128:
        raise _validation_error("actor_id")
    _validate_metadata({"actor_id": actor_id})


def _uuid(value: uuid.UUID | str, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise _validation_error(field) from None


def _revision(value: str | int) -> int:
    try:
        result = rev_to_int(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        raise _validation_error("expected_revision") from None
    if isinstance(result, bool) or not isinstance(result, int) or result < 0:
        raise _validation_error("expected_revision")
    return result


def _audit(
    session: AsyncSession,
    row: CredentialRow,
    *,
    actor_id: str,
    action: str,
    context_kind: str = "owner",
    purpose: str | None = None,
    source_id: uuid.UUID | None = None,
    source_revision: int | None = None,
    outcome: str = "success",
    run_id: uuid.UUID | None = None,
    operation_id: uuid.UUID | None = None,
) -> None:
    session.add(
        CredentialAuditRow(
            audit_id=uuid.uuid4(),
            credential_id=row.credential_id,
            source_id=source_id,
            actor_id=actor_id,
            context_kind=context_kind,
            action=action,
            purpose=purpose,
            outcome=outcome,
            credential_revision=row.revision,
            secret_version=row.secret_version,
            source_revision=source_revision,
            run_id=run_id,
            operation_id=operation_id,
            details={},
        )
    )


async def _credential(session: AsyncSession, credential_id: uuid.UUID) -> CredentialRow:
    row = await session.get(CredentialRow, credential_id)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


async def _refresh_credential(session: AsyncSession, credential_id: uuid.UUID) -> CredentialRow:
    return await session.scalar(
        select(CredentialRow)
        .where(CredentialRow.credential_id == credential_id)
        .execution_options(populate_existing=True)
    )


async def _stale_or_missing(
    session: AsyncSession, credential_id: uuid.UUID, expected_revision: int
) -> None:
    row = await session.get(CredentialRow, credential_id, populate_existing=True)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if row.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    raise SwarmError(ErrorCode.state_conflict)


def _credential_dto(row: CredentialRow, source_ids: list[uuid.UUID]) -> CredentialRead:
    return CredentialRead(
        credential_id=str(row.credential_id),
        revision=int_to_rev(row.revision),
        zone=row.zone,
        provider=row.provider,
        kind=row.kind,
        mask=row.mask,
        manual_enabled=row.manual_enabled,
        technical_health=row.health,
        expires_at=format_time(row.expires_at) if row.expires_at is not None else None,
        source_ids=[str(source_id) for source_id in source_ids],
        secret_version=int_to_rev(row.secret_version),
    )


async def get_credential(session: AsyncSession, credential_id: uuid.UUID | str) -> CredentialRead:
    try:
        target_id = _uuid(credential_id, "credential_id")
    except (ValueError, TypeError, AttributeError):
        raise SwarmError(ErrorCode.validation_error) from None
    row = await _credential(session, target_id)
    source_ids = list(
        await session.scalars(
            select(SourceRow.source_id)
            .where(SourceRow.credential_id == target_id)
            .order_by(SourceRow.source_id)
        )
    )
    return _credential_dto(row, source_ids)


async def list_credentials(session: AsyncSession, *, limit: int = 200) -> list[CredentialRead]:
    """Ключи владельца для панели: маски и состояние, без секретов; новые сверху."""
    rows = list(await session.scalars(select(CredentialRow).order_by(CredentialRow.created_at.desc(), CredentialRow.credential_id).limit(limit)))
    by_credential: dict[uuid.UUID, list[uuid.UUID]] = {row.credential_id: [] for row in rows}
    if rows:
        for source_id, credential_id in (
            await session.execute(
                select(SourceRow.source_id, SourceRow.credential_id)
                .where(SourceRow.credential_id.in_(by_credential))
                .order_by(SourceRow.source_id)
            )
        ).all():
            by_credential[credential_id].append(source_id)
    return [_credential_dto(row, by_credential[row.credential_id]) for row in rows]


_MASK_MIN_LENGTH = 16  # короткое значение маской раскрылось бы целиком


def _mask(value: SecretValue) -> str:
    text = value.reveal_bytes().decode("utf-8")
    return text[-4:] if len(text) >= _MASK_MIN_LENGTH else ""


async def _consume_claim_approval(session: AsyncSession, claim: ClaimApproval | None) -> None:
    if claim is None:
        raise SwarmError(ErrorCode.approval_required)
    if claim.target.action_kind is not ApprovalKind.claim:
        raise SwarmError(ErrorCode.forbidden)
    await approvals.consume(
        session,
        owner_id=claim.owner_id,
        approval_id=claim.approval_id,
        target=claim.target,
        operation_id=claim.operation_id,
    )


async def _require_live_run(session: AsyncSession, context: CredentialReadContext) -> None:
    """Секрет под task отдаётся только действующему run с правом на модели — защита в глубину поверх fencing вызывающего."""
    run = await session.get(AgentRun, context.run_id) if context.run_id is not None else None
    now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    if (
        run is None
        or run.lease_state != LeaseState.active.value
        or run.status != RunStatus.running.value
        or run.expires_at <= now
        or (context.run_epoch is not None and run.run_epoch != context.run_epoch)
        or not {"llm.free", "llm.paid"} & set(run.capabilities)
    ):
        raise SwarmError(ErrorCode.forbidden)


async def ingest_credential(
    session: AsyncSession,
    *,
    provider: str,
    kind: CredentialKind | str,
    label: str,
    secret: SecretValue | str | bytes,
    master_keys: CryptoKeyRing,
    hmac_key: bytes,
    actor_id: str,
    hmac_version: int = 1,
    zone: str = "owner",
    provenance: str | None = None,
    expires_at: datetime | None = None,
    trusted_claim_sink: bool = False,
    claim_approval: ClaimApproval | None = None,
    harvested_at: datetime | None = None,
    command_id: uuid.UUID | str | None = None,
    endpoint_policy_id: uuid.UUID | str | None = None,
    owner_authorized: bool = False,
) -> CredentialRead:
    """Принимает secret вне C0-команды, сохраняя только ciphertext и keyed fingerprint."""
    _require_actor(actor_id)
    if not isinstance(hmac_version, int) or isinstance(hmac_version, bool) or hmac_version < 1:
        raise _validation_error("hmac_version")
    if not isinstance(provider, str) or _PROVIDER.fullmatch(provider) is None:
        raise _validation_error("provider")
    try:
        credential_kind = CredentialKind(kind)
    except ValueError:
        raise _validation_error("kind") from None
    if not isinstance(label, str) or not label or label != label.strip() or len(label.encode()) > 128:
        raise _validation_error("label")
    if provenance is not None and (
        not isinstance(provenance, str) or len(provenance.encode()) > 2048
    ):
        raise _validation_error("provenance")
    _validate_metadata({"provider": provider, "label": label, "provenance": provenance or ""})
    if expires_at is not None and (expires_at.tzinfo is None or expires_at.utcoffset() is None):
        raise _validation_error("expires_at")
    zone_value = zone.value if hasattr(zone, "value") else zone
    if zone_value == "harvested":
        try:
            require_harvested_secret_sink(
                trusted_claim_sink=trusted_claim_sink,
                approval_id=str(claim_approval.approval_id) if claim_approval else None,
            )
        except GuardViolation as violation:
            raise _guard_error(violation) from None
        if claim_approval is not None or not (trusted_claim_sink and owner_authorized):
            await _consume_claim_approval(session, claim_approval)
        if harvested_at is None and trusted_claim_sink and owner_authorized:
            harvested_at = datetime.now(UTC)
        if harvested_at is None or harvested_at.tzinfo is None or harvested_at.utcoffset() is None:
            raise _validation_error("harvested_at")
    elif zone_value == "owner":
        if not owner_authorized:
            raise SwarmError(ErrorCode.forbidden)
    else:
        raise _validation_error("zone")
    try:
        value = secret if isinstance(secret, SecretValue) else SecretValue(secret)
    except ValueError:
        raise _validation_error("secret") from None
    try:
        if len(value) > 16 * 1024:
            raise SwarmError(ErrorCode.payload_too_large, field_errors=[FieldError(field="secret", code="too_long")])
        try:
            value = validate_secret(value)
        except ValueError:
            raise _validation_error("secret") from None
        try:
            current_key = master_keys.key_for(master_keys.current_version)
            validate_distinct_keys(current_key, hmac_key)
            marker = fingerprint_secret(value, hmac_key)
            command_uuid = _uuid(command_id, "command_id") if command_id is not None else None
            policy_uuid = (
                _uuid(endpoint_policy_id, "endpoint_policy_id")
                if endpoint_policy_id is not None
                else None
            )
            request_marker = fingerprint_secret_request(
                value,
                {
                    "provider": provider,
                    "kind": credential_kind.value,
                    "zone": zone_value,
                    "label": label,
                    "endpoint_policy_id": str(policy_uuid) if policy_uuid else None,
                    "expires_at": format_time(expires_at) if expires_at is not None else None,
                    "provenance": provenance,
                    "harvested_at": format_time(harvested_at) if harvested_at is not None else None,
                },
                hmac_key,
            )
            if command_uuid is not None:
                prior_receipt = await session.get(
                    CredentialIngestionReceiptRow, command_uuid
                )
                if prior_receipt is not None:
                    # чек, посчитанный прежним ключом, сравнить нельзя: безопасный отказ, а не повторный приём
                    if prior_receipt.hmac_version != hmac_version or not constant_time_equal(
                        prior_receipt.request_hmac, request_marker
                    ):
                        raise SwarmError(ErrorCode.idempotency_conflict)
                    return await get_credential(session, prior_receipt.credential_id)
            credential_id = uuid.uuid4()
            encrypted = encrypt_secret(
                value,
                credential_id,
                zone_value,
                1,
                key=current_key,
                key_version=master_keys.current_version,
            )
        except (CryptoConfigurationError, CryptoError):
            raise SwarmError(ErrorCode.dependency_unavailable) from None
        except ValueError:
            raise _validation_error("secret") from None
        values = {
            "credential_id": credential_id,
            "provider": provider,
            "zone": zone_value,
            "kind": credential_kind.value,
            "label": label,
            "endpoint_policy_id": policy_uuid,
            "mask": _mask(value),
            "secret_ciphertext": encrypted.ciphertext,
            "secret_nonce": encrypted.nonce,
            "crypto_version": encrypted.crypto_version,
            "key_version": encrypted.key_version,
            "secret_hmac": marker,
            "hmac_version": hmac_version,
            "secret_version": 1,
            "manual_enabled": False,
            "health": "unverified",
            "expires_at": expires_at,
            "provenance": provenance,
            "harvested_at": harvested_at,
            "revision": 1,
        }
        stmt = (
            pg_insert(CredentialRow)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[CredentialRow.zone, CredentialRow.secret_hmac],
                index_where=CredentialRow.secret_hmac.is_not(None),
            )
            .returning(CredentialRow.credential_id)
        )
        inserted_id = (await session.execute(stmt)).scalar_one_or_none()
        created_credential = inserted_id is not None
        if inserted_id is None:
            candidates = list(
                await session.scalars(
                    select(CredentialRow).where(
                        CredentialRow.zone == zone_value,
                        CredentialRow.secret_hmac.is_not(None),
                    )
                )
            )
            duplicate_id = None
            for candidate in candidates:
                if candidate.secret_hmac and constant_time_equal(candidate.secret_hmac, marker):
                    if candidate.provider != provider or candidate.kind != credential_kind.value:
                        raise SwarmError(ErrorCode.state_conflict)
                    duplicate_id = candidate.credential_id
                    break
            if duplicate_id is None:
                raise SwarmError(ErrorCode.dependency_unavailable)
            inserted_id = duplicate_id
        if command_uuid is not None:
            receipt_insert = (
                pg_insert(CredentialIngestionReceiptRow)
                .values(
                    command_id=command_uuid,
                    credential_id=inserted_id,
                    request_hmac=request_marker,
                    hmac_version=hmac_version,
                )
                .on_conflict_do_nothing(
                    index_elements=[CredentialIngestionReceiptRow.command_id]
                )
                .returning(CredentialIngestionReceiptRow.command_id)
            )
            stored_command = (await session.execute(receipt_insert)).scalar_one_or_none()
            if stored_command is None:
                prior_receipt = await session.get(
                    CredentialIngestionReceiptRow, command_uuid, populate_existing=True
                )
                if (
                    prior_receipt is None
                    or prior_receipt.hmac_version != hmac_version
                    or not constant_time_equal(prior_receipt.request_hmac, request_marker)
                ):
                    raise SwarmError(ErrorCode.idempotency_conflict)
                inserted_id = prior_receipt.credential_id
        row = await _credential(session, inserted_id)
        if created_credential:
            _audit(
                session,
                row,
                actor_id=actor_id,
                action="secret_ingested",
                context_kind="claim" if zone_value == "harvested" else "owner",
                purpose="claim" if zone_value == "harvested" else None,
            )
        return _credential_dto(row, [])
    finally:
        value.clear()


async def set_manual_enabled(
    session: AsyncSession,
    credential_id: uuid.UUID | str,
    enabled: bool,
    *,
    expected_revision: str | int,
    actor_id: str,
    owner_authorized: bool = False,
) -> CredentialRead:
    _require_actor(actor_id)
    if not owner_authorized:
        raise SwarmError(ErrorCode.forbidden)
    if not isinstance(enabled, bool):
        raise _validation_error("manual_enabled")
    target_id = _uuid(credential_id, "credential_id")
    expected = _revision(expected_revision)
    current = await _credential(session, target_id)
    if current.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    if enabled and current.secret_ciphertext is None:
        raise SwarmError(ErrorCode.state_conflict)
    if current.manual_enabled == enabled:
        return await get_credential(session, target_id)
    result = await session.execute(
        update(CredentialRow)
        .where(CredentialRow.credential_id == target_id, CredentialRow.revision == expected)
        .values(
            manual_enabled=enabled,
            revision=CredentialRow.revision + 1,
            updated_at=func.now(),
        )
        .returning(CredentialRow.revision)
    )
    if result.scalar_one_or_none() is None:
        await _stale_or_missing(session, target_id, expected)
    row = await _refresh_credential(session, target_id)
    _audit(session, row, actor_id=actor_id, action="manual_enabled" if enabled else "manual_disabled")
    return await get_credential(session, target_id)


async def record_check_result(
    session: AsyncSession,
    credential_id: uuid.UUID | str,
    availability: str,
    *,
    actor_id: str,
    purpose: CredentialPurpose | str = CredentialPurpose.credential_check,
    method: str = "liveness",
    source_id: uuid.UUID | str | None = None,
    operation_id: uuid.UUID | None = None,
    usage_id: uuid.UUID | None = None,
    expected_revision: str | int | None = None,
    owner_controlled: bool = False,
    selected_owner_request: bool = False,
    live_environment: bool = False,
) -> CredentialRead:
    _require_actor(actor_id)
    if availability not in _HEALTH_BY_CHECK or method not in {"liveness", "selected_verification"}:
        raise _validation_error("availability")
    try:
        purpose_value = CredentialPurpose(purpose).value
        target_id = _uuid(credential_id, "credential_id")
        source_uuid = uuid.UUID(str(source_id)) if source_id is not None else None
    except (ValueError, TypeError, AttributeError):
        raise _validation_error("purpose") from None
    row = await _credential(session, target_id)
    try:
        require_safe_live_check(
            zone=row.zone,
            owner_controlled=owner_controlled,
            selected_owner_request=selected_owner_request,
            live_environment=live_environment,
        )
    except GuardViolation as violation:
        raise _guard_error(violation) from None
    expected = row.revision if expected_revision is None else _revision(expected_revision)
    if row.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    source_revision: int | None = None
    if source_uuid is not None:
        source = await session.get(SourceRow, source_uuid)
        if source is None or source.credential_id != target_id:
            raise SwarmError(ErrorCode.not_found)
        source_revision = source.revision
    availability_value = availability
    next_health = _HEALTH_BY_CHECK[availability_value]
    result = await session.execute(
        update(CredentialRow)
        .where(CredentialRow.credential_id == target_id, CredentialRow.revision == expected)
        .values(health=next_health, revision=CredentialRow.revision + 1, updated_at=func.now())
        .returning(CredentialRow.revision)
    )
    if result.scalar_one_or_none() is None:
        await _stale_or_missing(session, target_id, expected)
    row = await _refresh_credential(session, target_id)
    session.add(
        CredentialCheckRow(
            check_id=uuid.uuid4(),
            credential_id=target_id,
            source_id=source_uuid,
            actor_id=actor_id,
            method=method,
            availability=availability_value,
            purpose=purpose_value,
            operation_id=operation_id,
            usage_id=usage_id,
        )
    )
    _audit(
        session,
        row,
        actor_id=actor_id,
        action="health_updated",
        purpose=purpose_value,
        source_id=source_uuid,
        source_revision=source_revision,
    )
    return await get_credential(session, target_id)


async def delete_credential_secret(
    session: AsyncSession,
    credential_id: uuid.UUID | str,
    *,
    expected_revision: str | int,
    actor_id: str,
    owner_authorized: bool = False,
) -> CredentialRead:
    _require_actor(actor_id)
    if not owner_authorized:
        raise SwarmError(ErrorCode.forbidden)
    target_id = _uuid(credential_id, "credential_id")
    expected = _revision(expected_revision)
    row = await _credential(session, target_id)
    if row.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    if row.secret_ciphertext is None:
        return await get_credential(session, target_id)
    result = await session.execute(
        update(CredentialRow)
        .where(CredentialRow.credential_id == target_id, CredentialRow.revision == expected)
        .values(
            secret_ciphertext=None,
            secret_nonce=None,
            crypto_version=None,
            key_version=None,
            secret_hmac=None,
            secret_version=CredentialRow.secret_version + 1,
            manual_enabled=False,
            revision=CredentialRow.revision + 1,
            updated_at=func.now(),
        )
        .returning(CredentialRow.revision)
    )
    if result.scalar_one_or_none() is None:
        await _stale_or_missing(session, target_id, expected)
    row = await _refresh_credential(session, target_id)
    _audit(session, row, actor_id=actor_id, action="secret_deleted")
    return await get_credential(session, target_id)


async def rewrap_credential_secret(
    session: AsyncSession,
    credential_id: uuid.UUID | str,
    *,
    expected_revision: str | int,
    actor_id: str,
    keys: CryptoKeyRing,
) -> CredentialRead:
    """Меняет только мастер-key envelope; secret version и ручное решение сохраняются."""
    _require_actor(actor_id)
    target_id = _uuid(credential_id, "credential_id")
    expected = _revision(expected_revision)
    row = await _credential(session, target_id)
    if row.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    if row.secret_ciphertext is None or row.secret_nonce is None or row.key_version is None:
        raise SwarmError(ErrorCode.state_conflict)
    encrypted = EncryptedSecret(
        ciphertext=row.secret_ciphertext,
        nonce=row.secret_nonce,
        key_version=row.key_version,
        crypto_version=row.crypto_version or "",
    )
    try:
        replacement = rewrap_secret(
            encrypted,
            row.credential_id,
            row.zone,
            row.secret_version,
            keys=keys,
            new_key_version=keys.current_version,
        )
    except CryptoError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None
    result = await session.execute(
        update(CredentialRow)
        .where(CredentialRow.credential_id == target_id, CredentialRow.revision == expected)
        .values(
            secret_ciphertext=replacement.ciphertext,
            secret_nonce=replacement.nonce,
            crypto_version=replacement.crypto_version,
            key_version=replacement.key_version,
            revision=CredentialRow.revision + 1,
            updated_at=func.now(),
        )
        .returning(CredentialRow.revision)
    )
    if result.scalar_one_or_none() is None:
        await _stale_or_missing(session, target_id, expected)
    row = await _refresh_credential(session, target_id)
    _audit(session, row, actor_id=actor_id, action="secret_rewrapped")
    return await get_credential(session, target_id)


async def read_secret_for_dispatch(
    session: AsyncSession,
    credential_id: uuid.UUID | str,
    purpose: CredentialPurpose | str,
    context: CredentialReadContext,
    *,
    keys: CryptoKeyRing,
) -> SecretValue:
    """Выдаёт plaintext только trusted внутреннему вызывающему с точными revision pins."""
    try:
        purpose_value = CredentialPurpose(purpose).value
        target_id = _uuid(credential_id, "credential_id")
        source_id = uuid.UUID(str(context.source_id))
        policy_id = uuid.UUID(str(context.endpoint_policy_id))
    except (ValueError, TypeError, AttributeError):
        raise SwarmError(ErrorCode.validation_error) from None
    try:
        require_internal_credential_reader(context.caller_kind)
        if purpose_value == CredentialPurpose.claim.value:
            require_harvested_secret_sink(
                trusted_claim_sink=context.caller_kind == "service",
                approval_id=str(context.claim_approval.approval_id) if context.claim_approval else None,
            )
    except GuardViolation as violation:
        raise _guard_error(violation) from None
    _require_actor(context.actor_id)
    if purpose_value == CredentialPurpose.claim.value:
        await _consume_claim_approval(session, context.claim_approval)  # согласия блокируются раньше ключей (C0)
    elif purpose_value == CredentialPurpose.task.value:
        await _require_live_run(session, context)
    row = await _credential(session, target_id)
    try:
        if purpose_value in {
            CredentialPurpose.credential_check.value,
            CredentialPurpose.verify.value,
        }:
            require_safe_live_check(
                zone=row.zone,
                owner_controlled=context.owner_controlled,
                selected_owner_request=context.selected_owner_request,
                live_environment=context.live_environment,
            )
    except GuardViolation as violation:
        raise _guard_error(violation) from None
    if purpose_value == CredentialPurpose.claim.value and row.zone != "harvested":
        raise SwarmError(ErrorCode.forbidden)
    source = await session.get(SourceRow, source_id)
    if source is None or source.credential_id != target_id:
        raise SwarmError(ErrorCode.not_found)
    if (
        row.revision != context.credential_revision
        or row.secret_version != context.secret_version
        or source.revision != context.source_revision
        or source.endpoint_policy_id != policy_id
    ):
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    if (
        not row.manual_enabled
        or (row.expires_at is not None and row.expires_at <= (await session.execute(select(func.clock_timestamp()))).scalar_one())  # срок мог истечь между выбором источника и выдачей
        or row.secret_ciphertext is None
        or row.secret_nonce is None
        or row.key_version is None
        or (row.health in {"dead", "exhausted"} and purpose_value != CredentialPurpose.credential_check.value)  # повторная проверка может вернуть ключ
    ):
        raise SwarmError(ErrorCode.forbidden)
    if purpose_value == CredentialPurpose.task.value and (
        context.caller_kind != "gateway"
        or context.run_id is None
        or row.health != "healthy"
        or not source.manual_enabled
        or source.health not in {"healthy", "transient"}  # transient: сбой был, пробу пропускает breaker
        or source.breaker not in {"closed", "half_open"}  # half_open — выигранная CAS-проба шлюза (GW-02)
    ):
        raise SwarmError(ErrorCode.forbidden)
    if purpose_value in {
        CredentialPurpose.credential_check.value,
        CredentialPurpose.verify.value,
        CredentialPurpose.task.value,
    } and not source.manual_enabled:
        raise SwarmError(ErrorCode.forbidden)
    if row.crypto_version != CRYPTO_VERSION:
        raise SwarmError(ErrorCode.dependency_unavailable)
    encrypted = EncryptedSecret(
        ciphertext=row.secret_ciphertext,
        nonce=row.secret_nonce,
        key_version=row.key_version,
        crypto_version=row.crypto_version,
    )
    try:
        plaintext = decrypt_secret(
            encrypted, row.credential_id, row.zone, row.secret_version, keys=keys
        )
    except CryptoError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None
    _audit(
        session,
        row,
        actor_id=context.actor_id,
        action="secret_read",
        context_kind=context.caller_kind,
        purpose=purpose_value,
        source_id=source.source_id,
        source_revision=source.revision,
        run_id=context.run_id,
        operation_id=context.operation_id,
    )
    return plaintext


async def read_secret_for_tool(
    session: AsyncSession,
    credential_id: uuid.UUID | str,
    *,
    keys: CryptoKeyRing,
    actor_id: str,
    run_id: uuid.UUID | None = None,
    operation_id: uuid.UUID | None = None,
    purpose: CredentialPurpose = CredentialPurpose.task,
) -> SecretValue:
    """Секрет инструмента реестра (без источника): те же проверки включения, срока, здоровья и расшифровки, аудит с source_id NULL."""
    target_id = _uuid(credential_id, "credential_id")
    _require_actor(actor_id)
    row = await _credential(session, target_id)
    if (
        not row.manual_enabled
        or (row.expires_at is not None and row.expires_at <= (await session.execute(select(func.clock_timestamp()))).scalar_one())
        or row.secret_ciphertext is None
        or row.secret_nonce is None
        or row.key_version is None
        or row.health in {"dead", "exhausted"}
    ):
        raise SwarmError(ErrorCode.forbidden)
    if row.crypto_version != CRYPTO_VERSION:
        raise SwarmError(ErrorCode.dependency_unavailable)
    encrypted = EncryptedSecret(
        ciphertext=row.secret_ciphertext, nonce=row.secret_nonce, key_version=row.key_version, crypto_version=row.crypto_version
    )
    try:
        plaintext = decrypt_secret(encrypted, row.credential_id, row.zone, row.secret_version, keys=keys)
    except CryptoError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None
    _audit(
        session, row, actor_id=actor_id, action="secret_read", context_kind="service", purpose=purpose.value,
        run_id=run_id, operation_id=operation_id,
    )
    return plaintext


async def expiration_warnings(
    session: AsyncSession, *, at: datetime | None = None
) -> list[ExpirationWarning]:
    """Рассчитывает 14/7/1-дневные предупреждения только по локальной metadata."""
    current = at or await session.scalar(select(func.now()))
    if current is None or current.tzinfo is None or current.utcoffset() is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    current = current.astimezone(UTC)
    rows = list(
        await session.scalars(
            select(CredentialRow).where(
                CredentialRow.expires_at.is_not(None),
                CredentialRow.expires_at > current,
                CredentialRow.expires_at <= current + timedelta(days=14),
            )
        )
    )
    result = []
    for row in rows:
        assert row.expires_at is not None
        days = (row.expires_at.astimezone(UTC).date() - current.date()).days
        if days in {1, 7, 14}:
            result.append(ExpirationWarning(row.credential_id, row.expires_at, days))
    return sorted(result, key=lambda warning: (warning.days_remaining, str(warning.credential_id)))


async def hmac_versions_in_use(session: AsyncSession) -> set[int]:
    """Версии ключа отпечатков, которыми посчитаны хранимые секреты (очищенные записи не считаются)."""
    return set(await session.scalars(select(CredentialRow.hmac_version).where(CredentialRow.secret_hmac.is_not(None)).distinct()))


def _decrypt_row(row: CredentialRow, master_keys: CryptoKeyRing) -> SecretValue:
    if row.crypto_version != CRYPTO_VERSION or row.secret_ciphertext is None or row.secret_nonce is None or row.key_version is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    encrypted = EncryptedSecret(
        ciphertext=row.secret_ciphertext, nonce=row.secret_nonce, key_version=row.key_version, crypto_version=row.crypto_version
    )
    try:
        return decrypt_secret(encrypted, row.credential_id, row.zone, row.secret_version, keys=master_keys)
    except CryptoError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None


async def rotate_hmac_fingerprints(
    session: AsyncSession, *, master_keys: CryptoKeyRing, new_hmac_key: bytes, new_version: int
) -> int:
    """Пересчитывает отпечатки ВСЕХ хранимых секретов новым HMAC-ключом (секрет расшифровывается мастер-ключом и сразу стирается)
    и записывает версию. Номер версии не служит признаком «уже сделано»: новый ключ под прежним номером тоже пересчитывается.
    Всё или ничего: любая ошибка расшифровки отменяет ротацию. Чеки идемпотентности не пересчитываются (секрета в них нет) —
    повтор старой команды получит `idempotency_conflict`, а не повторный приём. Служба на время ротации должна быть остановлена."""
    if not isinstance(new_version, int) or isinstance(new_version, bool) or new_version < 1:
        raise _validation_error("hmac_version")
    validate_distinct_keys(master_keys.key_for(master_keys.current_version), new_hmac_key)
    rows = list(
        await session.scalars(
            select(CredentialRow).where(CredentialRow.secret_hmac.is_not(None)).order_by(CredentialRow.credential_id).with_for_update()
        )
    )
    for row in rows:
        plaintext = _decrypt_row(row, master_keys)
        try:
            row.secret_hmac = fingerprint_secret(plaintext, new_hmac_key)
        finally:
            plaintext.clear()
        row.hmac_version = new_version
    await session.flush()
    return len(rows)


@dataclass(frozen=True, slots=True)
class FingerprintCheck:
    checked: int
    mismatched: int
    undecryptable: int


async def verify_hmac_fingerprints(
    session: AsyncSession, *, master_keys: CryptoKeyRing, hmac_key: bytes, limit: int = 200
) -> FingerprintCheck:
    """Самопроверка ключа отпечатков: секреты расшифровываются мастер-ключом в памяти (и сразу стираются), их отпечаток
    сверяется с сохранённым. Ловит подмену файла ключа без смены версии; в аудит чтений не пишется — это не выдача секрета."""
    rows = list(
        await session.scalars(
            select(CredentialRow).where(CredentialRow.secret_hmac.is_not(None)).order_by(CredentialRow.created_at.desc()).limit(limit)
        )
    )
    mismatched = undecryptable = 0
    for row in rows:
        try:
            plaintext = _decrypt_row(row, master_keys)
        except SwarmError:
            undecryptable += 1
            continue
        try:
            if row.secret_hmac is None or not constant_time_equal(fingerprint_secret(plaintext, hmac_key), row.secret_hmac):
                mismatched += 1
        finally:
            plaintext.clear()
    return FingerprintCheck(checked=len(rows), mismatched=mismatched, undecryptable=undecryptable)
