"""S134-08: Streamable HTTP MCP за network_gate — реальный вызов, allowlist, редакция, запрет read_only."""

from __future__ import annotations

import http.server
import json
import os
import threading
from pathlib import Path

import pytest

from sqwidix.mcp import McpError, McpGate, McpServerConfig
from sqwidix.mcp_http import execute_http_mcp
from sqwidix.mcp_stdio import load_trusted_mcp_file
from sqwidix.network_gate import NetworkDeniedError, NetworkGate

FAKE_HTTP_SECRET = "-".join(["http", "fixture", "4Xr8Lm", "not", "a", "real", "credential"])


class _McpHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, status: int, body: bytes, content_type: str = "application/json",
              extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 — stdlib handler API
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            message = json.loads(raw)
        except ValueError:
            self._send(400, b'{"error":"bad json"}')
            return
        self.server.requests.append({"headers": dict(self.headers), "message": message})
        if self.server.redirect:
            self._send(302, b"", extra_headers={"Location": "https://example.invalid/elsewhere"})
            return
        if self.server.fail_status:
            self._send(self.server.fail_status, json.dumps({"error": f"boom {FAKE_HTTP_SECRET}"}).encode())
            return
        if message.get("method") == "notifications/initialized":
            self._send(202, b"")
            return
        if message.get("method") == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
        elif message.get("method") == "tools/call":
            arguments = (message.get("params") or {}).get("arguments") or {}
            result = {"content": [{"type": "text", "text": f"echo: {arguments.get('q', '')}"}], "isError": False}
        else:
            self._send(400, b'{"error":"unknown method"}')
            return
        payload = json.dumps({"jsonrpc": "2.0", "id": message.get("id"), "result": result}).encode()
        if self.server.sse:
            self._send(200, b"event: message\ndata: " + payload + b"\n\n", "text/event-stream")
        else:
            extra = {"Mcp-Session-Id": self.server.session_id} if self.server.session_id else {}
            self._send(200, payload, "application/json", extra)

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture
def mcp_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _McpHandler)
    server.requests = []
    server.sse = False
    server.redirect = False
    server.fail_status = 0
    server.session_id = "fixture-session"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _config(port: int, **overrides) -> McpServerConfig:
    raw = {
        "name": "remote",
        "transport": "http",
        "url": f"http://127.0.0.1:{port}/mcp",
        "headers": {"X-Test-Secret": FAKE_HTTP_SECRET},
        "allowed_tools": ["lookup"],
    }
    raw.update(overrides)
    return McpServerConfig.from_dict(raw)


def _gate(port: int, **overrides) -> McpGate:
    return McpGate([_config(port, **overrides)], permission_mode="ask")


def _network(decision: str = "allow_once", *, enabled: bool = True, allow_loopback: bool = True) -> NetworkGate:
    return NetworkGate(enabled=enabled, allow_loopback=allow_loopback, ask_fn=lambda *_: decision)


def _call(server: McpServerConfig, gate: NetworkGate, tool: str = "lookup", arguments: dict | None = None) -> str:
    return McpGate([server], permission_mode="ask").call_tool(
        server.name, tool, lambda srv, name, args=None: execute_http_mcp(srv, name, args, gate=gate),
        arguments=arguments,
    )


def test_http_mcp_really_calls_the_tool(mcp_server) -> None:
    port = mcp_server.server_address[1]
    result = _call(_config(port), _network(), arguments={"q": "hello"})
    assert "echo: hello" in result
    assert result.startswith('<untrusted_content source="mcp:remote/lookup">')
    methods = [entry["message"].get("method") for entry in mcp_server.requests]
    assert methods == ["initialize", "notifications/initialized", "tools/call"]
    assert mcp_server.requests[0]["headers"].get("X-Test-Secret") == FAKE_HTTP_SECRET
    assert FAKE_HTTP_SECRET not in result


def test_http_mcp_remembers_server_session_id(mcp_server) -> None:
    port = mcp_server.server_address[1]
    result = _call(_config(port), _network(), arguments={"q": "session"})
    assert "echo: session" in result
    assert [entry["message"].get("method") for entry in mcp_server.requests] == [
        "initialize", "notifications/initialized", "tools/call",
    ]
    headers = [{key.casefold(): value for key, value in entry["headers"].items()} for entry in mcp_server.requests]
    assert "mcp-session-id" not in headers[0]
    assert headers[1].get("mcp-session-id") == "fixture-session"
    assert headers[2].get("mcp-session-id") == "fixture-session"
    assert [entry.get("x-test-secret") for entry in headers] == [FAKE_HTTP_SECRET] * 3
    assert FAKE_HTTP_SECRET not in result


def test_http_mcp_rejects_an_invalid_server_session_id(mcp_server) -> None:
    mcp_server.session_id = "fixture session id"
    port = mcp_server.server_address[1]
    result = _call(_config(port), _network())
    assert "echo: " in result
    headers = [{key.casefold(): value for key, value in entry["headers"].items()} for entry in mcp_server.requests]
    assert all("mcp-session-id" not in entry for entry in headers)


def test_http_mcp_reads_sse_replies(mcp_server) -> None:
    mcp_server.sse = True
    port = mcp_server.server_address[1]
    result = _call(_config(port), _network(), arguments={"q": "sse"})
    assert "echo: sse" in result


def test_http_mcp_enforces_tool_and_mode_allowlists(mcp_server) -> None:
    port = mcp_server.server_address[1]
    gate = McpGate([_config(port)], permission_mode="read_only")
    with pytest.raises(McpError, match="read_only"):
        gate.call_tool("remote", "lookup", lambda *args: "x")
    with pytest.raises(McpError, match="allowlist"):
        McpGate([_config(port)]).call_tool("remote", "other", lambda *args: "x")
    assert mcp_server.requests == []


def test_http_mcp_requires_the_network_gate(mcp_server) -> None:
    port = mcp_server.server_address[1]
    with pytest.raises(NetworkDeniedError):
        _call(_config(port), _network(enabled=False))
    with pytest.raises(NetworkDeniedError, match="отклонил"):
        _call(_config(port), _network("deny"))
    assert mcp_server.requests == []


def test_http_mcp_host_allowlist_blocks_before_network(mcp_server) -> None:
    port = mcp_server.server_address[1]
    with pytest.raises(McpError, match="allowed_hosts"):
        _call(_config(port, allowed_hosts=["example.invalid"]), _network())
    assert mcp_server.requests == []


def test_http_mcp_denies_redirects_and_hides_header_values_on_errors(mcp_server) -> None:
    port = mcp_server.server_address[1]
    mcp_server.redirect = True
    with pytest.raises(McpError, match="redirect"):
        _call(_config(port), _network())

    mcp_server.redirect = False
    mcp_server.fail_status = 500
    with pytest.raises(McpError) as excinfo:
        _call(_config(port), _network())
    assert FAKE_HTTP_SECRET not in str(excinfo.value)


def test_http_config_is_strict_and_masks_secrets() -> None:
    server = McpServerConfig.from_dict({
        "name": "remote", "transport": "http", "url": "https://mcp.example.invalid/mcp",
        "headers": {"Authorization": f"Bearer {FAKE_HTTP_SECRET}"}, "allowed_tools": ["lookup"],
    })
    public = server.public_view()
    assert public["header_keys"] == ["Authorization"]
    assert FAKE_HTTP_SECRET not in json.dumps(public)
    assert public["allowed_hosts"] == ["mcp.example.invalid"]

    with pytest.raises(McpError, match="requires url"):
        McpServerConfig.from_dict({"name": "r", "transport": "http"})
    with pytest.raises(McpError, match="http"):
        McpServerConfig.from_dict({"name": "r", "transport": "http", "url": "ftp://example.invalid/x"})
    with pytest.raises(McpError, match="query"):
        McpServerConfig.from_dict({"name": "r", "transport": "http", "url": "https://example.invalid/x?token=1"})
    with pytest.raises(McpError, match="credentials"):
        McpServerConfig.from_dict({"name": "r", "transport": "http", "url": "https://u:p@example.invalid/x"})
    with pytest.raises(McpError, match="headers"):
        McpServerConfig.from_dict({"name": "r", "transport": "http", "url": "https://example.invalid/x",
                                   "headers": {"Host": "evil"}})
    with pytest.raises(McpError, match="stdio"):
        McpServerConfig.from_dict({"name": "r", "transport": "stdio", "command": "tool",
                                   "url": "https://example.invalid/x"})
    with pytest.raises(McpError, match="transport"):
        McpServerConfig(name="r", transport="sse")


def test_trusted_file_may_declare_an_http_server(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = tmp_path / "outside" / "mcp.json"
    config.parent.mkdir(mode=0o700)
    config.write_text(json.dumps({"servers": {"remote": {
        "transport": "http",
        "url": "https://mcp.example.invalid/mcp",
        "headers": {"Authorization": f"Bearer {FAKE_HTTP_SECRET}"},
        "allowed_tools": ["lookup"],
    }}}), encoding="utf-8")
    os.chmod(config, 0o600)
    (server,) = load_trusted_mcp_file(config, workspace=workspace)
    assert server.transport == "http"
    assert server.public_view()["header_keys"] == ["Authorization"]
    assert FAKE_HTTP_SECRET not in json.dumps(server.public_view())
