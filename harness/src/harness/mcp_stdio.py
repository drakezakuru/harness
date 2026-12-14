"""One-shot Linux stdio MCP for explicitly selected owner configuration.

This is a transport, not a sandbox or an authorization policy. Invoke through
McpGate; only the loader below may supply configurations to this executor.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.mcp import McpError, McpServerConfig

from .plugins_store import enabled, load_patterns, workspace_root
from .secret_paths import is_secret_path
from .secret_tags import RestoreRefused, SecretMasker

_MAX_FILE_BYTES = 64 * 1024
_MAX_SERVERS = 32
_MAX_ARGS = 32
_MAX_ARG_BYTES = 4096
_MAX_TOOLS = 128
_MAX_STDOUT_BYTES = 128 * 1024
_TIMEOUT_S = 10.0
_REAP_TIMEOUT_S = 2.0
_PROTOCOL = "2025-11-25"
_PROTOCOL_VERSIONS = {_PROTOCOL, "2025-06-18", "2025-03-26", "2024-11-05"}
_SERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_FIELDS = frozenset({"name", "transport", "command", "args", "allowed_tools", "enabled",
                     "url", "headers", "allowed_hosts", "memory_limit_mb", "cpu_limit_seconds"})
DEFAULT_MEMORY_LIMIT_MB = 512
DEFAULT_CPU_LIMIT_SECONDS = 30


@dataclass(frozen=True)
class McpResourceLimits:
    """H08-S09-08: Configurable POSIX resource limits for local stdio MCP child processes."""

    memory_limit_mb: int | None = DEFAULT_MEMORY_LIMIT_MB
    cpu_limit_seconds: int | None = DEFAULT_CPU_LIMIT_SECONDS


def _validate_positive_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value <= 0:
        raise McpError(f"Invalid MCP {name}: expected positive integer.")
    return value


def build_rlimit_preexec(
    *,
    memory_limit_mb: int | None = None,
    cpu_limit_seconds: int | None = None,
    _resource_module: Any = None,
    _os_name: str | None = None,
) -> Callable[[], None] | None:
    """H08-S09-08: Build a POSIX ``preexec_fn`` applying ``RLIMIT_AS`` and ``RLIMIT_CPU``.

    Returns ``None`` on non-POSIX platforms or when the ``resource`` module is
    unavailable (clean fallback without raising).
    """
    mem_mb = _validate_positive_int(memory_limit_mb, "memory_limit_mb")
    cpu_s = _validate_positive_int(cpu_limit_seconds, "cpu_limit_seconds")
    if mem_mb is None and cpu_s is None:
        return None

    effective_os = os.name if _os_name is None else _os_name
    if effective_os != "posix":
        return None

    res = _resource_module
    if res is None:
        try:
            import resource as res  # type: ignore[no-redef]
        except ImportError:
            return None

    rlim_inf = getattr(res, "RLIM_INFINITY", -1)

    def _apply_rlimits() -> None:
        if mem_mb is not None and hasattr(res, "RLIMIT_AS"):
            target_bytes = mem_mb * 1024 * 1024
            try:
                _soft, hard = res.getrlimit(res.RLIMIT_AS)
                if hard != rlim_inf and target_bytes > hard:
                    target_bytes = hard
                res.setrlimit(res.RLIMIT_AS, (target_bytes, target_bytes))
            except (OSError, ValueError):
                pass
        if cpu_s is not None and hasattr(res, "RLIMIT_CPU"):
            target_cpu = cpu_s
            try:
                _soft, hard = res.getrlimit(res.RLIMIT_CPU)
                if hard != rlim_inf and target_cpu > hard:
                    target_cpu = hard
                res.setrlimit(res.RLIMIT_CPU, (target_cpu, target_cpu))
            except (OSError, ValueError):
                pass

    return _apply_rlimits


@dataclass(frozen=True)
class _TrustedStdioConfig(McpServerConfig):
    _executable_identity: tuple[int, int, int] = field(default=(0, 0, 0), repr=False)
    _memory_limit_mb: int | None = field(default=None, repr=False)
    _cpu_limit_seconds: int | None = field(default=None, repr=False)


def _require_platform() -> None:
    if sys.platform != "linux" or not Path("/proc/self/fd").is_dir():
        raise McpError("Trusted stdio MCP requires Linux with procfs.")


def _require_waitable_children() -> None:
    # SIG_IGN may auto-reap the leader, in which case the numeric group ID
    # would no longer be reserved for cleanup. The Sidecar owns its children.
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise McpError("Trusted stdio MCP requires normal child process reaping.")


def _absolute_external(raw: str | Path, workspace: Path) -> Path:
    path = Path(raw)
    if (path.anchor != "/" or not path.name or ".." in path.parts or "\0" in str(path)
            or path.is_relative_to(workspace)):
        raise McpError("Trusted MCP paths must be absolute and outside the workspace.")
    return path


def _open_absolute(path: Path) -> int:
    """Pin a node by fd; never open an unverified device or follow a symlink."""
    dir_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    current = os.open("/", dir_flags)
    try:
        for part in path.parts[1:-1]:
            next_fd = os.open(part, dir_flags, dir_fd=current)
            os.close(current)
            current = next_fd
            info = os.fstat(current)
            if (info.st_uid not in (0, os.geteuid())
                    or (info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not info.st_mode & stat.S_ISVTX)):
                raise McpError("Trusted MCP paths require owner-controlled directory components.")
        return os.open(path.name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
    finally:
        os.close(current)


def _executable_identity(fd: int) -> tuple[int, int, int]:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid()) or info.st_nlink != 1
            or not (info.st_mode & stat.S_IXUSR)
            or info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_IWGRP | stat.S_IWOTH)):
        raise McpError("Trusted MCP executable must be a private or system-owned executable regular file.")
    return info.st_dev, info.st_ino, info.st_ctime_ns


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


def _read_config(path: Path) -> bytes:
    fd = _open_absolute(path)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size > _MAX_FILE_BYTES):
            raise McpError("Trusted MCP config must be an owner-owned regular file with mode 0600.")
        with Path(f"/proc/self/fd/{fd}").open("rb") as stream:
            data = stream.read(_MAX_FILE_BYTES + 1)
        after = os.fstat(fd)
        if len(data) > _MAX_FILE_BYTES or after.st_ctime_ns != before.st_ctime_ns or after.st_size != len(data):
            raise McpError("Trusted MCP config changed while reading or exceeds the size limit.")
        return data
    finally:
        os.close(fd)


def _read_server(name: str, entry: Any, workspace: Path) -> McpServerConfig:
    if (not _SERVER_NAME.fullmatch(name) or not isinstance(entry, dict) or set(entry) - _FIELDS
            or entry.get("name", name) != name or type(entry.get("enabled", True)) is not bool):
        raise McpError("Invalid trusted MCP server definition; only fixed argv and tool allowlists are supported.")
    if entry.get("transport") == "http":
        # S134-08: the same owner-controlled 0600 file may declare a Streamable HTTP
        # server. Header values stay in memory (public_view exposes names only).
        try:
            return McpServerConfig.from_dict({**entry, "name": name})
        except McpError as exc:
            raise McpError(f"Invalid trusted HTTP MCP server definition: {exc}") from None
    if entry.get("transport") != "stdio" or not isinstance(entry.get("command"), str):
        raise McpError("Invalid trusted stdio MCP server definition; only fixed argv and tool allowlists are supported.")
    if any(key in entry for key in ("url", "headers", "allowed_hosts")):
        raise McpError("stdio MCP does not accept url/headers/allowed_hosts")
    command = _absolute_external(entry["command"], workspace)
    args, tools = entry.get("args", []), entry.get("allowed_tools", [])
    if (not isinstance(args, list) or len(args) > _MAX_ARGS
            or not all(isinstance(arg, str) and "\0" not in arg and len(arg.encode("utf-8")) <= _MAX_ARG_BYTES for arg in args)
            or not isinstance(tools, list) or len(tools) > _MAX_TOOLS
            or not all(isinstance(tool, str) and _TOOL_NAME.fullmatch(tool) for tool in tools)):
        raise McpError("Invalid fixed arguments or tool allowlist in trusted MCP config.")
    # Lexically reject explicit absolute workspace arguments as well. Arguments
    # remain opaque, owner-selected data: do not resolve or interpret patterns.
    if any(Path(arg).is_absolute() and Path(os.path.normpath(arg)).is_relative_to(workspace) for arg in args):
        raise McpError("Trusted MCP arguments must not point into the workspace.")
    memory_limit_mb = _validate_positive_int(entry.get("memory_limit_mb"), "memory_limit_mb")
    cpu_limit_seconds = _validate_positive_int(entry.get("cpu_limit_seconds"), "cpu_limit_seconds")
    fd = _open_absolute(command)
    try:
        identity = _executable_identity(fd)
    finally:
        os.close(fd)
    return _TrustedStdioConfig(name=name, transport="stdio", command=str(command), args=tuple(args),
                               allowed_tools=frozenset(tools), enabled=entry.get("enabled", True),
                               _executable_identity=identity,
                               _memory_limit_mb=memory_limit_mb,
                               _cpu_limit_seconds=cpu_limit_seconds)


def _trusted_profile(path: Path, *, workspace: Path) -> tuple[dict[str, Any], str]:
    """Read owner-selected data only. Do not resolve or execute a configured command."""
    _require_platform()
    if is_secret_path(str(path)):
        raise McpError("Invalid trusted MCP profile path.")
    raw = _read_config(_absolute_external(path, workspace))
    data = _json(raw)
    if not isinstance(data, dict) or set(data) != {"servers"} or not isinstance(data["servers"], dict):
        raise McpError("Trusted MCP config requires a named servers object.")
    if len(data["servers"]) > _MAX_SERVERS:
        raise McpError("Trusted MCP config has too many servers.")
    return data["servers"], hashlib.sha256(raw).hexdigest()


def load_trusted_mcp_file(path: Path, *, workspace: Path) -> tuple[McpServerConfig, ...]:
    """Read the explicit `--trusted-mcp-file` for this workspace; never auto-discover it.

    Supports both transports: `stdio` (verified executable) and `http` (S134-08,
    executed only through the network gate).
    """
    try:
        workspace = workspace_root(workspace)
        patterns = load_patterns(workspace)
        servers, _ = _trusted_profile(path, workspace=workspace)
        return tuple(_read_server(name, entry, workspace) for name, entry in sorted(servers.items())
                     if enabled(name, patterns))
    except McpError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise McpError("Cannot read a valid trusted MCP configuration.") from None


class _Stdio:
    def __init__(self, proc: subprocess.Popen[bytes], deadline: float) -> None:
        assert proc.stdin is not None and proc.stdout is not None
        self.stdin = proc.stdin.fileno()
        self.stdout = proc.stdout.fileno()
        os.set_blocking(self.stdin, False)
        os.set_blocking(self.stdout, False)
        self.deadline = deadline
        self.buffer = bytearray()
        self.total_bytes = 0

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise McpError("MCP stdio session timed out.")
        return remaining

    def _wait(self, fd: int, event: int) -> None:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, event)
            while not selector.select(self._remaining()):
                pass

    def send(self, message: dict[str, Any]) -> None:
        data = memoryview(json.dumps({"jsonrpc": "2.0", **message}, separators=(",", ":")).encode("ascii") + b"\n")
        while data:
            self._wait(self.stdin, selectors.EVENT_WRITE)
            try:
                data = data[os.write(self.stdin, data):]
            except BlockingIOError:
                continue

    def _read_message(self) -> dict[str, Any]:
        while True:
            self._remaining()
            newline = self.buffer.find(b"\n")
            if newline != -1:
                raw = bytes(self.buffer[:newline])
                del self.buffer[:newline + 1]
                break
            self._wait(self.stdout, selectors.EVENT_READ)
            try:
                chunk = os.read(self.stdout, min(8192, _MAX_STDOUT_BYTES - self.total_bytes + 1))
            except BlockingIOError:
                continue
            if not chunk:
                raise McpError("MCP stdio server closed before its JSON-RPC reply.")
            self.total_bytes += len(chunk)
            if self.total_bytes > _MAX_STDOUT_BYTES:
                raise McpError("MCP stdio reply exceeds the output limit.")
            self.buffer.extend(chunk)
        try:
            message = _json(raw)
        except (ValueError, RecursionError):
            raise McpError("MCP stdio server returned invalid JSON-RPC.") from None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise McpError("MCP stdio server returned invalid JSON-RPC.")
        return message

    def result(self, expected_id: str) -> dict[str, Any]:
        while True:
            message = self._read_message()
            if ("id" not in message and isinstance(message.get("method"), str)
                    and message["method"].startswith("notifications/")
                    and not {"result", "error"} & message.keys()):
                continue  # Notifications have no authority and need no reply.
            if "method" in message or message.get("id") != expected_id:
                raise McpError("MCP stdio server returned an unexpected JSON-RPC reply.")
            result = message.get("result")
            if "error" in message or not isinstance(result, dict):
                raise McpError("MCP stdio request failed.")
            return result


def _initialize(transport: _Stdio) -> None:
    request_id = secrets.token_hex(16)
    transport.send({"id": request_id, "method": "initialize", "params": {
        "protocolVersion": _PROTOCOL, "capabilities": {}, "clientInfo": {"name": "Sqwidix", "version": "1"},
    }})
    result = transport.result(request_id)
    version, capabilities, info = result.get("protocolVersion"), result.get("capabilities"), result.get("serverInfo")
    if (not isinstance(version, str) or version not in _PROTOCOL_VERSIONS or not isinstance(capabilities, dict)
            or not isinstance(capabilities.get("tools"), dict) or not isinstance(info, dict)
            or not all(isinstance(info.get(k), str) and info[k] for k in ("name", "version"))):
        raise McpError("MCP stdio server did not negotiate a supported tools session.")
    transport.send({"method": "notifications/initialized"})


def _call(transport: _Stdio, tool_name: str, arguments: dict[str, Any] | None) -> str:
    request_id = secrets.token_hex(16)
    transport.send({"id": request_id, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments if arguments is not None else {}}})
    result = transport.result(request_id)
    content = result.get("content")
    if (not isinstance(content, list) or not all(isinstance(item, dict) and isinstance(item.get("type"), str) for item in content)
            or type(result.get("isError", False)) is not bool):
        raise McpError("MCP stdio tool returned an invalid result.")
    if result.get("isError"):
        raise McpError("MCP stdio tool reported an error.")
    try:
        return json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8").decode("utf-8")
    except (ValueError, RecursionError):
        raise McpError("MCP stdio tool returned an invalid result.") from None


def _stop(proc: subprocess.Popen[bytes]) -> None:
    try:
        # Signal before poll/wait; the unreaped session leader reserves its PID/PGID.
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError as exc:
        if not isinstance(exc, ProcessLookupError):
            raise McpError("Cannot stop the owned MCP stdio process group.") from None
    finally:
        try:
            proc.wait(timeout=_REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise McpError("Cannot reap the MCP stdio session within the cleanup limit.") from None
        finally:
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    pipe.close()


def execute_stdio_mcp(
    server: McpServerConfig,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    memory_limit_mb: int | None = None,
    cpu_limit_seconds: int | None = None,
    secret_masker: SecretMasker | None = None,
) -> str:
    """McpGate executor; only an approved tool name reaches one fresh server session."""
    _require_platform()
    _require_waitable_children()
    if (not isinstance(server, _TrustedStdioConfig) or server.transport != "stdio" or not server.enabled
            or server.env or not isinstance(tool_name, str)
            or tool_name not in server.allowed_tools):
        raise McpError("Trusted stdio MCP server or tool is not enabled and allowlisted.")
    masker = secret_masker if secret_masker is not None else SecretMasker()
    try:
        arguments = masker.restore_args(arguments, destination=server.name, tool=tool_name)
    except RestoreRefused:
        raise McpError("MCP argument secret restoration was refused.") from None
    effective_mem = (
        memory_limit_mb
        if memory_limit_mb is not None
        else (server._memory_limit_mb if server._memory_limit_mb is not None else DEFAULT_MEMORY_LIMIT_MB)
    )
    effective_cpu = (
        cpu_limit_seconds
        if cpu_limit_seconds is not None
        else (server._cpu_limit_seconds if server._cpu_limit_seconds is not None else DEFAULT_CPU_LIMIT_SECONDS)
    )
    preexec_fn = build_rlimit_preexec(
        memory_limit_mb=effective_mem,
        cpu_limit_seconds=effective_cpu,
    )
    deadline = time.monotonic() + _TIMEOUT_S
    try:
        fd = _open_absolute(Path(server.command))
        try:
            if _executable_identity(fd) != server._executable_identity:
                raise McpError("Trusted MCP executable changed after configuration was loaded.")
            proc = subprocess.Popen(
                (server.command, *server.args), executable=f"/proc/self/fd/{fd}", cwd="/",
                env={"PATH": os.defpath, "LANG": "C"}, shell=False, close_fds=True, pass_fds=(fd,),
                start_new_session=True, preexec_fn=preexec_fn,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            try:
                transport = _Stdio(proc, deadline)
                _initialize(transport)
                return masker.scrub_text(_call(transport, tool_name, arguments))
            finally:
                _stop(proc)
        finally:
            os.close(fd)
    except (OSError, subprocess.SubprocessError):
        raise McpError("MCP stdio process or transport failed.") from None
