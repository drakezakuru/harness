"""Streamable HTTP MCP (`S134-08`) за `network_gate`.

Реальный вызов, а не probe: один POST-JSON-RPC на сообщение, ответ — `application/json`
или `text/event-stream` (SSE), `Mcp-Session-Id` переносится между запросами.
До любого сетевого шага `network_gate.authorize` проверяет допуск (default-deny),
затем хост сверяется с `allowed_hosts` сервера. Заголовки могут нести секреты:
они не попадают ни в результат, ни в текст ошибки, ни в `public_view`.
Редиректы запрещены — POST с заголовками не должен уехать на другой origin.
"""

from __future__ import annotations

import http.client
import json
import secrets
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from harness.mcp import McpError, McpServerConfig

MAX_HTTP_MCP_BYTES = 512 * 1024
DEFAULT_HTTP_MCP_TIMEOUT_S = 20.0
_PROTOCOL = "2025-11-25"
_PROTOCOL_VERSIONS = {_PROTOCOL, "2025-06-18", "2025-03-26", "2024-11-05"}
_MAX_SESSION_ID = 128


@dataclass
class _Reply:
    status: int
    content_type: str
    body: bytes
    session_id: str | None


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("non-JSON constant")


def _json(raw: bytes) -> Any:
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_constant)


def _messages_from(reply: _Reply) -> list[Any]:
    """Сообщения ответа: JSON-объект/массив либо SSE-поток `data:` строк."""
    ctype = reply.content_type.lower()
    if "text/event-stream" in ctype:
        messages: list[Any] = []
        for line in reply.body.decode("utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped.startswith("data:"):
                continue
            payload = stripped[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                messages.append(_json(payload.encode("utf-8")))
            except (ValueError, RecursionError):
                raise McpError("HTTP MCP server returned invalid SSE JSON-RPC.") from None
        return messages
    try:
        parsed = _json(reply.body)
    except (ValueError, RecursionError):
        raise McpError("HTTP MCP server returned invalid JSON-RPC.") from None
    return parsed if isinstance(parsed, list) else [parsed]


def _valid_session_id(value: str | None) -> str | None:
    if not value or len(value) > _MAX_SESSION_ID:
        return None
    if not all(33 <= ord(char) <= 126 for char in value):
        return None
    return value


class _HttpSession:
    def __init__(self, server: McpServerConfig, gate: Any, timeout_s: float) -> None:
        self._server = server
        self._gate = gate
        self._deadline = time.monotonic() + max(1.0, timeout_s)
        self._session_id: str | None = None
        parts = urlsplit(server.url)
        self._parts = parts
        self._host = (parts.hostname or "")
        self._port = parts.port or (443 if parts.scheme == "https" else 80)
        self._path = parts.path or "/"

    def _remaining(self) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise McpError("HTTP MCP session timed out.")
        return left

    def _authorize(self) -> str:
        host = self._host.casefold()
        if host not in self._server.allowed_hosts:
            raise McpError(f"forbidden: хост {host!r} не входит в allowed_hosts MCP-сервера {self._server.name!r}")
        if self._gate is None:
            raise McpError("forbidden: HTTP MCP требует network_gate (нет допуска)")
        return self._gate.authorize(self._server.url, action="mcp")

    def _connect(self, pinned_ip: str) -> http.client.HTTPConnection:
        timeout = self._remaining()

        class _Pinned(http.client.HTTPConnection):
            def connect(inner) -> None:  # noqa: N805 — stdlib API
                inner.sock = socket.create_connection((pinned_ip, inner.port), inner.timeout)

        if self._parts.scheme == "https":
            context = ssl.create_default_context()

            class _PinnedTLS(http.client.HTTPSConnection):
                def connect(inner) -> None:  # noqa: N805 — stdlib API
                    raw = socket.create_connection((pinned_ip, inner.port), inner.timeout)
                    inner.sock = context.wrap_socket(raw, server_hostname=inner.host)

            return _PinnedTLS(self._host, port=self._port, timeout=timeout, context=context)
        return _Pinned(self._host, port=self._port, timeout=timeout)

    def _post(self, body: dict[str, Any]) -> _Reply:
        pinned_ip = self._authorize()
        data = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self._server.headers,
        }
        if self._session_id is not None:
            headers["Mcp-Session-Id"] = self._session_id
        conn = self._connect(pinned_ip)
        try:
            conn.request("POST", self._path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read(MAX_HTTP_MCP_BYTES + 1)
            if len(raw) > MAX_HTTP_MCP_BYTES:
                raise McpError("HTTP MCP reply exceeds the output limit.")
            if 300 <= response.status < 400:
                raise McpError("HTTP MCP redirect is denied.")
            if response.status >= 400:
                raise McpError(f"HTTP MCP request failed with status {response.status}.")
            session_id = _valid_session_id(response.getheader("Mcp-Session-Id"))
            if session_id is not None:
                self._session_id = session_id
            return _Reply(response.status, response.getheader("Content-Type") or "", raw, self._session_id)
        except (OSError, http.client.HTTPException):
            raise McpError("HTTP MCP transport failed.") from None
        finally:
            conn.close()

    def _request(self, method: str, params: dict[str, Any], *, notification: bool = False) -> dict[str, Any]:
        request_id = secrets.token_hex(16)
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            body["id"] = request_id
        reply = self._post(body)
        if notification:
            # The initialized notification has no reply by design (202/204 or an empty body).
            return {}
        for message in _messages_from(reply):
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise McpError("HTTP MCP server returned invalid JSON-RPC.")
            if message.get("id") != request_id:
                continue
            result = message.get("result")
            if "error" in message or not isinstance(result, dict):
                raise McpError("HTTP MCP request failed.")
            return result
        raise McpError("HTTP MCP server returned no reply for the request.")

    def initialize(self) -> None:
        result = self._request("initialize", {
            "protocolVersion": _PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "Sqwidix", "version": "1"},
        })
        version = result.get("protocolVersion")
        capabilities = result.get("capabilities")
        info = result.get("serverInfo")
        if (not isinstance(version, str) or not isinstance(capabilities, dict)
                or not isinstance(capabilities.get("tools"), dict) or not isinstance(info, dict)
                or not all(isinstance(info.get(key), str) and info[key] for key in ("name", "version"))):
            raise McpError("HTTP MCP server did not negotiate a supported tools session.")
        self._request("notifications/initialized", {}, notification=True)

    def call(self, tool_name: str, arguments: dict[str, Any] | None) -> str:
        result = self._request("tools/call", {
            "name": tool_name, "arguments": arguments if arguments is not None else {},
        })
        content = result.get("content")
        if (not isinstance(content, list) or not all(isinstance(item, dict) and isinstance(item.get("type"), str)
                                                     for item in content)
                or type(result.get("isError", False)) is not bool):
            raise McpError("HTTP MCP tool returned an invalid result.")
        if result.get("isError"):
            raise McpError("HTTP MCP tool reported an error.")
        try:
            return json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8").decode("utf-8")
        except (ValueError, RecursionError):
            raise McpError("HTTP MCP tool returned an invalid result.") from None


def execute_http_mcp(
    server: McpServerConfig,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    gate: Any,
    timeout_s: float = DEFAULT_HTTP_MCP_TIMEOUT_S,
) -> str:
    """Один вызов инструмента через Streamable HTTP; только allowlisted tool и только через гейт."""
    if not isinstance(server, McpServerConfig) or server.transport != "http" or not server.enabled:
        raise McpError("HTTP MCP server is not enabled.")
    if not isinstance(tool_name, str) or tool_name not in server.allowed_tools:
        raise McpError("HTTP MCP tool is not allowlisted.")
    if arguments is not None and not isinstance(arguments, dict):
        raise McpError("HTTP MCP arguments must be an object.")
    session = _HttpSession(server, gate, timeout_s)
    session.initialize()
    return session.call(tool_name, arguments)
