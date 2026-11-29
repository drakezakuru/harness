"""Боевой канал служб (`/internal/*`): личность службы задаёт сокет, на котором принят запрос.

На каждую службу — свой Unix-сокет (`КАТАЛОГ/<служба>.sock`, права 0600: открыть его может только владелец каталога/root).
Заголовкам клиента личность не доверяется; всё, что вне `/internal/`, на этом канале не существует."""

from __future__ import annotations

import os
import socket
import uuid
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

SERVICE_KINDS = frozenset({"hostctl", "roy"})  # sandbox_actuator пока работает внутри процесса

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class ChannelServiceAuthenticator:
    def __init__(self, service_kind: str) -> None:
        self._context = AuthContext(
            principal_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"service:{service_kind}"),
            principal_kind=PrincipalKind.service, service_kind=service_kind,
        )

    async def authenticate(self, request: Request) -> AuthContext:
        return self._context


class _OwnerSurfaceClosed:
    async def authenticate(self, request: Request) -> AuthContext:
        raise SwarmError(ErrorCode.unauthenticated)


class InternalOnly:
    """ASGI-обёртка: вне `/internal/` пути нет (404), чтобы канал службы не открывал поверхность владельца и агентов."""

    def __init__(self, app: Any) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not scope["path"].startswith("/internal/"):
            await send({"type": "http.response.start", "status": 404, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"error":{"code":"not_found"}}'})
            return
        await self._app(scope, receive, send)


def build_service_app(sessionmaker: async_sessionmaker[AsyncSession], service_kind: str) -> InternalOnly:
    if service_kind not in SERVICE_KINDS:
        raise ValueError(f"неизвестная служба: {service_kind}")
    app: FastAPI = create_app(sessionmaker, _OwnerSurfaceClosed(), service_authenticator=ChannelServiceAuthenticator(service_kind))
    return InternalOnly(app)


def bind_unix_socket(path: Path) -> socket.socket:
    """Сокет создаётся сразу с правами 0600 (umask), старый файл сокета заменяется; обычный файл не трогаем."""
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if path.is_socket():
        path.unlink()
    elif path.exists():
        raise FileExistsError(f"{path} существует и не сокет")
    old = os.umask(0o177)
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path))
    finally:
        os.umask(old)
    sock.setblocking(False)
    return sock
