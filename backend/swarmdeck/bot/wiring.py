"""Подключение бота к API владельца внутри процесса: HTTP через ASGI, вход — обычная сессия владельца (без нового пути доверия)."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI

from swarmdeck.api.owner_login import COOKIE_NAME, CSRF_HEADER
from swarmdeck.services.owner_sessions import IssuedSession, OwnerSessions

CLIENT_KEY = "telegram-bot"
_RENEW_BEFORE = timedelta(minutes=2)


def callback_key(csrf_key: bytes) -> bytes:
    """Ключ подписи кнопок бота выводится из CSRF-ключа: отдельного секрета в окружении не нужно, а подпись кнопки не годится как CSRF."""
    return hashlib.blake2b(b"swarmdeck-bot-callback-v1", key=csrf_key, digest_size=32).digest()


class OwnerSessionAuth(httpx.Auth):
    """Обычная короткая сессия владельца: выдаётся при первом запросе, продлевается до истечения и после 401."""

    def __init__(self, sessions: OwnerSessions) -> None:
        self._sessions = sessions
        self._issued: IssuedSession | None = None

    async def _session(self) -> IssuedSession:
        if self._issued is None or self._issued.expires_at - datetime.now(UTC) < _RENEW_BEFORE:
            self._issued = await self._sessions.login_trusted(client_key=CLIENT_KEY, remember=False)
        return self._issued

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        for attempt in range(2):
            issued = await self._session()
            request.headers["Cookie"] = f"{COOKIE_NAME}={issued.token}"
            request.headers[CSRF_HEADER] = issued.csrf_token
            response = yield request
            if response.status_code != 401 or attempt == 1:
                return
            self._issued = None


def owner_client(app: FastAPI, sessions: OwnerSessions) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://swarmdeck.internal", auth=OwnerSessionAuth(sessions), timeout=30
    )
