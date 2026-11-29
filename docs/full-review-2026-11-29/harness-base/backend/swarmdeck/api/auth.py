"""Контекст аутентификации (C0 `AuthContext`): строится только сервером, не телом и не заголовком клиента."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.services import leases
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import parse_time, rev_to_int


@dataclass(frozen=True)
class AuthContext:
    principal_id: uuid.UUID
    principal_kind: PrincipalKind
    service_kind: str | None = None
    owner_id: uuid.UUID | None = None
    task_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    run_epoch: int | None = None
    leader_epoch: int | None = None
    stop_epoch: int = 0
    restore_epoch: int = 0
    policy_revision: int = 1
    capability_refs: tuple[str, ...] = ()
    expires_at: datetime | None = None

    @property
    def is_owner(self) -> bool:
        return self.principal_kind is PrincipalKind.owner and self.owner_id is not None


class Authenticator(Protocol):
    """Достоверно устанавливает принципала или поднимает `SwarmError(unauthenticated)`.

    Боевые реализации (Telegram + пароль для владельца, run token для агента) приходят вместе
    с панелью/gateway; роль-строка или заголовок клиента контекст не создают.
    """

    async def authenticate(self, request: Request) -> AuthContext: ...


MAX_TOKEN_LENGTH = 512


def bearer_token(request: Request) -> str:
    """`Authorization: Bearer <token>`; иное — unauthenticated (токен никогда не берётся из URL/тела)."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    token = value.strip()
    if scheme.lower() != "bearer" or not token or len(token) > MAX_TOKEN_LENGTH:
        raise SwarmError(ErrorCode.unauthenticated)
    return token


class RunTokenAuthenticator:
    """Поверхность агента: run-токен → принципал `run`. Просроченный/чужой/остановленный run — stale_run."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], *, require_active: bool = True
    ) -> None:
        self._sessionmaker = sessionmaker
        self._require_active = require_active

    async def authenticate(self, request: Request) -> AuthContext:
        token = bearer_token(request)
        if not self._require_active:
            # только личность: команды агента ещё раз проверяются сервисом, а повтор получает квитанцию
            async with transaction(self._sessionmaker) as session:
                run_id, task_id = await leases.identify_token(session, token)
            return AuthContext(
                principal_id=run_id,
                principal_kind=PrincipalKind.run,
                task_id=task_id,
                run_id=run_id,
            )
        async with transaction(self._sessionmaker) as session:
            run = await leases.authenticate_token(session, token)
        run_id = uuid.UUID(run.run_id)
        return AuthContext(
            principal_id=run_id,
            principal_kind=PrincipalKind.run,
            task_id=uuid.UUID(run.task_id),
            run_id=run_id,
            run_epoch=rev_to_int(run.run_epoch),
            leader_epoch=rev_to_int(run.leader_epoch),
            stop_epoch=rev_to_int(run.stop_epoch),
            restore_epoch=rev_to_int(run.restore_epoch),
            capability_refs=tuple(run.capabilities),
            expires_at=parse_time(run.lease_expires_at),
        )


class DenyAllServiceAuthenticator:
    """Служебная поверхность закрыта, пока не подключена peer-аутентификация (заголовки клиента не доверяются)."""

    async def authenticate(self, request: Request) -> AuthContext:
        raise SwarmError(ErrorCode.unauthenticated)
