"""Раннер браузера: Chrome и egress-прокси в ОТДЕЛЬНОМ процессе (другой пользователь, свой каталог, нет доступа к секретам службы).

Протокол — строки JSON поверх unix-сокета: запрос `{"id", "method", "args"}`, ответ `{"id", "ok": <результат>}` или
`{"id", "error": {"kind", "message"}}`, где `kind`: `refused` (определённый отказ до эффекта), `policy` (адрес не разрешён),
`lost` (браузер недоступен), `error` (исход неясен). Колбэк `approve_redirect` по сети не ходит: раннер сам проверяет каждый
переход тем же `policy`, что и перехват запросов, а брокер после операции перепроверяет итоговые адреса. Права на сокет
(0660 и группа) — единственная аутентификация: ключей и токенов у раннера нет.

Запуск: `python -m swarmdeck.browser.runner` (настройки — `SWARMDECK_BROWSER_RUNNER_SOCKET`, `SWARMDECK_CHROME_BIN`).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import signal
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from dontdo.guards import browser as browser_guard
from dontdo.guards.base import GuardViolation
from swarmdeck.browser.cdp import RendererLost
from swarmdeck.browser.chrome import ChromeRenderer
from swarmdeck.browser.egress import EgressProxy
from swarmdeck.browser.renderer import RawObservation, Renderer, RendererRefused
from swarmdeck.gateway.safe_fetch import SystemResolver
from swarmdeck.wire.c13_browser import Locator

log = logging.getLogger("swarmdeck.browser.runner")
LINE_LIMIT = 64 * 1024 * 1024
METHODS = frozenset({"open_context", "navigate", "inspect", "click", "type_text", "extract", "screenshot", "download", "close_context"})


def observation_to_wire(obs: RawObservation) -> dict[str, Any]:
    data = asdict(obs)
    data["artifact"] = None if obs.artifact is None else base64.b64encode(obs.artifact).decode("ascii")
    return data


def observation_from_wire(data: dict[str, Any]) -> RawObservation:
    from swarmdeck.browser.renderer import RawPage

    return RawObservation(
        final_url=data.get("final_url"), text=data.get("text"), links=tuple(data.get("links") or ()), form_kind=data.get("form_kind"),
        input_type=data.get("input_type"), artifact=None if data.get("artifact") is None else base64.b64decode(data["artifact"]),
        mime_type=data.get("mime_type"), redirects=tuple(data.get("redirects") or ()), page_handle=data.get("page_handle"),
        new_pages=tuple(RawPage(handle=p["handle"], final_url=p["final_url"], redirects=tuple(p.get("redirects") or ())) for p in data.get("new_pages") or ()),
        metadata=dict(data.get("metadata") or {}),
    )


def _locator(raw: Any) -> Locator:
    return Locator.model_validate(raw)


async def _allow(url: str) -> None:
    return None


class RunnerServer:
    def __init__(self, renderer: Renderer, *, socket_path: str, group_mode: int = 0o660) -> None:
        self._renderer = renderer
        self._path = socket_path
        self._mode = group_mode
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._path)
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._server = await asyncio.start_unix_server(self._client, path=self._path, limit=LINE_LIMIT)
        os.chmod(self._path, self._mode)

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await self._renderer.aclose()  # type: ignore[attr-defined]
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._path)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        lock = asyncio.Lock()
        opened: set[str] = set()  # контексты этого соединения: оборвалось соединение — контексты закрываются, а не копятся

        async def reply(message: dict[str, Any]) -> None:
            async with lock:
                writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
                await writer.drain()

        async def handle(line: bytes) -> None:
            try:
                request = json.loads(line)
                request_id, method, args = request["id"], request["method"], request.get("args") or {}
            except (ValueError, KeyError, TypeError):
                return
            try:
                result = await self._call(method, args)
                if method == "open_context":
                    opened.add(result)
                elif method == "close_context":
                    opened.discard(args["handle"])
                try:
                    await reply({"id": request_id, "ok": result})
                except (ConnectionError, OSError):
                    if method == "open_context":  # ответ не дошёл: хозяина у контекста нет
                        opened.discard(result)
                        with contextlib.suppress(Exception):
                            await self._renderer.close_context(result)
            except RendererRefused as exc:
                await reply({"id": request_id, "error": {"kind": "refused", "message": str(exc)}})
            except GuardViolation:
                await reply({"id": request_id, "error": {"kind": "policy", "message": "Адрес не разрешён."}})
            except RendererLost as exc:
                await reply({"id": request_id, "error": {"kind": "lost", "message": str(exc)}})
            except Exception as exc:  # noqa: BLE001 — любая иная ошибка: исход неясен, подробности не уходят брокеру
                log.warning("раннер: %s не выполнен (%s)", method, type(exc).__name__)
                await reply({"id": request_id, "error": {"kind": "error", "message": type(exc).__name__}})

        try:
            while line := await reader.readline():
                task = asyncio.create_task(handle(line))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        except (ConnectionError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()
            for handle in list(opened):
                with contextlib.suppress(Exception):
                    await self._renderer.close_context(handle)

    async def _call(self, method: str, args: dict[str, Any]) -> Any:
        if method not in METHODS:
            raise RendererRefused("метод не поддерживается")
        renderer: Any = self._renderer
        if method == "open_context":
            return await renderer.open_context(mode=str(args["mode"]))
        if method == "close_context":
            await renderer.close_context(args["handle"])
            return None
        handle = args["handle"]
        if method == "navigate":
            obs = await renderer.navigate(handle, page_handle=args.get("page_handle"), url=args["url"], approve_redirect=_allow)
        elif method == "inspect":
            obs = await renderer.inspect(handle, page_handle=args["page_handle"], locator=_locator(args["locator"]))
        elif method == "click":
            obs = await renderer.click(handle, page_handle=args["page_handle"], locator=_locator(args["locator"]), approve_redirect=_allow)
        elif method == "type_text":
            obs = await renderer.type_text(
                handle, page_handle=args["page_handle"], locator=_locator(args["locator"]), text=args["text"], approve_redirect=_allow
            )
        elif method == "extract":
            obs = await renderer.extract(handle, page_handle=args.get("page_handle"), max_chars=int(args["max_chars"]))
        elif method == "screenshot":
            obs = await renderer.screenshot(handle, page_handle=args.get("page_handle"), max_bytes=int(args["max_bytes"]))
        else:
            obs = await renderer.download(
                handle, page_handle=args["page_handle"], locator=_locator(args["locator"]), approve_redirect=_allow, max_bytes=int(args["max_bytes"])
            )
        return observation_to_wire(obs)


def browser_ports(raw: str | None) -> tuple[int, ...]:
    """Список портов один для брокера и раннера (`SWARMDECK_BROWSER_PORTS`): расхождение пропустило бы запрос до отказа брокера."""
    return tuple(int(p) for p in (raw or "80,443").split(",") if p.strip())


def build_chrome_renderer() -> ChromeRenderer:
    resolver = SystemResolver()
    ports = browser_ports(os.environ.get("SWARMDECK_BROWSER_PORTS"))

    async def policy(url: str) -> None:
        await browser_guard.validate_url(url, resolver, allowed_ports=ports)

    return ChromeRenderer(policy, egress=EgressProxy(resolver, allowed_ports=ports))


async def serve_forever(socket_path: str) -> None:
    renderer = build_chrome_renderer()
    server = RunnerServer(renderer, socket_path=socket_path)
    await server.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("раннер браузера слушает сокет")
    await stop.wait()
    await server.aclose()


def main() -> int:
    socket_path = os.environ.get("SWARMDECK_BROWSER_RUNNER_SOCKET", "").strip()
    if not socket_path:
        print("Раннер браузера: задайте SWARMDECK_BROWSER_RUNNER_SOCKET.", file=sys.stderr)
        return 2
    logging.basicConfig(level=os.environ.get("SWARMDECK_LOG_LEVEL", "INFO"))
    asyncio.run(serve_forever(socket_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
