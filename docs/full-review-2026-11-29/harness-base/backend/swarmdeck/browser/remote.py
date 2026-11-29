"""Клиент раннера браузера (`runner.py`): реализует `Renderer` брокера поверх unix-сокета.

Идентификаторы контекстов и страниц, как и раньше, остаются внутри брокера. Колбэк `approve_redirect` не используется: проверку
каждого перехода делает раннер своей `policy`, а `BrowserService` после операции перепроверяет итоговые адреса.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from swarmdeck.browser.cdp import RendererError, RendererLost
from swarmdeck.browser.renderer import RawObservation, RendererRefused
from swarmdeck.browser.runner import LINE_LIMIT, observation_from_wire
from swarmdeck.wire.c13_browser import Locator
from swarmdeck.wire.errors import ErrorCode, SwarmError

Approve = Callable[[str], Awaitable[None]]


class RemoteRenderer:
    def __init__(self, socket_path: str, *, call_timeout: float = 120.0) -> None:
        self._path = socket_path
        self._timeout = call_timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next = 0
        self._lock = asyncio.Lock()
        self._read_task: asyncio.Task[None] | None = None

    async def _connect(self) -> None:
        async with self._lock:
            if self._writer is not None and not self._writer.is_closing():
                return
            try:
                self._reader, self._writer = await asyncio.open_unix_connection(self._path, limit=LINE_LIMIT)
            except OSError as exc:
                raise RendererLost("раннер браузера недоступен") from exc
            self._read_task = asyncio.create_task(self._read(self._reader))

    async def _read(self, reader: asyncio.StreamReader) -> None:
        try:
            while line := await reader.readline():
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                future = self._pending.pop(message.get("id"), None)
                if future is not None and not future.done():
                    future.set_result(message)
        except (ConnectionError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            lost = RendererLost("канал раннера закрыт")
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(lost)
            self._pending.clear()
            if self._writer is not None:
                with contextlib.suppress(Exception):
                    self._writer.close()
            self._writer = None

    async def _call(self, method: str, **args: Any) -> Any:
        await self._connect()
        assert self._writer is not None
        self._next += 1
        request_id = self._next
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            self._writer.write(json.dumps({"id": request_id, "method": method, "args": args}, separators=(",", ":")).encode() + b"\n")
            await self._writer.drain()
            reply = await asyncio.wait_for(future, self._timeout)
        except (ConnectionError, OSError) as exc:
            raise RendererLost("раннер браузера недоступен") from exc
        except TimeoutError:
            raise RendererError("раннер не ответил вовремя") from None
        finally:
            self._pending.pop(request_id, None)
        error = reply.get("error")
        if error is None:
            return reply.get("ok")
        kind, message = error.get("kind"), str(error.get("message", ""))
        if kind == "refused":
            raise RendererRefused(message)
        if kind == "policy":
            raise SwarmError(ErrorCode.forbidden, "Адрес не разрешён.")
        if kind == "lost":
            raise RendererLost(message)
        raise RendererError(message)

    @staticmethod
    def _obs(data: Any) -> RawObservation:
        return observation_from_wire(data or {})

    async def open_context(self, *, mode: str) -> str:
        return str(await self._call("open_context", mode=mode))

    async def navigate(self, handle: str, *, page_handle: str | None, url: str, approve_redirect: Approve) -> RawObservation:
        return self._obs(await self._call("navigate", handle=handle, page_handle=page_handle, url=url))

    async def inspect(self, handle: str, *, page_handle: str, locator: Locator) -> RawObservation:
        return self._obs(await self._call("inspect", handle=handle, page_handle=page_handle, locator=locator.model_dump(mode="json")))

    async def click(self, handle: str, *, page_handle: str, locator: Locator, approve_redirect: Approve) -> RawObservation:
        return self._obs(await self._call("click", handle=handle, page_handle=page_handle, locator=locator.model_dump(mode="json")))

    async def type_text(self, handle: str, *, page_handle: str, locator: Locator, text: str, approve_redirect: Approve) -> RawObservation:
        return self._obs(await self._call("type_text", handle=handle, page_handle=page_handle, locator=locator.model_dump(mode="json"), text=text))

    async def extract(self, handle: str, *, page_handle: str | None, max_chars: int) -> RawObservation:
        return self._obs(await self._call("extract", handle=handle, page_handle=page_handle, max_chars=max_chars))

    async def screenshot(self, handle: str, *, page_handle: str | None, max_bytes: int) -> RawObservation:
        return self._obs(await self._call("screenshot", handle=handle, page_handle=page_handle, max_bytes=max_bytes))

    async def download(self, handle: str, *, page_handle: str, locator: Locator, approve_redirect: Approve, max_bytes: int) -> RawObservation:
        return self._obs(await self._call("download", handle=handle, page_handle=page_handle, locator=locator.model_dump(mode="json"), max_bytes=max_bytes))

    async def close_context(self, handle: str) -> None:
        await self._call("close_context", handle=handle)

    async def aclose(self) -> None:
        if self._read_task is not None:
            self._read_task.cancel()
            with contextlib.suppress(BaseException):
                await self._read_task
        if self._writer is not None:
            with contextlib.suppress(Exception):
                self._writer.close()
        self._writer = None
