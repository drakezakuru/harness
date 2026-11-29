"""Минимальный ASGI-клиент для проверки того, что сервер делает с оборванным клиентом (то, чего не умеет ASGITransport)."""

from __future__ import annotations

import asyncio
from collections.abc import MutableMapping
from typing import Any

Message = MutableMapping[str, Any]


class DisconnectingCall:
    """POST к ASGI-приложению; после `disconnect_after` непустых кусков тела посылает `http.disconnect`."""

    def __init__(self, app: Any, path: str, headers: dict[str, str], body: bytes, *, disconnect_after: int = 1) -> None:
        self.messages: list[Message] = []
        self.body_chunks: list[bytes] = []
        self.disconnected = asyncio.Event()
        self._incoming: asyncio.Queue[Message] = asyncio.Queue()
        self._incoming.put_nowait({"type": "http.request", "body": body, "more_body": False})
        self._disconnect_after = disconnect_after
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": path,
            "raw_path": path.encode(), "query_string": b"", "root_path": "", "scheme": "http",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": ("127.0.0.1", 1), "server": ("test", 80),
        }
        self.task = asyncio.get_running_loop().create_task(app(scope, self._receive, self._send))

    async def _receive(self) -> Message:
        return await self._incoming.get()

    async def _send(self, message: Message) -> None:
        if self.disconnected.is_set():
            return  # сервер после обрыва молча отбрасывает отправку, как uvicorn
        self.messages.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            self.body_chunks.append(message["body"])
            if len(self.body_chunks) == self._disconnect_after:
                self.disconnected.set()
                self._incoming.put_nowait({"type": "http.disconnect"})

    @property
    def status(self) -> int | None:
        return next((m["status"] for m in self.messages if m["type"] == "http.response.start"), None)
