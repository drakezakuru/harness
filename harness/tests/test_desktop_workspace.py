"""Offline workspace host contracts; no network connections or subprocesses."""

from __future__ import annotations

import hashlib
import io
import json
import socket
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from harness import desktop_workspace as desktop
from harness.cycle import folder_token_for
from harness.project_memory import ProjectMemoryStore


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _role(name: str, prompt: str = "Inspect source carefully.") -> str:
    return f"---\nname: {name}\nlicense: MIT\ndescription: Review workspace\nread_only: true\n---\n{prompt}\n"


def _run(workspace: Path, op: str, *flags: str, stdin: bytes = b"") -> tuple[int, dict[str, Any]]:
    stdout = io.StringIO()
    status = desktop.main([op, "--workspace", str(workspace), *flags], stdin=io.BytesIO(stdin), stdout=stdout)
    lines = stdout.getvalue().splitlines()
    assert len(lines) == 1
    return status, json.loads(lines[0])


def test_inventories_use_scoped_metadata_and_exact_renderer_fields(tmp_path: Path) -> None:
    ws = tmp_path / "project"
    skill = _write(ws, ".harness/skills/triage/SKILL.md", "# Inspect reports\n\nUntrusted body.\n")
    hooks = _write(ws, ".harness/hooks.json", json.dumps({"hooks": [
        {"event": "PreToolUse", "matcher": "write|patch", "command": ["never-run"], "trusted": True},
        {"event": "PostCompact"},
    ]}))
    _write(ws, ".harness/roles/local-check.md", _role("local-check"))
    _write(ws, ".harness/roles/broken.md", "invalid markdown")
    _write(ws, ".harness/mcp.json", json.dumps({"servers": {
        "local-docs": {"transport": "stdio", "command": "never-run"},
        "remote-docs": {"url": "https://mcp.example.com/private-path", "headers": {"Authorization": "synthetic-header"}},
        "remote-disabled": {"transport": "http", "url": "https://mcp.example.com/", "enabled": False},
    }}))

    assert desktop.workspace_settings(ws, "skills") == {"type": "workspace.settings", "section": "skills", "items": [
        {"name": "triage", "description": "Inspect reports", "sha256": hashlib.sha256(skill.read_bytes()).hexdigest(), "trusted": False},
    ]}
    assert desktop.workspace_settings(ws, "hooks")["items"] == [
        {"id": "hook-1", "event": "PreToolUse", "matcher": "write|patch", "sha256": hashlib.sha256(hooks.read_bytes()).hexdigest(),
         "trusted": False, "onError": "block"},
    ]
    roles = desktop.workspace_settings(ws, "subagents")["items"]
    assert [item for item in roles if item["name"] == "local-check"] == [
        {"name": "local-check", "description": "Review workspace", "model": "", "readOnly": True,
         "injectAgentsMd": False, "prompt": "Inspect source carefully."},
    ]
    assert not any(item["name"] == "broken" for item in roles)
    code, result = _run(ws, "settings", "--section=mcp")
    assert code == 0
    assert result == {
        "type": "workspace.settings", "section": "mcp",
        "items": [{"name": "local-docs", "transport": "stdio", "endpoint": "Local process (not run)", "trusted": False}],
        "probes": [{"name": "remote-docs", "endpoint": "https://mcp.example.com", "mode": "probe_only"}],
    }
    assert not any(item["name"] == "local-check" for item in desktop.workspace_settings(tmp_path, "subagents")["items"])


@pytest.mark.parametrize("section", ["skills", "hooks", "mcp", "subagents"])
def test_inventory_refuses_symlinked_harness_ancestor(tmp_path: Path, section: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".harness").symlink_to(outside, target_is_directory=True)
    with pytest.raises(desktop.WorkspaceError):
        desktop.workspace_settings(ws, section)


def test_memory_checks_quotes_without_pruning_or_using_repo_store(tmp_path: Path) -> None:
    ws, state = tmp_path / "project", tmp_path / "host-state"
    note = _write(ws, "notes.md", "Run offline tests.\nHistorical quote.\n")
    memory = state / "project-memory" / folder_token_for(ws).split(":")[1]
    store = ProjectMemoryStore(ws, memory)
    fact = store.add_fact("Use the offline test suite", rel_path="notes.md", quote="Run offline tests.")
    store.add_fact("Stale value", rel_path="notes.md", quote="Historical quote.")
    note.write_text("Run offline tests.\n", encoding="utf-8")
    before = store.facts_path.read_bytes()
    _write(ws, ".harness/facts.json", before.decode("utf-8"))

    assert desktop.workspace_settings(ws, "data-memory")["items"] == []
    code, frame = _run(ws, "settings", "--section=data-memory", "--state-dir", str(state))
    assert code == 0
    assert frame["items"] == [{"id": fact.fact_id, "key": fact.fact_id, "value": "Use the offline test suite",
                               "quote": "Run offline tests.", "sourcePath": "notes.md"}]
    assert store.facts_path.read_bytes() == before
    store.facts_path.unlink()
    store.facts_path.symlink_to(ws / ".harness/facts.json")
    with pytest.raises(desktop.WorkspaceError):
        desktop.workspace_settings(ws, "data-memory", state_dir=state)


def test_canonical_commands_preview_is_single_pass_scoped_and_untrusted(tmp_path: Path) -> None:
    _write(tmp_path, ".harness/roles/local-check.md", _role("local-check"))
    _write(tmp_path, ".harness/commands/review.md", "---\nrole: local-check\nmax_permission: read_only\n---\n"
           "Review $1 / $ARGUMENTS / --focus=default\n")
    outside = _write(tmp_path, "outside.md", "Not a workspace command.")
    (tmp_path / ".harness/commands/linked.md").symlink_to(outside)
    assert desktop.list_commands(tmp_path) == {"type": "commands.list", "commands": [
        {"name": "review", "preview": "Review $1 / $ARGUMENTS / --focus=default"},
    ]}
    code, frame = _run(tmp_path, "commands-preview", "--name=review", stdin=b"$2 --focus=docs")
    assert code == 0
    assert frame == {"type": "commands.preview", "command": "review",
                     "preview": "Review $2 / $2 --focus=docs / docs", "untrusted": True}
    for name in ("linked", "../outside"):
        assert _run(tmp_path, "commands-preview", f"--name={name}")[1]["code"] == "invalid_param"
    _write(tmp_path, ".harness/commands/shell.md", "Do not run !`echo shell-directive`")
    code, frame = _run(tmp_path, "commands-list")
    assert code == 2 and frame["type"] == "error" and "shell-directive" not in str(frame)


def test_save_role_validates_and_atomically_writes_private_file(tmp_path: Path) -> None:
    name = "workspace-review"
    content = _role(name, "Synthetic token=fixture-value-0123456789")
    code, frame = _run(tmp_path, "roles-save", f"--name={name}", stdin=content.replace("\n", "\r\n").encode())
    assert (code, frame) == (0, {"type": "roles.save", "role": name, "saved": True})
    path = tmp_path / f".harness/roles/{name}.md"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    before = path.read_bytes()
    assert b"fixture-value-0123456789" not in before
    for bad_name, body in ((name, _role("wrong")), ("lead", _role("lead")), ("../escape", _role("escape")), (name, "broken")):
        status, error = _run(tmp_path, "roles-save", f"--name={bad_name}", stdin=body.encode())
        assert status == 2 and error["type"] == "error"
    assert path.read_bytes() == before
    assert desktop.save_role(tmp_path, name, _role(name))["saved"] is True
    assert path.read_text(encoding="utf-8") == _role(name)


@pytest.mark.parametrize("link", [".harness", ".harness/roles", ".harness/roles/local-check.md"])
def test_save_role_refuses_symlink_at_each_level(tmp_path: Path, link: str) -> None:
    ws = tmp_path / "project"
    path = ws / link
    path.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    if link.endswith(".md"):
        outside.write_text("Preserve this file.", encoding="utf-8")
    else:
        outside.mkdir()
    path.symlink_to(outside, target_is_directory=outside.is_dir())
    with pytest.raises(desktop.WorkspaceError):
        desktop.save_role(ws, "local-check", _role("local-check"))
    assert path.is_symlink()
    assert (outside.read_text(encoding="utf-8") == "Preserve this file." if outside.is_file() else not any(outside.iterdir()))


def _server(ws: Path, **config: Any) -> None:
    _write(ws, ".harness/mcp.json", json.dumps({"servers": {"docs": config}}))


def _no_network(*args: Any, **kwargs: Any) -> None:
    pytest.fail("Unexpected network access")


def test_mcp_requires_native_approval_and_refuses_stdio_or_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    _server(tmp_path, transport="stdio", command="never-run", env={"TOKEN": "synthetic-only"})
    code, frame = _run(tmp_path, "mcp-test", "--name=docs")
    assert code == 2 and frame["code"] == "confirmation_required"
    code, frame = _run(tmp_path, "mcp-test", "--name=docs", "--approved")
    assert (code, frame) == (0, {"type": "mcp.testConnection", "server": "docs", "status": "unsupported"})
    _server(tmp_path, transport="http", url="https://mcp.example.com/", enabled=False)
    assert _run(tmp_path, "mcp-test", "--name=docs", "--approved")[0] == 2


@pytest.mark.parametrize("url", [
    "http://mcp.example.com/", "https://localhost/", "https://[::1]/",
    "https://127.0.0.1/", "https://100.64.0.1/", "https://169.254.169.254/",
    "https://fixture:synthetic@mcp.example.com/", "https://mcp.example.com/?token=synthetic",
    "https://mcp.example.com/#fragment", "https://mcp.example.com:0/", "https://mcp.example.com//other",
])
def test_mcp_refuses_unsafe_urls_without_dns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    _server(tmp_path, transport="http", url=url)
    code, frame = _run(tmp_path, "mcp-test", "--name=docs", "--approved")
    assert (code, frame["category"], frame["code"]) == (2, "forbidden", "network_denied")
    assert url not in str(frame)


@pytest.mark.parametrize("non_public", ["192.168.0.2", "100.64.0.2"])
def test_mcp_refuses_a_hostname_with_mixed_public_private_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, non_public: str,
) -> None:
    _server(tmp_path, transport="http", url="https://mcp.example.com/mcp")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (non_public, 443)),
    ])
    monkeypatch.setattr(desktop, "_PinnedMcpConnection", _no_network)
    assert _run(tmp_path, "mcp-test", "--name=docs", "--approved")[1]["code"] == "network_denied"


_INITIALIZED = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                     "serverInfo": {"name": "fixture", "version": "1"}}}


class _Response(io.BytesIO):
    def __init__(self, body: bytes, media_type: str, *, status: int = 200) -> None:
        super().__init__(body)
        self.status = status
        self.media_type = media_type

    def getheader(self, key: str, default: str = "") -> str:
        return {"Content-Type": self.media_type, "Location": "https://another.example.com"}.get(key, default)


@pytest.mark.parametrize(("content_type", "body", "status", "expected_code"), [
    ("application/json; charset=utf-8", json.dumps(_INITIALIZED).encode(), 200, None),
    ("text/event-stream", b': start\n\ndata: {"jsonrpc":"2.0","method":"notifications/test"}\n\n'
     + b"data: " + json.dumps(_INITIALIZED).encode() + b"\n\n", 200, None),
    ("application/json", b"{}", 200, "mcp_probe_failed"),
    ("application/json", json.dumps({**_INITIALIZED, "id": 2}).encode(), 200, "mcp_probe_failed"),
    ("application/json", json.dumps({**_INITIALIZED, "error": {"message": "unsafe-remote-payload"}}).encode(), 200, "mcp_probe_failed"),
    ("application/json", b" " * (64 * 1024 + 1), 200, "mcp_probe_failed"),
    ("text/event-stream", b" " * (64 * 1024 + 1), 200, "mcp_probe_failed"),
    ("application/json", b"", 302, "mcp_probe_failed"),
    ("application/json", b"unsafe-remote-payload", 401, "mcp_probe_failed"),
])
def test_mcp_initialize_validates_wire_response_and_never_sends_config_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_type: str, body: bytes, status: int, expected_code: str | None,
) -> None:
    _server(tmp_path, transport="http", url="https://mcp.example.com:8443/mcp",
            headers={"Authorization": "synthetic-authorization", "Proxy-Authorization": "synthetic-proxy",
                     "X-Secret": "synthetic-secret", "Host": "another.example.com"})
    calls: list[tuple[Any, ...]] = []

    def resolve(host: str, port: int, **kwargs: Any) -> list[tuple[Any, ...]]:
        calls.append(("resolve", host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    class FakeConnection:
        def __init__(self, host: str, port: int, ip: str, budget: Any) -> None:
            calls.append(("connect", host, port, ip))

        def request(self, method: str, path: str, **kwargs: Any) -> None:
            calls.append(("request", method, path, json.loads(kwargs["body"]), kwargs["headers"]))

        def getresponse(self) -> _Response:
            return _Response(body, content_type, status=status)

        def close(self) -> None:
            calls.append(("closed",))

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(desktop, "_PinnedMcpConnection", FakeConnection)
    code, frame = _run(tmp_path, "mcp-test", "--name=docs", "--approved")
    if expected_code is None:
        assert (code, frame) == (0, {"type": "mcp.testConnection", "server": "docs", "status": "probe_succeeded",
                                    "mode": "probe_only"})
    else:
        assert code == 4 and frame["code"] == expected_code
        assert "unsafe-remote-payload" not in str(frame) and "another.example.com" not in str(frame)
    assert calls[:2] == [("resolve", "mcp.example.com", 8443), ("connect", "mcp.example.com", 8443, "93.184.216.34")]
    request = calls[2]
    assert request[:3] == ("request", "POST", "/mcp")
    assert request[3]["method"] == "initialize" and request[3]["id"] == 1
    assert request[3]["params"]["capabilities"] == {}
    assert request[4] == {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Connection": "close"}
    assert calls[3:] == [("closed",)]


def test_real_connection_uses_numeric_address_and_original_tls_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[Any, ...]] = []

    class FakeSocket:
        def settimeout(self, timeout: float) -> None:
            assert 0 < timeout <= desktop._PROBE_TIMEOUT

        def connect(self, address: tuple[str, int]) -> None:
            events.append(("peer", address))

        def do_handshake(self) -> None:
            events.append(("tls",))

        def close(self) -> None:
            pass

    def socket_factory(family: int, kind: int) -> FakeSocket:
        assert (family, kind) == (socket.AF_INET, socket.SOCK_STREAM)
        return FakeSocket()

    def wrap(context: Any, sock: FakeSocket, *, server_hostname: str, do_handshake_on_connect: bool) -> FakeSocket:
        assert context.check_hostname and not do_handshake_on_connect
        events.append(("name", server_hostname))
        return sock

    monkeypatch.setattr(socket, "socket", socket_factory)
    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    monkeypatch.setattr(desktop.ssl.SSLContext, "wrap_socket", wrap)
    conn = desktop._PinnedMcpConnection("mcp.example.com", 8443, "93.184.216.34", desktop._ProbeBudget())
    conn.connect()
    conn.close()
    assert events == [("peer", ("93.184.216.34", 8443)), ("name", "mcp.example.com"), ("tls",)]


def test_mcp_dns_deadline_prevents_a_late_outbound_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _server(tmp_path, transport="http", url="https://mcp.example.com/mcp")
    release = threading.Event()
    exited = threading.Event()
    attempted: list[bool] = []
    original = desktop._initialize_https

    def dns(*args: Any, **kwargs: Any) -> list[tuple[Any, ...]]:
        release.wait(2)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    def observe(*args: Any, **kwargs: Any) -> None:
        try:
            original(*args, **kwargs)
        finally:
            exited.set()

    monkeypatch.setattr(desktop, "_PROBE_TIMEOUT", 0.05)
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(socket, "socket", lambda *_: attempted.append(True))
    monkeypatch.setattr(desktop, "_initialize_https", observe)
    start = time.monotonic()
    try:
        code, frame = _run(tmp_path, "mcp-test", "--name=docs", "--approved")
        assert code == 4 and "timed out" in frame["message"]
        assert time.monotonic() - start < 1.5
    finally:
        release.set()
    assert exited.wait(2) and attempted == []


def test_cli_errors_are_one_line_without_input_content(tmp_path: Path) -> None:
    code, frame = _run(tmp_path, "roles-save", "--name=local-check", stdin=b"\xffsynthetic-private-text")
    assert code == 2 and frame["code"] == "invalid_param" and "synthetic-private-text" not in str(frame)
    code, frame = _run(tmp_path, "settings", "--section=synthetic-private-text")
    assert code == 2 and frame["type"] == "error" and "synthetic-private-text" not in str(frame)
