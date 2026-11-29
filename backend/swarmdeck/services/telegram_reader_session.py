"""Читатель Telegram через tg-gateway (один владелец сессии на весь хост).

До 06.11.2026 этот модуль сам открывал `reader.session` Telethon-клиентом.
Вместе с парсером каналов и `tg-checks` получалось три клиента с одним
auth-ключом, и Telegram отвечал `wrong session ID`. Теперь сессию держит
только `tg-gateway.service`, а здесь — тонкий клиент к его Unix-сокету.

Контракт прежний: `read` возвращает `ReadBatch`, `discover` — список чатов,
`join` вступает в канал. Ошибки маппятся в те же исключения `collectors`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from swarmdeck.config import ConfigError
from swarmdeck.services import collectors
from swarmdeck.services.telegram_ingestion import ReadBatch, ReadMessage
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger(__name__)

DEFAULT_SOCKET = "/run/swarmdeck/tg-gateway.sock"
STREAM_LIMIT = 8 * 1024 * 1024
SESSION_NAME = "reader"


class GatewayError(RuntimeError):
    def __init__(self, kind: str, message: str = "", seconds: int = 0) -> None:
        super().__init__(f"{kind}: {message}" if message else kind)
        self.kind = kind
        self.seconds = int(seconds or 0)


class _GatewayClient:
    """Один коннект и один замок на процесс; протокол — строка JSON на запрос."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._seq = 0

    async def _connect(self) -> None:
        if self._writer is None:
            self._reader, self._writer = await asyncio.open_unix_connection(
                self.path, limit=STREAM_LIMIT)

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):
                pass
        self._reader = self._writer = None

    async def call(self, **payload: Any) -> dict[str, Any]:
        async with self._lock:
            await self._connect()
            self._seq += 1
            payload["id"] = self._seq
            assert self._reader is not None and self._writer is not None
            self._writer.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
            await self._writer.drain()
            line = await asyncio.wait_for(self._reader.readline(), timeout=180.0)
            if not line:
                await self.close()
                raise GatewayError("failed", "шлюз закрыл соединение")
            response = json.loads(line)
            if not response.get("ok"):
                kind = str(response.get("error") or "failed")
                if kind in {"failed", "SessionRevoked", "SessionMissing"}:
                    await self.close()
                raise GatewayError(kind, str(response.get("message") or ""),
                                   int(response.get("seconds") or 0))
            return response


def _parse_date(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class SessionReadTransport:
    """Совместимое имя: backend создаёт этот транспорт по каталогу сессии."""

    def __init__(self, directory: Path, *, client_factory=None, pause: float = 0.0) -> None:
        # Каталог остаётся в сигнатуре: по нему раньше искали reader.session.
        # Проверяем его, чтобы ошибка конфигурации была понятной.
        if not (Path(directory) / f"{SESSION_NAME}.session").is_file():
            raise ConfigError(f"Telegram-читатель: нет сессии в {directory}")
        self.socket = os.environ.get("SWARMDECK_TG_SOCKET", DEFAULT_SOCKET)
        self._client = _GatewayClient(self.socket)
        self._pause = pause

    async def read(self, account_ref, remote_id, cursor, limit) -> ReadBatch:
        try:
            data = await self._client.call(op="read", peer=str(remote_id),
                                           cursor=int(cursor or 0), limit=int(limit))
        except GatewayError as exc:
            raise self._translate(exc) from None
        messages = [
            ReadMessage(
                remote_id=int(item.get("id") or 0),
                text=str(item.get("text") or ""),
                published_at=_parse_date(item.get("date")),
                metrics={
                    "media": item.get("media") or "text",
                    "views": item.get("views"),
                    "forwards": item.get("forwards"),
                    "replies": item.get("replies"),
                    "reactions": int(item.get("reactions") or 0),
                    "grouped_id": item.get("grouped_id"),
                    "custom_emoji_ids": item.get("custom_emoji_ids") or [],
                },
            )
            for item in (data.get("messages") or [])
        ]
        return ReadBatch(messages, str(int(data.get("high") or 0)))

    async def discover(self, account_ref, query, limit) -> list[dict[str, Any]]:
        try:
            data = await self._client.call(op="discover", query=query, limit=int(limit))
        except GatewayError as exc:
            raise self._translate(exc) from None
        return list(data.get("chats") or [])

    async def join(self, handle: str) -> bool:
        try:
            data = await self._client.call(op="join", handle=handle)
        except GatewayError as exc:
            raise self._translate(exc) from None
        return bool(data.get("joined"))

    async def ping(self) -> dict[str, Any]:
        try:
            return await self._client.call(op="ping")
        except GatewayError as exc:
            raise self._translate(exc) from None

    def _translate(self, exc: GatewayError):
        if exc.kind == "FloodWait":
            return collectors.FloodWait(exc.seconds)
        if exc.kind in {"SessionRevoked", "SessionMissing"}:
            return collectors.SessionRevoked()
        log.warning("tg-gateway: %s: %s", exc.kind, str(exc)[:200])
        return SwarmError(ErrorCode.dependency_unavailable)

    async def aclose(self) -> None:
        await self._client.close()


async def join_channels(transport: SessionReadTransport, usernames: list[str], *, daily_limit: int = 3) -> dict:
    """Вступление в публичные каналы, не больше `daily_limit` за вызов; при FloodWait — стоп."""
    joined: list[str] = []
    skipped: list[str] = []
    for name in usernames:
        if len(joined) >= daily_limit:
            break
        try:
            await transport.join(name)
        except collectors.FloodWait as exc:
            return {"joined": joined, "skipped": skipped, "paused_seconds": int(exc.seconds)}
        except (collectors.SessionMissing, collectors.SessionRevoked):
            raise
        except Exception:  # noqa: BLE001 — канал пропускаем, остальные пробуем
            skipped.append(name)
            continue
        joined.append(name)
    return {"joined": joined, "skipped": skipped, "paused_seconds": 0}
