"""Авторизация вызовов H-API v1 для трёх клиентов: worker, CLI и панель.

Клиентский тип (``CallerKind``) — не личность: личность всё равно устанавливает
сервер (run-токен либо cookie-сессия владельца). Здесь фиксируется, какой
принципал и какая операция допустимы, и явно проверяются две реальные причины
отказа: истёкшая сессия/run и отсутствующий CSRF на изменяющем вызове.
Новый enum принципалов не создаётся — строковые значения сверены с
``services.commands.PrincipalKind`` контрактным тестом.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from swarmdeck.contracts.operations import MUTATIONS, Operation
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import parse_time

PRINCIPAL_OWNER = "owner"
PRINCIPAL_RUN = "run"
PRINCIPAL_SERVICE = "service"
PRINCIPAL_KIND_VALUES = frozenset({PRINCIPAL_OWNER, PRINCIPAL_RUN, PRINCIPAL_SERVICE})


class CallerKind(StrEnum):
    worker = "worker"
    cli = "cli"
    panel = "panel"


ALLOWED_PRINCIPALS: dict[CallerKind, frozenset[str]] = {
    CallerKind.worker: frozenset({PRINCIPAL_RUN}),
    CallerKind.cli: frozenset({PRINCIPAL_OWNER}),
    CallerKind.panel: frozenset({PRINCIPAL_OWNER}),
}

ALLOWED_OPERATIONS: dict[CallerKind, frozenset[Operation]] = {
    CallerKind.worker: frozenset(
        {
            Operation.task_read,
            Operation.events_subscribe,
            Operation.node_profile,
            Operation.worker_check,
            Operation.worker_clean,
        }
    ),
    CallerKind.cli: frozenset(Operation),
    CallerKind.panel: frozenset(
        {
            Operation.task_create,
            Operation.task_read,
            Operation.task_steer,
            Operation.task_pause,
            Operation.task_resume,
            Operation.task_replay,
            Operation.task_cancel,
            Operation.events_subscribe,
            Operation.node_profile,
        }
    ),
}

_OWNER_CALLERS = frozenset({CallerKind.cli, CallerKind.panel})


@runtime_checkable
class PrincipalView(Protocol):
    principal_kind: Any
    principal_id: Any
    owner_id: Any
    run_id: Any
    expires_at: Any


@dataclass(frozen=True)
class AuthorizationDecision:
    caller: CallerKind
    operation: Operation
    principal_id: str
    principal_kind: str
    mutation: bool


def principal_value(kind: Any) -> str:
    """StrEnum и строка дают одно значение; иное не допускается."""
    value = getattr(kind, "value", kind)
    return value if isinstance(value, str) else ""


def required_auth_scheme(caller: CallerKind) -> str:
    """worker → run-токен (Bearer); CLI/панель → cookie владельца + CSRF на мутациях."""
    if caller is CallerKind.worker:
        return "run_token"
    if caller in _OWNER_CALLERS:
        return "owner_session"
    raise SwarmError(ErrorCode.forbidden)


def can_call(caller: CallerKind, operation: Operation) -> bool:
    return operation in ALLOWED_OPERATIONS.get(caller, frozenset())


def _expiry(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = parse_time(value)
    else:
        raise SwarmError(ErrorCode.forbidden)
    if parsed.tzinfo is None:
        raise SwarmError(ErrorCode.forbidden)
    return parsed.astimezone(UTC)


def authorize(
    ctx: PrincipalView | None,
    *,
    caller: CallerKind,
    operation: Operation,
    csrf_valid: bool | None = None,
    target_run_id: str | uuid.UUID | None = None,
    target_owner_id: str | uuid.UUID | None = None,
    now: datetime | None = None,
) -> AuthorizationDecision:
    """Разрешить вызов или бросить ``SwarmError``. В решении нет секретов."""
    if not isinstance(caller, CallerKind) or not isinstance(operation, Operation):
        raise SwarmError(ErrorCode.forbidden)
    if ctx is None or not can_call(caller, operation):
        raise SwarmError(ErrorCode.forbidden if ctx is not None else ErrorCode.unauthenticated)

    principal_kind = principal_value(ctx.principal_kind)
    if principal_kind not in ALLOWED_PRINCIPALS[caller]:
        raise SwarmError(ErrorCode.forbidden)

    mutation = operation in MUTATIONS
    if mutation:
        if caller in _OWNER_CALLERS and csrf_valid is not True:
            raise SwarmError(ErrorCode.forbidden)
        if caller not in _OWNER_CALLERS and csrf_valid is False:
            raise SwarmError(ErrorCode.forbidden)

    expires_at = _expiry(ctx.expires_at)
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    if expires_at is not None and expires_at <= moment:
        raise SwarmError(
            ErrorCode.stale_run if caller is CallerKind.worker else ErrorCode.unauthenticated
        )

    if caller is CallerKind.worker:
        if ctx.run_id is None:
            raise SwarmError(ErrorCode.forbidden)
        if target_run_id is not None and str(target_run_id) != str(ctx.run_id):
            raise SwarmError(ErrorCode.stale_run)
    elif ctx.owner_id is None:
        raise SwarmError(ErrorCode.forbidden)
    elif target_owner_id is not None and str(target_owner_id) != str(ctx.owner_id):
        raise SwarmError(ErrorCode.forbidden)

    principal_id = getattr(ctx, "principal_id", None)
    if principal_id is None:
        raise SwarmError(ErrorCode.forbidden)
    return AuthorizationDecision(
        caller=caller,
        operation=operation,
        principal_id=str(principal_id),
        principal_kind=principal_kind,
        mutation=mutation,
    )


__all__ = [
    "ALLOWED_OPERATIONS",
    "ALLOWED_PRINCIPALS",
    "PRINCIPAL_KIND_VALUES",
    "AuthorizationDecision",
    "CallerKind",
    "PrincipalView",
    "authorize",
    "can_call",
    "principal_value",
    "required_auth_scheme",
]
