"""Минимальный клиент Chrome DevTools Protocol поверх `--remote-debugging-pipe`: без TCP-порта и WebSocket.

Chrome читает команды с fd 3 и пишет ответы в fd 4 (сообщения — JSON, разделитель NUL). Порта отладки нет, поэтому до
CDP нельзя достучаться ни агенту, ни соседнему процессу: единственный клиент — этот объект в брокере.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import sys
from collections.abc import Callable
from typing import Any

MAX_MESSAGE_BYTES = 32 * 1024 * 1024

EventHandler = Callable[[dict[str, Any]], None]


class RendererError(Exception):
    """Сбой renderer'а: команда отклонена или не выполнена."""


class RendererLost(RendererError):
    """Процесс браузера недоступен (завершился или оборвал канал)."""


class CdpConnection:
    def __init__(self, process: asyncio.subprocess.Process, reader: asyncio.StreamReader, writer: asyncio.WriteTransport) -> None:
        self._process = process
        self._reader = reader
        self._writer = writer
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: list[EventHandler] = []
        self._lost: RendererLost | None = None
        self._task = asyncio.create_task(self._read_loop())
        self._watch = asyncio.create_task(self._watch_process())

    @property
    def lost(self) -> bool:
        return self._lost is not None

    def subscribe(self, handler: EventHandler) -> None:
        self._handlers.append(handler)

    async def send(self, method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None, timeout: float = 30.0) -> dict[str, Any]:  # noqa: ASYNC109
        if self._lost is not None:
            raise self._lost
        self._next_id += 1
        message_id = self._next_id
        message: dict[str, Any] = {"id": message_id, "method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        try:
            self._writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\0")
            reply = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            if self._lost is not None:
                raise self._lost from None
            raise RendererError(f"{method}: таймаут") from None
        finally:
            self._pending.pop(message_id, None)
        if "error" in reply:
            raise RendererError(f"{method}: {reply['error'].get('message', 'ошибка')}")
        return reply.get("result", {})

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._reader.readuntil(b"\0")
                try:
                    message = json.loads(raw[:-1])
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message:
                    future = self._pending.get(message["id"])
                    if future is not None and not future.done():
                        future.set_result(message)
                else:
                    for handler in list(self._handlers):
                        try:
                            handler(message)
                        except Exception:  # noqa: BLE001 — обработчик события не должен рвать канал
                            continue
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise
        finally:
            self._fail(RendererLost("канал браузера закрыт"))

    async def _watch_process(self) -> None:
        """Смерть процесса замечается сразу, а не по таймауту ожидающей команды."""
        await self._process.wait()
        self._fail(RendererLost("процесс браузера завершился"))

    def _fail(self, error: RendererLost) -> None:
        if self._lost is None:
            self._lost = error
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)

    async def close(self) -> None:
        self._fail(RendererLost("браузер закрыт брокером"))
        self._task.cancel()
        self._watch.cancel()
        with contextlib.suppress(BaseException):
            await self._task
        with contextlib.suppress(BaseException):
            await self._watch
        with contextlib.suppress(Exception):
            self._writer.close()
        if self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._process.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._process.wait(), 5)


_LAUNCHER = (
    "import os, sys\n"
    "r, w = int(sys.argv[1]), int(sys.argv[2])\n"
    "os.dup2(r, 3)\n"
    "os.dup2(w, 4)\n"
    "os.close(r)\n"
    "os.close(w)\n"
    "os.execv(sys.argv[3], sys.argv[3:])\n"
)


async def launch(argv: list[str], *, env: dict[str, str]) -> CdpConnection:
    """Запускает браузер с каналами на fd 3/4. Номера fd в нашем процессе произвольны, поэтому их переназначает короткий
    запуск-посредник (`execv`); все остальные дескрипторы процесса ребёнку не передаются."""
    to_chrome_r, to_chrome_w = os.pipe()
    from_chrome_r, from_chrome_w = os.pipe()
    child_r = fcntl.fcntl(to_chrome_r, fcntl.F_DUPFD_CLOEXEC, 5)  # ≥ 5: dup2 в 3/4 не затрёт чужой конец
    child_w = fcntl.fcntl(from_chrome_w, fcntl.F_DUPFD_CLOEXEC, 5)
    for fd in (to_chrome_r, from_chrome_w):
        os.close(fd)
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", _LAUNCHER, str(child_r), str(child_w), *argv,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            pass_fds=(child_r, child_w), env=env, start_new_session=True,
        )
    except BaseException:
        for fd in (to_chrome_w, from_chrome_r):
            os.close(fd)
        raise
    finally:
        for fd in (child_r, child_w):
            os.close(fd)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_MESSAGE_BYTES)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(from_chrome_r, "rb", 0))
    writer, _ = await loop.connect_write_pipe(asyncio.BaseProtocol, os.fdopen(to_chrome_w, "wb", 0))
    return CdpConnection(process, reader, writer)  # type: ignore[arg-type]
