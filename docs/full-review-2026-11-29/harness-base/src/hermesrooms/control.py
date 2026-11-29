"""Local versioned JSON control socket: ARCH-3 of the verified spec.

One request per connection, bounded request/response, and a well-formed identify
answer is the liveness proof (no PID heuristics).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Optional

CONTROL_PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 512 * 1024
DEFAULT_CLIENT_TIMEOUT = 2.0
_SOCKET_NAME = "gateway.sock"
_logger = logging.getLogger(__name__)


class ControlSocket:
    """Gateway-owned AF_UNIX control socket serving one JSON line per connection."""

    def __init__(
        self,
        home: Path,
        *,
        handlers: Optional[dict[str, Callable[[], dict[str, Any]]]] = None,
    ) -> None:
        self.home = Path(home)
        self.path = self.home / _SOCKET_NAME
        self._server: Optional[asyncio.AbstractServer] = None
        self._handlers: dict[str, Callable[[], dict[str, Any]]] = {
            "identify": lambda: {"protocol": CONTROL_PROTOCOL_VERSION, "kind": "gateway", "alive": True},
            "status": lambda: {"protocol": CONTROL_PROTOCOL_VERSION, "state": "running"},
            **(handlers or {}),
        }

    async def start(self) -> bool:
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                self.path.unlink(missing_ok=True)
            old_umask = os.umask(0o177)
            try:
                self._server = await asyncio.start_unix_server(self._handle, path=str(self.path))
            finally:
                os.umask(old_umask)
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)
            return True
        except Exception:
            self._server = None
            return False

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
        self._server = None
        self.cleanup_files()

    def cleanup_files(self) -> None:
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)

    def handle_request_line(self, raw: bytes) -> bytes:
        """Never raises; always one JSON response line with the protocol version."""
        request_id: Any = None
        try:
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
            request_id = request.get("id")
            verb = request.get("verb")
            handler = self._handlers.get(verb) if isinstance(verb, str) else None
            if handler is None:
                response: dict[str, Any] = {
                    "ok": False,
                    "error": f"unknown verb: {verb!r}",
                    "protocol": CONTROL_PROTOCOL_VERSION,
                    "supported_verbs": sorted(self._handlers),
                }
            else:
                params = request.get("params") if isinstance(request.get("params"), dict) else {}
                wants_params = "params" in inspect.signature(handler).parameters
                result = handler(params) if wants_params else handler()
                response = {"ok": True, "protocol": CONTROL_PROTOCOL_VERSION, "result": result}
        except Exception as exc:
            response = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                        "protocol": CONTROL_PROTOCOL_VERSION}
        if request_id is not None:
            response["id"] = request_id
        try:
            encoded = json.dumps(response, default=str).encode("utf-8")
        except Exception:
            encoded = b'{"ok": false, "error": "response serialization failed"}'
        if len(encoded) > MAX_RESPONSE_BYTES:
            encoded = b'{"ok": false, "error": "response too large"}'
        return encoded + b"\n"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=DEFAULT_CLIENT_TIMEOUT)
            if raw and len(raw) <= MAX_REQUEST_BYTES:
                response = await asyncio.get_running_loop().run_in_executor(
                    None, self.handle_request_line, raw.rstrip(b"\n")
                )
                writer.write(response)
                await writer.drain()
        except (TimeoutError, ConnectionError, OSError) as exc:
            _logger.debug("control connection closed without a response: %s", exc)
        finally:
            with contextlib.suppress(Exception):
                writer.close()


def query_control(
    home: Path,
    verb: str,
    *,
    params: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_CLIENT_TIMEOUT,
) -> Optional[dict[str, Any]]:
    """Query the socket synchronously; any failure returns None for scan-layer fallback."""
    import socket

    path = Path(home) / _SOCKET_NAME
    if not path.exists():
        return None
    payload: dict[str, Any] = {"verb": verb, "id": 1, "protocol": CONTROL_PROTOCOL_VERSION}
    if params:
        payload["params"] = params
    request = json.dumps(payload).encode("utf-8") + b"\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(path))
            sock.sendall(request)
            chunks: list[bytes] = []
            while sum(len(chunk) for chunk in chunks) <= MAX_RESPONSE_BYTES:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
        response = json.loads(b"".join(chunks).partition(b"\n")[0].decode("utf-8"))
    except Exception:
        return None
    if not isinstance(response, dict) or response.get("ok") is not True:
        return None
    result = response.get("result")
    return result if isinstance(result, dict) else None
