"""Runnable stdio MCP configuration and invocation gate (`EXT-03`, `D29`)."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harness.atomic_write import atomic_write_text
from harness.safety import redact
from harness.tools import untrusted

if TYPE_CHECKING:
    from harness.network_gate import NetworkGate

_ALLOWED_CONFIG_KEYS = frozenset({"name", "transport", "command", "args", "env", "allowed_tools", "enabled"})
_HTTP_PROBE_ONLY = "HTTP MCP is probe only; only stdio can run MCP tools."
_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL")
MAX_MCP_OUTPUT_BYTES = 16 * 1024


class McpError(ValueError):
    """Fail-closed MCP validation or policy denial error."""


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    transport: str  # only "stdio" is runnable
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = None  # type: ignore[assignment]
    allowed_tools: frozenset[str] = frozenset()
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.transport == "http":
            raise McpError(_HTTP_PROBE_ONLY)
        if self.transport != "stdio":
            raise McpError("invalid MCP transport; expected stdio")
        if self.env is None:
            object.__setattr__(self, "env", {})

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> McpServerConfig:
        if not isinstance(raw, dict):
            raise McpError("MCP config must be object")
        transport = str(raw.get("transport", "")).strip()
        if transport == "http" or "url" in raw or "headers" in raw:
            raise McpError(_HTTP_PROBE_ONLY)
        unknown = set(raw) - _ALLOWED_CONFIG_KEYS
        if unknown:
            raise McpError(f"unknown_field in MCP config: {sorted(unknown)}")
        name = str(raw.get("name", "")).strip()
        if not name or transport != "stdio":
            raise McpError("invalid MCP name or transport; expected stdio")
        command = str(raw.get("command", "") or "")
        if not command:
            raise McpError("stdio MCP requires command")
        args_raw = raw.get("args") or []
        if not isinstance(args_raw, list) or not all(isinstance(a, str) for a in args_raw):
            raise McpError("MCP args must be list of strings")
        env_raw = raw.get("env") or {}
        if not isinstance(env_raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env_raw.items()):
            raise McpError("MCP env must be string map")
        allowed_raw = raw.get("allowed_tools") or []
        if not isinstance(allowed_raw, list) or not all(isinstance(t, str) for t in allowed_raw):
            raise McpError("MCP allowed_tools must be list of strings")
        return cls(
            name=name,
            transport=transport,
            command=command,
            args=tuple(args_raw),
            env=dict(env_raw),
            allowed_tools=frozenset(allowed_raw),
            enabled=bool(raw.get("enabled", True)),
        )

    def public_view(self) -> dict[str, Any]:
        """Expose environment key names, not their values (`B4`)."""
        return {
            "name": self.name,
            "transport": self.transport,
            "command": self.command,
            "env_keys": sorted(self.env),
            "allowed_tools": sorted(self.allowed_tools),
            "enabled": self.enabled,
        }


def clean_mcp_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Start from minimal allowlisted env, never leaking parent host credentials (`B4`)."""
    env = {k: v for k in _ENV_ALLOWLIST if (v := os.environ.get(k)) is not None}
    env.setdefault("PATH", "/usr/bin:/bin")
    if extra:
        env.update(extra)
    return env


class McpGate:
    """Enforces stdio transport, permissions, the tool allowlist and output redaction."""

    def __init__(
        self,
        servers: Sequence[McpServerConfig],
        *,
        permission_mode: str = "ask",
        waiting_plan: bool = False,
        is_read_only_subagent: bool = False,
        network_mode: str = "denied",
        network_gate: NetworkGate | None = None,
        artifacts_dir: Path | None = None,
    ) -> None:
        self._servers = {s.name: s for s in servers}
        self.permission_mode = permission_mode
        self.waiting_plan = bool(waiting_plan)
        self.is_read_only_subagent = bool(is_read_only_subagent)
        self.network_mode = network_mode
        self.network_gate = network_gate
        self.artifacts_dir = Path(artifacts_dir) if artifacts_dir is not None else None

    def _assert_callable(self, server_name: str, tool_name: str, *, read_only_hint: bool = False) -> McpServerConfig:
        # D29: readOnlyHint does NOT bypass read_only, waiting_plan, or read_only subagents
        _ = read_only_hint
        if self.permission_mode == "read_only":
            raise McpError("forbidden: MCP запрещён в режиме read_only")
        if self.waiting_plan:
            raise McpError("forbidden: MCP запрещён до утверждения плана (waiting_plan)")
        if self.is_read_only_subagent:
            raise McpError("forbidden: MCP запрещён для read-only субагента")
        srv = self._servers.get(server_name)
        if srv is None or not srv.enabled:
            raise McpError(f"forbidden: MCP сервер {server_name!r} недоступен")
        if tool_name not in srv.allowed_tools:
            raise McpError(f"forbidden: инструмент {tool_name!r} не входит в allowlist сервера {server_name!r}")
        if srv.transport != "stdio":
            raise McpError(_HTTP_PROBE_ONLY)
        return srv

    def call_tool(
        self,
        server_name: str,
        tool_name: str,
        executor: Callable[..., str],
        *,
        read_only_hint: bool = False,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        srv = self._assert_callable(server_name, tool_name, read_only_hint=read_only_hint)
        if arguments is not None and not isinstance(arguments, dict):
            raise McpError("MCP arguments must be an object.")
        result = executor(srv, tool_name) if arguments is None else executor(srv, tool_name, arguments)
        raw = redact(str(result))
        encoded = raw.encode("utf-8", errors="replace")
        if len(encoded) > MAX_MCP_OUTPUT_BYTES:
            preview = encoded[: MAX_MCP_OUTPUT_BYTES - 256].decode("utf-8", errors="ignore")
            art_note = ""
            if self.artifacts_dir is not None:
                self.artifacts_dir.mkdir(parents=True, exist_ok=True)
                art_name = f"mcp-{uuid.uuid4().hex[:10]}.txt"
                atomic_write_text(self.artifacts_dir / art_name, raw, mode=0o600, create_parents=True)
                art_note = f"\n[artifact_id: {art_name}]"
            return untrusted(f"mcp:{server_name}/{tool_name}", preview + art_note)
        return untrusted(f"mcp:{server_name}/{tool_name}", raw)

    def test_connection(self, server_name: str, *, native_confirmed: bool) -> dict[str, Any]:
        if not native_confirmed:
            raise McpError("forbidden: mcp.testConnection требует native подтверждения")
        srv = self._servers.get(server_name)
        if srv is None:
            raise McpError(f"неизвестный MCP сервер: {server_name!r}")
        if srv.transport != "stdio":
            raise McpError(_HTTP_PROBE_ONLY)
        return {"ok": True, "server": srv.name, "transport": "stdio"}
