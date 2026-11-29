"""C0: команда, результат команды, HTTP-тело ошибки."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError, model_validator

from swarmdeck.wire.canonical import strict_json_loads
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.errors import ErrorCode, ErrorDTO, SwarmError, error_from_validation
from swarmdeck.wire.types import ID, Revision

SCHEMA_VERSION = "0.2"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EntityRef(_Strict):
    type: str
    id: ID


class CommandEnvelope(_Strict):
    """`{schema_version, command_id, expected_revision, payload}`; вид команды задаёт route."""

    schema_version: Literal["0.2"]
    command_id: ID
    expected_revision: Revision | None
    payload: dict[str, Any]


class CommandResult(_Strict):
    schema_version: Literal["0.2"] = SCHEMA_VERSION
    command_id: ID
    status: CommandStatus
    entity_ref: EntityRef | None = None
    revision: Revision | None = None
    operation_id: ID | None = None
    event_id: ID | None = None
    replayed: StrictBool = False
    result: dict[str, Any] | None = None
    error: ErrorDTO | None = None

    @model_validator(mode="after")
    def _error_iff_rejected(self) -> CommandResult:
        if (self.status is CommandStatus.rejected) != (self.error is not None):
            raise ValueError("error обязателен для rejected и запрещён иначе")
        return self


class ErrorBody(_Strict):
    schema_version: Literal["0.2"] = SCHEMA_VERSION
    error: ErrorDTO


def parse_command_envelope(raw: bytes | str | dict[str, Any]) -> CommandEnvelope:
    """Строгий разбор команды: повтор ключа/NaN → validation_error, чужая версия → unsupported_schema."""
    try:
        data = strict_json_loads(raw) if isinstance(raw, (bytes, str)) else raw
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if not isinstance(data, dict):
        raise SwarmError(ErrorCode.validation_error)
    if data.get("schema_version") != SCHEMA_VERSION:
        raise SwarmError(ErrorCode.unsupported_schema)
    try:
        return CommandEnvelope.model_validate(data)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
