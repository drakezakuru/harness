"""Аутентификаторы для тестов и локального стенда. В боевую конфигурацию не входят."""

from __future__ import annotations

import uuid

from fastapi import Request

from swarmdeck.api.auth import AuthContext
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError


class FixedOwnerAuthenticator:
    def __init__(self, owner_id: uuid.UUID) -> None:
        self._context = AuthContext(
            principal_id=owner_id, principal_kind=PrincipalKind.owner, owner_id=owner_id
        )

    async def authenticate(self, request: Request) -> AuthContext:
        return self._context


class FixedContextAuthenticator:
    def __init__(self, context: AuthContext) -> None:
        self._context = context

    async def authenticate(self, request: Request) -> AuthContext:
        return self._context


class DenyAllAuthenticator:
    async def authenticate(self, request: Request) -> AuthContext:
        raise SwarmError(ErrorCode.unauthenticated)


class FixedServiceAuthenticator:
    """Служба с заданной личностью (имя участника СТОП и т. п.) — только для тестов."""

    def __init__(self, service_kind: str) -> None:
        self._context = AuthContext(
            principal_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"service:{service_kind}"),
            principal_kind=PrincipalKind.service,
            service_kind=service_kind,
        )

    async def authenticate(self, request: Request) -> AuthContext:
        return self._context
