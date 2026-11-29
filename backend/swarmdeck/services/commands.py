"""C03: квитанции команд — идемпотентность, повтор, конфликт hash, сохранённые отказы.

Одна транзакция вызывающего: квитанция → обработчик (в savepoint) → ответ в ту же квитанцию.
Обработчик с побочным эффектом откатывается вместе с транзакцией; детерминированный отказ
фиксируется как `rejected` без эффектов. Сеть под этой транзакцией не используется.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import CommandReceipt, OwnerCommandRegistry
from swarmdeck.wire.c02_commands import canonical_create_payload
from swarmdeck.wire.canonical import command_hash
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.envelope import CommandResult, EntityRef
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard
from swarmdeck.wire.types import int_to_rev

RECEIPT_TTL_DAYS = 30

# Хранятся детерминированные отказы: повтор того же command_id вернёт тот же ответ.
# Всё, что зависит от времени/прав/состояния среды (423/429/503, forbidden, approval, operation_unknown),
# не хранится: после устранения причины тот же command_id должен сработать.
STORED_REJECTIONS = frozenset(
    {
        ErrorCode.stale_revision,
        ErrorCode.stale_run,
        ErrorCode.state_conflict,
        ErrorCode.not_found,
        ErrorCode.validation_error,
        ErrorCode.unsupported_feature,
        ErrorCode.payload_too_large,
    }
)


class PrincipalKind(StrEnum):
    owner = "owner"
    run = "run"
    service = "service"


@dataclass(frozen=True)
class CommandSpec:
    """Команда после аутентификации: principal и target_scope задаёт сервер, не клиент."""

    principal_id: uuid.UUID
    principal_kind: PrincipalKind
    command_kind: str
    target_scope: str
    command_id: uuid.UUID
    expected_revision: str | None
    target_id: str | None
    payload: dict[str, Any]
    pinned: bool = False
    correlation_id: uuid.UUID | None = None  # попадёт в Error сохранённого отказа

    def request_hash(self) -> str:
        return command_hash(
            command_kind=self.command_kind,
            target_id=self.target_id,
            expected_revision=self.expected_revision,
            payload=canonical_create_payload(self.payload) if self.command_kind == "task.create" else self.payload,
        )


@dataclass(frozen=True)
class Outcome:
    """Результат обработчика. `accepted` — намерение принято устойчиво, завершит воркер."""

    status: CommandStatus = CommandStatus.completed
    entity_type: str | None = None
    entity_id: uuid.UUID | None = None
    revision: int | None = None
    operation_id: uuid.UUID | None = None
    event_id: uuid.UUID | None = None
    result: dict[str, Any] | None = None


Handler = Callable[[AsyncSession], Awaitable[Outcome]]


def _pk_filter(spec: CommandSpec) -> list[Any]:
    return [
        CommandReceipt.principal_id == spec.principal_id,
        CommandReceipt.command_kind == spec.command_kind,
        CommandReceipt.target_scope == spec.target_scope,
        CommandReceipt.command_id == spec.command_id,
    ]


async def _register_owner_command(session: AsyncSession, spec: CommandSpec) -> None:
    """Один owner command ID — один kind/scope: повтор для другой команды запрещён."""
    inserted = (
        await session.execute(
            pg_insert(OwnerCommandRegistry)
            .values(
                principal_id=spec.principal_id,
                command_id=spec.command_id,
                command_kind=spec.command_kind,
                target_scope=spec.target_scope,
            )
            .on_conflict_do_nothing()
            .returning(OwnerCommandRegistry.command_id)
        )
    ).first()
    if inserted is not None:
        return
    row = (
        await session.execute(
            select(OwnerCommandRegistry.command_kind, OwnerCommandRegistry.target_scope).where(
                OwnerCommandRegistry.principal_id == spec.principal_id,
                OwnerCommandRegistry.command_id == spec.command_id,
            )
        )
    ).one()
    if (row.command_kind, row.target_scope) != (spec.command_kind, spec.target_scope):
        raise SwarmError(ErrorCode.idempotency_conflict)


async def _claim(session: AsyncSession, spec: CommandSpec, request_hash: str) -> bool:
    stmt = (
        pg_insert(CommandReceipt)
        .values(
            principal_id=spec.principal_id,
            command_kind=spec.command_kind,
            target_scope=spec.target_scope,
            command_id=spec.command_id,
            request_hash=request_hash,
            state=CommandStatus.accepted.value,
            pinned=spec.pinned,
            expires_at=func.now() + func.make_interval(0, 0, 0, RECEIPT_TTL_DAYS),
        )
        .on_conflict_do_nothing(
            index_elements=[
                CommandReceipt.principal_id,
                CommandReceipt.command_kind,
                CommandReceipt.target_scope,
                CommandReceipt.command_id,
            ]
        )
        .returning(CommandReceipt.command_id)
    )
    return (await session.execute(stmt)).first() is not None


async def _replay(session: AsyncSession, spec: CommandSpec, request_hash: str) -> CommandResult:
    row = (await session.execute(select(CommandReceipt).where(*_pk_filter(spec)))).scalar_one()
    if row.request_hash != request_hash:
        raise SwarmError(ErrorCode.idempotency_conflict)
    if row.response is None:
        # полный ответ уничтожен ретеншном: ссылаемся на сохранённую операцию, не отправляем заново
        raise SwarmError(
            ErrorCode.state_conflict,
            operation_id=str(row.operation_id) if row.operation_id else None,
        )
    return CommandResult.model_validate({**row.response, "replayed": True})


def _entity_ref(outcome: Outcome) -> EntityRef | None:
    if outcome.entity_type is None or outcome.entity_id is None:
        return None
    return EntityRef(type=outcome.entity_type, id=str(outcome.entity_id))


async def execute(session: AsyncSession, spec: CommandSpec, handler: Handler) -> CommandResult:
    """Выполняет команду в транзакции `session` (commit — за вызывающим)."""
    request_hash = spec.request_hash()
    if spec.principal_kind is PrincipalKind.owner:
        await _register_owner_command(session, spec)
    if not await _claim(session, spec, request_hash):
        return await _replay(session, spec, request_hash)

    command_id = str(spec.command_id)
    try:
        async with session.begin_nested():
            outcome = await handler(session)
    except SwarmError as err:
        if err.code not in STORED_REJECTIONS:
            raise
        result = CommandResult(
            command_id=command_id,
            status=CommandStatus.rejected,
            revision=err.current_revision,
            operation_id=err.operation_id,
            error=err.to_dto(str(spec.correlation_id or uuid.uuid4())),
        )
        entity_type: str | None = None
        entity_id: uuid.UUID | None = None
        operation_id: uuid.UUID | None = (
            uuid.UUID(err.operation_id) if err.operation_id else None
        )
    else:
        if outcome.status is CommandStatus.rejected:
            raise ValueError("обработчик не возвращает rejected: он поднимает SwarmError")
        result = CommandResult(
            command_id=command_id,
            status=outcome.status,
            entity_ref=_entity_ref(outcome),
            revision=int_to_rev(outcome.revision) if outcome.revision is not None else None,
            operation_id=str(outcome.operation_id) if outcome.operation_id else None,
            event_id=str(outcome.event_id) if outcome.event_id else None,
            result=outcome.result,
        )
        entity_type, entity_id, operation_id = (
            outcome.entity_type, outcome.entity_id, outcome.operation_id,
        )

    payload = result.model_dump(mode="json")
    try:
        assert_no_secrets(payload, rule="B7")
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation
    await session.execute(
        update(CommandReceipt)
        .where(*_pk_filter(spec))
        .values(
            state=result.status.value,
            response=payload,
            entity_type=entity_type,
            entity_id=entity_id,
            operation_id=operation_id,
            updated_at=func.now(),
        )
    )
    return result


async def run_command(
    sessionmaker: async_sessionmaker[AsyncSession], spec: CommandSpec, handler: Handler
) -> CommandResult:
    """То же, что `execute`, в собственной транзакции (commit при успехе или сохранённом отказе)."""
    async with transaction(sessionmaker) as session:
        return await execute(session, spec, handler)


async def lookup_command(
    session: AsyncSession,
    *,
    principal_id: uuid.UUID,
    command_kind: str,
    target_scope: str,
    command_id: uuid.UUID,
) -> CommandResult | None:
    """Квитанция в области принципала; чужая и отсутствующая неразличимы (оба → None)."""
    row = (
        await session.execute(
            select(CommandReceipt.response).where(
                CommandReceipt.principal_id == principal_id,
                CommandReceipt.command_kind == command_kind,
                CommandReceipt.target_scope == target_scope,
                CommandReceipt.command_id == command_id,
            )
        )
    ).first()
    if row is None or row.response is None:
        return None
    return CommandResult.model_validate(row.response)


async def lookup_owner_command(
    session: AsyncSession, *, principal_id: uuid.UUID, command_id: uuid.UUID
) -> CommandResult | None:
    """`GET /api/commands/{id}` владельца: kind и scope берём из реестра owner-команд."""
    reg = (
        await session.execute(
            select(OwnerCommandRegistry.command_kind, OwnerCommandRegistry.target_scope).where(
                OwnerCommandRegistry.principal_id == principal_id,
                OwnerCommandRegistry.command_id == command_id,
            )
        )
    ).first()
    if reg is None:
        return None
    return await lookup_command(
        session,
        principal_id=principal_id,
        command_kind=reg.command_kind,
        target_scope=reg.target_scope,
        command_id=command_id,
    )
