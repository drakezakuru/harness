"""Prospective durable chat commands. C04/C06 own dispatch and accounting.

A duplicate POST may materialize an already persisted reply, but never sends a
model request. Prepared/orphaned commands require observation, not replay.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import select

from dontdo.guards.secrets import find_in_text
from swarmdeck.core.db import transaction
from swarmdeck.core.models.conductor_commands import ConductorCommand
from swarmdeck.core.models.core import ExternalOperation
from swarmdeck.core.models.royal import ChatMessage, ConductorSettings
from swarmdeck.gateway import chat, pricing
from swarmdeck.services import chat_history, conductor, operations, paid_calls, readiness
from swarmdeck.services.conductor_prepared import CallUnknown, ConfigurationBlocked, PreparedBridge
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import decimal_to_money


def _hash(value: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _key(command_id: uuid.UUID) -> str:
    return f"conductor:{command_id}"


def _view(row: ConductorCommand, operation: ExternalOperation) -> dict[str, Any]:
    state = row.state
    if state == "dispatched" and operation.state == "unknown":
        state = "unknown"
    return {
        "session_id": str(row.session_id),
        "command_id": str(row.command_id), "operation_id": str(row.operation_id),
        "state": state, "operation_state": operation.state,
        "reason": row.reason or ("dispatch_requires_observation" if state == "dispatched" else None),
        "input_message_id": str(row.input_message_id), "result": row.result,
        "model": (row.source_snapshot or {}).get("model"),
        "retryable": False,
    }


async def get(session, owner: uuid.UUID, session_id: uuid.UUID, command_id: uuid.UUID) -> dict[str, Any]:
    await chat_history.require_session(session, owner, session_id)
    row = await session.get(ConductorCommand, (owner, command_id))
    if row is None or row.session_id != session_id:
        raise SwarmError(ErrorCode.not_found)
    operation = await session.get(ExternalOperation, row.operation_id)
    return _view(row, operation)


async def materialize(sm, owner, session_id, command_id):
    """Explicit DB-only recovery. Never creates a command or calls an adapter."""
    receipt: dict[str, uuid.UUID] = {}
    try:
        return await _materialize(sm, owner, session_id, command_id, receipt=receipt)
    except SwarmError as exc:
        if exc.code is ErrorCode.state_conflict and any(item.code == "archive_recovery_blocked" for item in exc.field_errors):
            raise
        if "operation_id" not in receipt:
            raise
        raise SwarmError(
            exc.code, retryable=False, operation_id=str(receipt["operation_id"]),
            field_errors=[FieldError(field="command_id", code="receipt_recovery_required")],
        ) from None
    except Exception:
        raise SwarmError(
            ErrorCode.dependency_unavailable, retryable=False,
            operation_id=str(receipt["operation_id"]) if "operation_id" in receipt else None,
            field_errors=[FieldError(field="command_id", code="receipt_recovery_required")],
        ) from None


async def _materialize(sm, owner, session_id, command_id, *, receipt=None):
    async with transaction(sm) as session:
        conversation = await chat_history.require_session(session, owner, session_id, lock=True)
        row = await session.get(ConductorCommand, (owner, command_id), with_for_update=True)
        if row is None or row.session_id != session_id:
            raise SwarmError(ErrorCode.not_found)
        if receipt is not None:
            receipt["operation_id"] = row.operation_id
        if row.state == "received":
            if conversation.archived_at is not None:
                raise SwarmError(
                    ErrorCode.state_conflict, retryable=False, operation_id=str(row.operation_id),
                    field_errors=[FieldError(field="command_id", code="archive_recovery_blocked")],
                )
            row.result = await conductor.record_reply(
                session, owner, session_id, row.raw_reply, confirm_mode=row.confirm_mode,
            )
            row.state = "succeeded"
        await session.flush()
        return await get(session, owner, session_id, command_id)


async def execute(
    sm, adapter: PreparedBridge | None, *, owner: uuid.UUID, session_id: uuid.UUID,
    command_id: uuid.UUID, text: str, confirm_mode: str = "always",
) -> dict[str, Any]:
    receipt: dict[str, uuid.UUID] = {}
    try:
        return await _execute(
            sm, adapter, owner=owner, session_id=session_id, command_id=command_id,
            text=text, confirm_mode=confirm_mode, receipt=receipt,
        )
    except SwarmError as exc:
        if exc.code is ErrorCode.state_conflict and any(item.code == "archive_recovery_blocked" for item in exc.field_errors):
            raise
        if "operation_id" not in receipt:
            raise
        raise SwarmError(
            exc.code, retryable=False, operation_id=str(receipt["operation_id"]),
            field_errors=[FieldError(field="command_id", code="receipt_recovery_required")],
        ) from None
    except Exception:
        # A failed commit acknowledgement is not a retry permission. The ID is
        # allocated before commit, so even a temporarily unreadable DB leaves
        # the caller a stable command/operation lookup reference. GET may return
        # not_found if the intent commit did not happen; no success is inferred.
        raise SwarmError(
            ErrorCode.dependency_unavailable, retryable=False,
            operation_id=str(receipt["operation_id"]) if "operation_id" in receipt else None,
            field_errors=[FieldError(field="command_id", code="receipt_recovery_required")],
        ) from None


async def _execute(
    sm, adapter: PreparedBridge | None, *, owner: uuid.UUID, session_id: uuid.UUID,
    command_id: uuid.UUID, text: str, confirm_mode: str,
    receipt: dict[str, uuid.UUID],
) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip() or len(text) > 8000 or find_in_text(text):
        raise SwarmError(ErrorCode.validation_error)
    if confirm_mode not in {"always", "smart", "never"}:
        raise SwarmError(ErrorCode.validation_error)
    digest = _hash({"session_id": str(session_id), "text": text, "confirm_mode": confirm_mode})
    # This entire transaction commits before source resolution or provider I/O.
    async with transaction(sm) as session:
        conversation = await chat_history.require_session(session, owner, session_id, lock=True)
        existing = await session.get(ConductorCommand, (owner, command_id))
        if existing is not None:
            if existing.payload_hash != digest or existing.session_id != session_id:
                raise SwarmError(ErrorCode.idempotency_conflict)
            receipt["operation_id"] = existing.operation_id
            created = False
        else:
            if conversation.archived_at is not None:
                raise SwarmError(ErrorCode.state_conflict)
            prepared = await operations.prepare(
                session, kind=OperationKind.llm, safety=OperationSafety.nonrepeatable,
                workflow_scope=f"conductor:{owner}", logical_action_key=_key(command_id), arguments_hash=digest,
            )
            if not prepared.created:
                # Concurrent same owner/ID on another session conflicts through C04's unique key/hash.
                raise SwarmError(ErrorCode.idempotency_conflict)
            receipt["operation_id"] = prepared.operation.operation_id
            history = (await session.scalars(select(ChatMessage).where(ChatMessage.session_id == session_id)
                       .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc()).limit(conductor.HISTORY_LIMIT))).all()[::-1]
            messages = [{"role": "system", "content": conductor.SYSTEM_PROMPT}]
            messages += [{"role": "user" if m.author == "owner" else "assistant", "content": m.content}
                         for m in history if m.author != "system"]
            messages.append({"role": "user", "content": text.strip()})
            if any(find_in_text(message["content"]) for message in messages):
                raise SwarmError(ErrorCode.validation_error)
            input_id = uuid.uuid4()
            session.add(ChatMessage(id=input_id, session_id=session_id, author="owner", content=text.strip()))
            await chat_history.autotitle(session, session_id, text)
            await session.flush()
            session.add(ConductorCommand(
                owner_id=owner, command_id=command_id, session_id=session_id, payload_hash=digest,
                input_message_id=input_id, operation_id=prepared.operation.operation_id,
                attempt_id=prepared.attempt.attempt_id, confirm_mode=confirm_mode, messages=messages, state="prepared",
            ))
            created = True
    if not created:
        return await _materialize(sm, owner, session_id, command_id)

    target = None
    try:
        async with transaction(sm) as session:
            row = await session.get(ConductorCommand, (owner, command_id), with_for_update=True)
            if adapter is None:
                raise ConfigurationBlocked("adapter_unavailable")
            settings = await session.get(ConductorSettings, 1)
            target = await adapter.prepare(session, settings.model if settings else None, row.messages)
            bound = pricing.upper_bound_usd(target.spec, input_bytes=len(chat.encode(target.body)), max_output_tokens=target.spec.default_max_output)
            admission = await paid_calls.admit(
                session, kind=OperationKind.llm, safety=OperationSafety.nonrepeatable,
                workflow_scope=f"conductor:{owner}", logical_action_key=_key(command_id), arguments_hash=digest,
                upper_bound_usd=bound, source_revision=target.source.revision, price_revision=target.source.price_revision,
                paid=True, price_known=bound is not None,
            )
            admission.attempt.source_id = target.source.source_id
            await session.flush()
            await paid_calls.dispatch(
                session, row.attempt_id, expected_revision=admission.operation.revision,
                paid=True, authority_check=readiness.require_ready,
            )
            row.source_snapshot = target.snapshot()
            row.state = "dispatched"
            operation_id, attempt_id = row.operation_id, row.attempt_id
    except (ConfigurationBlocked, SwarmError) as exc:
        reason = exc.reason if isinstance(exc, ConfigurationBlocked) else exc.code.value
        async with transaction(sm) as session:
            row = await session.get(ConductorCommand, (owner, command_id), with_for_update=True)
            if row.state == "prepared":
                row.state, row.reason = "configuration_blocked", reason
            await session.flush()
            return await get(session, owner, session_id, command_id)
    # Uncertain dispatch commit errors escape: no provider I/O; committed intent remains.

    def usage(outcome, sent, report=None, cost=None):
        return paid_calls.usage_draft(
            operation_id=operation_id, service="conductor", model=target.spec.upstream_model,
            source_id=target.source.source_id, source_revision=target.source.revision,
            credential_id=target.source.credential.credential_id,
            price_revision=target.source.price_revision, outcome=outcome, sent=sent, paid=True,
            cost_usd=decimal_to_money(cost) if cost is not None else None,
            cost_basis="tariff_calculated" if cost is not None else "unknown",
            tokens_in=report.tokens_in if report else None, tokens_out=report.tokens_out if report else None,
        )

    async def unknown(reason):
        async with transaction(sm) as session:
            await paid_calls.settle_unknown(
                session, attempt_id, reason=reason, usage=usage("unknown", "unknown"), event_key=f"final:{attempt_id}",
            )
            row = await session.get(ConductorCommand, (owner, command_id), with_for_update=True)
            row.state, row.reason = "unknown", reason

    try:
        received = await adapter.send(target, operation_id)
    except BaseException as exc:
        reason = exc.reason if isinstance(exc, CallUnknown) else "dispatch_outcome_unknown"
        # Persist independently of caller cancellation. A DB failure leaves a durable dispatched intent.
        task = asyncio.create_task(unknown(reason))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            raise
        async with transaction(sm) as session:
            return await get(session, owner, session_id, command_id)

    cost = pricing.actual_cost_usd(target.spec, received.usage.tokens_in, received.usage.tokens_out)
    if cost is None:
        await unknown("usage_cost_unknown")
        async with transaction(sm) as session:
            return await get(session, owner, session_id, command_id)
    # Successful accounting and the recoverable provider text commit together, before exposure.
    async with transaction(sm) as session:
        await paid_calls.settle_success(
            session, attempt_id, usage=usage("success", "yes", received.usage, cost), event_key=f"final:{attempt_id}",
        )
        row = await session.get(ConductorCommand, (owner, command_id), with_for_update=True)
        row.raw_reply, row.state = received.text, "received"
    return await _materialize(sm, owner, session_id, command_id)
