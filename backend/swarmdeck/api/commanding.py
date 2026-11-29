"""Общий путь команды через HTTP: тело → конверт C0 → квитанция C03 → ответ.

Принципал приходит из аутентификации, `target_scope` создаёт сервер; клиентского поля «вид команды» нет
(его задаёт маршрут). Отказ, сохранённый в квитанции, отдаётся тем же HTTP-кодом и телом ошибки, что и
при первом исполнении.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from swarmdeck.api.app import sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.db import transaction
from swarmdeck.services.commands import CommandSpec, Handler, Outcome, run_command
from swarmdeck.wire.c02_commands import canonical_create_payload
from swarmdeck.wire.c02_task import TaskSnapshot
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.envelope import (
    CommandEnvelope,
    CommandResult,
    ErrorBody,
    parse_command_envelope,
)
from swarmdeck.wire.errors import (
    HTTP_STATUS,
    ErrorCode,
    FieldError,
    SwarmError,
    error_from_validation,
)
from swarmdeck.wire.types import rev_to_int

MAX_BODY_BYTES = 256 * 1024  # Wire: обычная команда до 256 KiB, иначе 413


async def read_body(request: Request, limit: int = MAX_BODY_BYTES) -> bytes:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise SwarmError(ErrorCode.payload_too_large)
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise SwarmError(ErrorCode.payload_too_large)
        chunks.append(chunk)
    return b"".join(chunks)


async def read_envelope(request: Request) -> CommandEnvelope:
    return parse_command_envelope(await read_body(request))


def parse_payload[P: BaseModel](model: type[P], envelope: CommandEnvelope) -> P:
    try:
        return model.model_validate(envelope.payload)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _bad_revision(message_field: str = "expected_revision") -> SwarmError:
    return SwarmError(
        ErrorCode.validation_error, field_errors=[FieldError(field=message_field, code="revision_rule")]
    )


def require_revision(envelope: CommandEnvelope) -> str:
    """Для существующего изменяемого объекта revision обязательна."""
    if envelope.expected_revision is None:
        raise _bad_revision()
    return envelope.expected_revision


def require_create(envelope: CommandEnvelope) -> None:
    """Для создания `expected_revision` — null."""
    if envelope.expected_revision is not None:
        raise _bad_revision()


def task_outcome(snapshot: TaskSnapshot, *, result: Any | None = None) -> Outcome:
    return Outcome(
        entity_type="task",
        entity_id=uuid.UUID(snapshot.task_id),
        revision=rev_to_int(snapshot.revision),
        result=(result if result is not None else snapshot).model_dump(mode="json"),
    )


def command_response(result: CommandResult, ok_status: int) -> JSONResponse:
    if result.status is CommandStatus.rejected:
        assert result.error is not None
        body = ErrorBody(error=result.error)
        return JSONResponse(
            body.model_dump(mode="json"), status_code=HTTP_STATUS[ErrorCode(result.error.code)]
        )
    status = 202 if result.status is CommandStatus.accepted else ok_status
    return JSONResponse(result.model_dump(mode="json"), status_code=status)


async def execute(
    request: Request,
    *,
    auth: AuthContext,
    command_kind: str,
    target_scope: str,
    target_id: uuid.UUID | None,
    envelope: CommandEnvelope,
    payload: BaseModel,
    handler: Handler,
    ok_status: int = 200,
) -> JSONResponse:
    if command_kind.startswith("task.") and target_id is not None and auth.is_owner:
        from swarmdeck.services.tasks import require_owner
        async with transaction(sessionmaker_of(request)) as session:
            await require_owner(session, target_id, auth.owner_id)
    spec = CommandSpec(
        principal_id=auth.principal_id,
        principal_kind=auth.principal_kind,
        command_kind=command_kind,
        target_scope=target_scope,
        command_id=uuid.UUID(envelope.command_id),
        expected_revision=envelope.expected_revision,
        target_id=None if target_id is None else str(target_id),
        payload=(canonical_create_payload(payload.model_dump(mode="json"))
                 if command_kind == "task.create" else payload.model_dump(mode="json")),
        correlation_id=uuid.UUID(request.state.correlation_id),
    )
    result = await run_command(sessionmaker_of(request), spec, handler)
    return command_response(result, ok_status)
