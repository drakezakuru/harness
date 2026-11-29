"""Аутентификатор владельца по cookie-сессии; изменяющие запросы требуют CSRF-заголовок."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from fastapi import Request

from swarmdeck.api.auth import AuthContext
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.wire.errors import ErrorCode, SwarmError

COOKIE_NAME = "swarm_session"
CSRF_HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def session_token(request: Request) -> str:
    token = request.cookies.get(COOKIE_NAME)
    if not token or len(token) > 128:
        raise SwarmError(ErrorCode.unauthenticated)
    return token


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def client_key(request: Request) -> str:
    """Ключ клиента для блокировки перебора. По умолчанию — адрес соединения; `X-Forwarded-For` учитывается только от доверенных
    прокси (`SWARMDECK_TRUSTED_PROXIES`): иначе любой мог бы подделать адрес, а за обратным прокси все клиенты делили бы один ключ
    (любой сканер сети блокировал бы вход владельца)."""
    peer = request.client.host if request.client else "unknown"
    trusted = getattr(request.app.state, "trusted_proxies", frozenset())
    if peer not in trusted:
        return peer
    hops = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    for hop in reversed(hops):  # справа налево: первый недоверенный адрес — клиент (его дописал ближайший доверенный прокси)
        if hop not in trusted:
            return hop if _is_ip(hop) else peer
    return peer


def same_origin(request: Request) -> bool:
    """Изменяющий запрос из браузера с чужого источника отклоняется (дополнительно к CSRF-токену). Нет заголовка Origin — не
    браузерный клиент (бот, скрипт): решает CSRF-токен."""
    origin = request.headers.get("origin")
    if origin is None:
        return True
    return origin != "null" and urlsplit(origin).netloc == request.headers.get("host", "")


class CookieSessionAuthenticator:
    def __init__(self, sessions: OwnerSessions) -> None:
        self._sessions = sessions

    async def authenticate(self, request: Request) -> AuthContext:
        token = session_token(request)
        owner_id = (await self._sessions.authenticate(token)).owner_id
        if request.method not in SAFE_METHODS and (
            not same_origin(request) or not self._sessions.csrf_valid(token, request.headers.get(CSRF_HEADER))
        ):
            raise SwarmError(ErrorCode.forbidden)
        return AuthContext(principal_id=owner_id, principal_kind=PrincipalKind.owner, owner_id=owner_id)
