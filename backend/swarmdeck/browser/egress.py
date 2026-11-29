"""Egress-прокси для браузера: имя разрешает и проверяет ПРОКСИ, подключение идёт на закреплённый проверенный IP.

Chrome с `--proxy-server` сам имён назначения не разрешает, поэтому расхождения резолверов (DNS rebinding) невозможны; тот же
путь проходят WebSocket, Service Worker, prefetch и всё остальное, что `Fetch` CDP не перехватывает. Проверка здесь — по
хосту и порту (путь виден только для `http`; для `CONNECT` туннель шифрован), путь и параметры проверяет `policy` renderer'а.

Поддерживается ровно то, что шлёт браузер: `CONNECT host:port` и запрос в absolute-form (`GET http://host/path`). Запрос к
самому прокси, чужие методы и нестандартные порты отвечают отказом. Адреса в журнал не пишутся.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from swarmdeck.gateway.safe_fetch import Resolver, pin_target

log = logging.getLogger("swarmdeck.egress")

HEAD_LIMIT = 64 * 1024
Connect = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]
_HOP_HEADERS = frozenset({"proxy-connection", "connection", "proxy-authorization", "keep-alive", "upgrade"})


async def _tcp_connect(ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(ip.strip("[]"), port)


class EgressProxy:
    def __init__(
        self,
        resolver: Resolver,
        *,
        allowed_ports: tuple[int, ...] = (80, 443),
        connect: Connect | None = None,
        max_connections: int = 128,
        head_timeout: float = 10.0,
        connect_timeout: float = 10.0,
        idle_timeout: float = 60.0,
    ) -> None:
        self._resolver = resolver
        self._ports = allowed_ports
        self._connect = connect or _tcp_connect
        self._slots = asyncio.Semaphore(max_connections)
        self._head_timeout = head_timeout
        self._connect_timeout = connect_timeout
        self._idle_timeout = idle_timeout
        self._server: asyncio.Server | None = None
        self._handlers: set[asyncio.Task[None]] = set()
        self.port = 0

    async def start(self) -> int:
        if self._server is None:
            self._server = await asyncio.start_server(self._on_client, "127.0.0.1", 0, limit=HEAD_LIMIT)
            self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def aclose(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._handlers):
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        if server is not None:
            with contextlib.suppress(Exception):
                await server.wait_closed()

    # ---- соединение ----------------------------------------------------------------------------------------

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        try:
            async with self._slots:
                await self._serve(reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — сбой одного соединения не должен ронять прокси
            log.debug("egress: соединение закрыто: %s", type(exc).__name__)
        finally:
            self._handlers.discard(task)
            with contextlib.suppress(Exception):
                writer.close()

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, status: str) -> None:
        writer.write(f"HTTP/1.1 {status}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode())
        with contextlib.suppress(Exception):
            await writer.drain()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self._head_timeout)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            await self._reply(writer, "400 Bad Request")
            return
        lines = head[:-4].decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ")
        except ValueError:
            await self._reply(writer, "400 Bad Request")
            return
        if not version.startswith("HTTP/1."):
            await self._reply(writer, "400 Bad Request")
            return
        headers = [line.split(":", 1) for line in lines[1:] if ":" in line]

        try:
            if method == "CONNECT":
                fetch = net.parse_fetch_url(f"https://{target}/", allowed_ports=self._ports)
                if urlsplit(f"//{target}").port is None:
                    raise net.deny("порт не указан")
                prefix = b""
            elif target.lower().startswith("http://") and method in ("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"):
                fetch = net.parse_fetch_url(target, allowed_ports=self._ports)
                request_line = f"{method} {fetch.path_query or '/'} HTTP/1.1\r\n"
                kept = [f"{k.strip()}:{v}" for k, v in headers if k.strip().lower() not in _HOP_HEADERS]
                prefix = (request_line + "\r\n".join([*kept, "Connection: close"]) + "\r\n\r\n").encode("latin-1")
            else:
                await self._reply(writer, "400 Bad Request")
                return
            pinned = await pin_target(fetch, self._resolver)
        except GuardViolation:
            await self._reply(writer, "403 Forbidden")
            return
        except OSError:
            await self._reply(writer, "502 Bad Gateway")
            return

        ip = urlsplit(pinned.url).hostname or ""
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(self._connect(ip, fetch.port), self._connect_timeout)
        except (OSError, TimeoutError):
            await self._reply(writer, "502 Bad Gateway")
            return
        try:
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                upstream_writer.write(prefix)
                await upstream_writer.drain()
            await self._pipe(reader, writer, upstream_reader, upstream_writer)
        finally:
            with contextlib.suppress(Exception):
                upstream_writer.close()

    async def _pipe(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        async def copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            while True:
                chunk = await asyncio.wait_for(source.read(65536), self._idle_timeout)
                if not chunk:
                    return
                sink.write(chunk)
                await sink.drain()

        up = asyncio.ensure_future(copy(client_reader, upstream_writer))
        down = asyncio.ensure_future(copy(upstream_reader, client_writer))
        try:
            await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (up, down):
                task.cancel()
            await asyncio.gather(up, down, return_exceptions=True)
