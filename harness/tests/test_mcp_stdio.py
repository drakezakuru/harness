"""Trusted stdio transport with one synthetic, offline MCP server fixture."""

from __future__ import annotations

import json
import os
import signal
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from sqwidix import mcp_stdio as stdio
from sqwidix.mcp import McpError, McpGate, McpServerConfig

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="trusted stdio requires Linux procfs")

_SERVER = r'''
import json
import os
import subprocess
import sys
import time

mode, receipt = sys.argv[1:]


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def recv():
    return json.loads(sys.stdin.buffer.readline())


def mark(line):
    with open(receipt, "a", encoding="utf-8") as stream:
        stream.write(line + "\n")


mark("started")
assert os.getcwd() == "/" and "SQWIDIX_MCP_HOST_ONLY" not in os.environ
assert "PYTHONPATH" not in os.environ and "HOME" not in os.environ
init = recv()
assert init["jsonrpc"] == "2.0" and init["method"] == "initialize"
assert init["params"]["capabilities"] == {} and init["params"]["clientInfo"]["name"] == "Sqwidix"
result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
          "serverInfo": {"name": "synthetic", "version": "1"}}
if mode == "oversize":
    sys.stdout.buffer.write(b" " * (160 * 1024))
    sys.stdout.flush()
    sys.exit(0)
if mode == "timeout":
    os.write(sys.stdout.fileno(), b"{")
    time.sleep(60)
if mode == "premature-eof":
    os.write(sys.stdout.fileno(), b"{not a complete line")
    sys.exit(0)
if mode == "bad-init":
    result["capabilities"] = {}
if mode == "malformed-json":
    print('{"jsonrpc":"2.0","jsonrpc":"2.0","result":{}}', flush=True)
    sys.exit(0)
if mode == "server-request":
    send({"id": "not-from-client", "method": "sampling/createMessage", "params": {}})
    sys.exit(0)
send({"method": "notifications/message", "params": {"data": "fixture notification"}})
send({"id": "wrong" if mode == "wrong-init-id" else init["id"], "result": result})
if mode in ("bad-init", "wrong-init-id"):
    if sys.stdin.buffer.readline():
        mark("unexpected-follow-up")
    sys.exit(0)
assert recv() == {"jsonrpc": "2.0", "method": "notifications/initialized"}
call = recv()
assert call["jsonrpc"] == "2.0" and call["id"] != init["id"]
expected = {"query": "token budget", "options": {"limit": 2}} if mode == "with-arguments" else {}
assert call["method"] == "tools/call" and call["params"] == {"name": "lookup", "arguments": expected}
mark("called-once")
if mode == "tool-error":
    send({"id": call["id"], "result": {"isError": True, "content": [{"type": "text", "text": "fixture-private-error"}]}})
elif mode == "rpc-error":
    send({"id": call["id"], "error": {"code": -32000, "message": "fixture-private-error"}})
elif mode == "invalid-result":
    send({"id": call["id"], "result": {"content": "fixture-private-error"}})
else:
    if mode == "child":
        child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        mark(f"child:{child.pid}")
    text = "offline fixture result"
    if mode == "artifact":
        text += " sk-" + "abcdefghijklmnopqrst " + "Z" * 20000
    send({"id": call["id"], "result": {"content": [{"type": "text", "text": text}]}})
    if mode == "child":
        sys.exit(0)
    time.sleep(60)
'''


def _write_config(path: Path, *, servers: dict | None = None, raw: str | None = None) -> Path:
    path.write_text(raw if raw is not None else json.dumps({"servers": servers}), encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture
def fixture_stdio(tmp_path: Path) -> tuple[Path, Path, Path, Callable[..., Path]]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "owner"
    outside.mkdir(mode=0o700)
    server = outside / "server.py"
    server.write_text(_SERVER, encoding="utf-8")
    receipt = outside / "fixture-receipt"
    command = str(Path(sys.executable).resolve(strict=True))

    def config(mode: str = "ok", **overrides: object) -> Path:
        return _write_config(outside / "mcp.json", servers={"docs": {
            "transport": "stdio", "command": command, "args": ["-I", str(server), mode, str(receipt)],
            "allowed_tools": ["lookup"], **overrides,
        }})

    return workspace, outside, receipt, config


def _gate(fixture_stdio: tuple, mode: str = "ok", **gate_options: object) -> McpGate:
    workspace, _, _, config = fixture_stdio
    return McpGate(stdio.load_trusted_mcp_file(config(mode), workspace=workspace), **gate_options)


def test_trusted_stdio_initializes_then_invokes_one_allowlisted_tool(fixture_stdio: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SQWIDIX_MCP_HOST_ONLY", "synthetic-parent-value")
    monkeypatch.setenv("PYTHONPATH", "synthetic-parent-value")
    _, _, receipt, _ = fixture_stdio
    proc_start = stdio.subprocess.Popen
    reaped = []

    def observe(*args: object, **kwargs: object):
        proc = proc_start(*args, **kwargs)
        reaped.append(proc)
        return proc

    monkeypatch.setattr(stdio.subprocess, "Popen", observe)
    gate = _gate(fixture_stdio)
    result = gate.call_tool("docs", "lookup", stdio.execute_stdio_mcp)
    assert "offline fixture result" in result and "<untrusted_content" in result
    assert receipt.read_text(encoding="utf-8").splitlines() == ["started", "called-once"]
    assert len(reaped) == 1 and reaped[0].returncode == -signal.SIGKILL
    assert reaped[0].stdin.closed and reaped[0].stdout.closed


def test_trusted_stdio_forwards_nested_tool_arguments(fixture_stdio: tuple) -> None:
    arguments = {"query": "token budget", "options": {"limit": 2}}
    result = _gate(fixture_stdio, "with-arguments").call_tool("docs", "lookup", stdio.execute_stdio_mcp, arguments=arguments)
    assert "offline fixture result" in result


def test_gate_owns_redaction_and_artifact_output(fixture_stdio: tuple) -> None:
    workspace, _, _, _ = fixture_stdio
    artifacts = workspace / "test-artifacts"
    result = _gate(fixture_stdio, "artifact", artifacts_dir=artifacts).call_tool("docs", "lookup", stdio.execute_stdio_mcp)
    fixture_key = "sk-" + "abcdefghijklmnopqrst"
    assert "artifact_id:" in result and fixture_key not in result
    (artifact,) = artifacts.iterdir()
    assert fixture_key not in artifact.read_text(encoding="utf-8")
    assert stat.S_IMODE(artifact.stat().st_mode) == 0o600


def test_stop_kills_group_members_even_if_server_already_exited(fixture_stdio: tuple) -> None:
    _, _, receipt, _ = fixture_stdio
    _gate(fixture_stdio, "child").call_tool("docs", "lookup", stdio.execute_stdio_mcp)
    child = int(receipt.read_text(encoding="utf-8").split("child:")[1])
    path = Path(f"/proc/{child}/stat")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            if path.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return
        except FileNotFoundError:
            return
        time.sleep(0.02)
    pytest.fail("fixture descendant was not stopped")


@pytest.mark.parametrize(("mode", "message"), [
    ("bad-init", "did not negotiate"), ("wrong-init-id", "unexpected JSON-RPC"),
    ("malformed-json", "invalid JSON-RPC"), ("premature-eof", "closed before"),
    ("server-request", "unexpected JSON-RPC"), ("tool-error", "tool reported an error"),
    ("rpc-error", "request failed"), ("invalid-result", "invalid result"), ("oversize", "output limit"),
])
def test_stdios_invalid_responses_are_fail_closed(fixture_stdio: tuple, mode: str, message: str) -> None:
    _, _, receipt, _ = fixture_stdio
    with pytest.raises(McpError, match=message) as caught:
        _gate(fixture_stdio, mode).call_tool("docs", "lookup", stdio.execute_stdio_mcp)
    assert "fixture-private-error" not in str(caught.value)
    marks = receipt.read_text(encoding="utf-8").splitlines()
    assert "unexpected-follow-up" not in marks
    assert marks == (["started", "called-once"] if mode in ("tool-error", "rpc-error", "invalid-result") else ["started"])


def test_partial_line_does_not_extend_wall_timeout(fixture_stdio: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stdio, "_TIMEOUT_S", 0.3)
    start = time.monotonic()
    with pytest.raises(McpError, match="timed out"):
        _gate(fixture_stdio, "timeout").call_tool("docs", "lookup", stdio.execute_stdio_mcp)
    assert time.monotonic() - start < 3


def _no_spawn(*args: object, **kwargs: object) -> None:
    pytest.fail("denied paths must not spawn a process")


def test_executor_cannot_accept_workspace_or_nonallowlisted_config(fixture_stdio: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stdio.subprocess, "Popen", _no_spawn)
    workspace, _, _, config = fixture_stdio
    (trusted,) = stdio.load_trusted_mcp_file(config(), workspace=workspace)
    ordinary = McpServerConfig(name=trusted.name, transport="stdio", command=trusted.command,
                               args=trusted.args, allowed_tools=trusted.allowed_tools)
    with pytest.raises(McpError, match="Trusted stdio"):
        stdio.execute_stdio_mcp(ordinary, "lookup")
    with pytest.raises(McpError, match="allowlist"):
        stdio.execute_stdio_mcp(trusted, "not-approved")
    (disabled,) = stdio.load_trusted_mcp_file(config(enabled=False), workspace=workspace)
    with pytest.raises(McpError, match="not enabled"):
        stdio.execute_stdio_mcp(disabled, "lookup")
    with pytest.raises(McpError, match="read_only"):
        McpGate([trusted], permission_mode="read_only").call_tool("docs", "lookup", stdio.execute_stdio_mcp)


@pytest.mark.parametrize("override", [
    {"transport": "http"},  # S134-08: HTTP is accepted, but only with its own url
    {"transport": None}, {"env": {}}, {"headers": {}}, {"url": "https://example.invalid/"},
    {"command": "python"}, {"args": "not-a-list"}, {"allowed_tools": ["bad name"]}, {"enabled": 1},
])
def test_trusted_loader_rejects_extra_authority(fixture_stdio: tuple, override: dict) -> None:
    workspace, _, _, config = fixture_stdio
    with pytest.raises(McpError):
        stdio.load_trusted_mcp_file(config(**override), workspace=workspace)


def test_trusted_loader_refuses_repo_file_aliases_and_unsafe_file_modes(fixture_stdio: tuple) -> None:
    workspace, outside, _, config = fixture_stdio
    good = config()
    raw = good.read_text(encoding="utf-8")
    repo = _write_config(workspace / "mcp.json", raw=raw)
    leaf_symlink = outside / "link.json"
    leaf_symlink.symlink_to(good)
    dir_symlink = outside.parent / "link-dir"
    dir_symlink.symlink_to(outside, target_is_directory=True)
    fifo = outside / "fifo"
    os.mkfifo(fifo, 0o600)
    for denied in (Path("mcp.json"), repo, leaf_symlink, dir_symlink / "mcp.json", fifo):
        with pytest.raises(McpError):
            stdio.load_trusted_mcp_file(denied, workspace=workspace)
    good.chmod(0o640)
    with pytest.raises(McpError, match="0600"):
        stdio.load_trusted_mcp_file(good, workspace=workspace)
    good.chmod(0o600)
    os.link(good, outside / "hardlink.json")
    hardlink = outside / "hardlink.json"
    with pytest.raises(McpError):
        stdio.load_trusted_mcp_file(good, workspace=workspace)
    hardlink.unlink()
    with pytest.raises(McpError, match="arguments must not point into the workspace"):
        stdio.load_trusted_mcp_file(config(args=[str(workspace / "server.py")]), workspace=workspace)


def test_trusted_loader_rejects_symlinked_or_replaced_executable(fixture_stdio: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, outside, _, config = fixture_stdio
    program = outside / "program"
    program.symlink_to(Path(sys.executable).resolve())
    with pytest.raises(McpError):
        stdio.load_trusted_mcp_file(config(command=str(program)), workspace=workspace)
    program.unlink()
    program.write_text("fixture placeholder", encoding="utf-8")
    program.chmod(0o700)
    (trusted,) = stdio.load_trusted_mcp_file(config(command=str(program)), workspace=workspace)
    changed = outside / "replacement"
    changed.write_text("different placeholder", encoding="utf-8")
    changed.chmod(0o700)
    changed.replace(program)
    monkeypatch.setattr(stdio.subprocess, "Popen", _no_spawn)
    with pytest.raises(McpError, match="changed"):
        stdio.execute_stdio_mcp(trusted, "lookup")


def test_rejects_duplicate_or_oversize_config(fixture_stdio: tuple) -> None:
    workspace, outside, _, _ = fixture_stdio
    path = outside / "mcp.json"
    for raw in ('{"servers":{},"servers":{}}', '{"servers":{}}' + " " * (64 * 1024)):
        with pytest.raises(McpError):
            stdio.load_trusted_mcp_file(_write_config(path, raw=raw), workspace=workspace)
