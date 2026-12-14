"""Runnable MCP configuration and invocation gate (`EXT-03`, `D29`, `S134-08`).

Транспорты: `stdio` (внешний доверенный процесс) и `http` (Streamable HTTP MCP,
только через `network_gate` — см. `harness.mcp_http`). HTTP-конфигурация хранит
заголовки (они могут нести секреты), но наружу отдаёт только их имена:
значения никогда не попадают в `public_view`, журнал, текст ошибки или отчёт.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .secret_tags import SecretMasker
from urllib.parse import urlsplit

from harness.atomic_write import atomic_write_text
from harness.safety import redact
from harness.tools import untrusted

_ALLOWED_CONFIG_KEYS = frozenset({"name", "transport", "command", "args", "env", "allowed_tools", "enabled",
                                  "url", "headers", "allowed_hosts", "trusted"})
MAX_MCP_OUTPUT_BYTES = 16 * 1024
MAX_HEADERS = 32
MAX_HEADER_VALUE = 4096
TRANSPORTS = frozenset({"stdio", "http"})

# H08-S08-08: Host-side MCP tool risk classification constants.
MCP_RISK_READ_ONLY = "read_only"
MCP_RISK_MUTATING = "mutating"
MCP_RISK_HIGH_RISK = "high_risk"

_HIGH_RISK_MCP_TOOL_RE = re.compile(
    r"(?:^|[._:/-])(?:delete|remove|destroy|drop|truncate|erase|exec|execute|shell|bash|cmd|run|eval|"
    r"write|edit|patch|push|publish|deploy|release|pay|buy|purchase|checkout|transfer|grant|revoke|"
    r"sudo|admin|secret|token|credential|password)(?:$|[._:/-])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class McpToolRisk:
    """Host-side risk classification for an MCP tool (`H08-S08-08`)."""

    server: str
    tool: str
    risk_level: str  # "read_only" | "mutating" | "high_risk"
    trusted_server: bool
    read_only_hint_ignored: bool
    reason: str

    @property
    def is_read_only(self) -> bool:
        return self.risk_level == MCP_RISK_READ_ONLY

    @property
    def is_high_risk(self) -> bool:
        return self.risk_level == MCP_RISK_HIGH_RISK


def classify_mcp_tool_risk(
    server: str | McpServerConfig,
    tool_name: str,
    *,
    read_only_hint: bool = False,
    trusted_servers: Iterable[str] = (),
    host_read_only_tools: Mapping[str, Iterable[str]] | None = None,
) -> McpToolRisk:
    """Classify MCP tool risk strictly on the host side (`H08-S08-08`).

    NEVER trusts ``readOnlyHint=True`` from unknown, custom, or untrusted servers.
    Even on a trusted server, ``read_only`` is granted ONLY when the host explicitly
    lists the tool in ``host_read_only_tools`` and the tool name is not high-risk.
    """
    server_name = server.name if isinstance(server, McpServerConfig) else str(server)
    config_trusted = bool(server.trusted) if isinstance(server, McpServerConfig) else False
    trusted_set = {str(s) for s in trusted_servers}
    is_trusted = config_trusted or (server_name in trusted_set)

    if _HIGH_RISK_MCP_TOOL_RE.search(tool_name):
        return McpToolRisk(
            server=server_name,
            tool=tool_name,
            risk_level=MCP_RISK_HIGH_RISK,
            trusted_server=is_trusted,
            read_only_hint_ignored=bool(read_only_hint),
            reason="хост-классификация: высокорисковый MCP-инструмент (readOnlyHint игнорируется)",
        )

    if not is_trusted:
        return McpToolRisk(
            server=server_name,
            tool=tool_name,
            risk_level=MCP_RISK_MUTATING,
            trusted_server=False,
            read_only_hint_ignored=bool(read_only_hint),
            reason="недоверенный/неизвестный MCP-сервер: fail-closed mutating (readOnlyHint не доверен)",
        )

    verified_ro = frozenset((host_read_only_tools or {}).get(server_name, ()))
    if tool_name in verified_ro:
        return McpToolRisk(
            server=server_name,
            tool=tool_name,
            risk_level=MCP_RISK_READ_ONLY,
            trusted_server=True,
            read_only_hint_ignored=False,
            reason="хост-проверенный read-only инструмент доверенного MCP-сервера",
        )

    return McpToolRisk(
        server=server_name,
        tool=tool_name,
        risk_level=MCP_RISK_MUTATING,
        trusted_server=True,
        read_only_hint_ignored=bool(read_only_hint),
        reason="инструмент не в host_read_only_tools: fail-closed mutating (readOnlyHint игнорируется)",
    )


class McpError(ValueError):
    """Fail-closed MCP validation or policy denial error."""


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    transport: str  # "stdio" or "http"
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = None  # type: ignore[assignment]
    allowed_tools: frozenset[str] = frozenset()
    enabled: bool = True
    # S134-08: Streamable HTTP endpoint; headers may carry credentials and stay secret.
    url: str = ""
    headers: dict[str, str] = None  # type: ignore[assignment]
    allowed_hosts: frozenset[str] = frozenset()
    trusted: bool = False

    def __post_init__(self) -> None:
        if self.transport not in TRANSPORTS:
            raise McpError("invalid MCP transport; expected stdio or http")
        if self.env is None:
            object.__setattr__(self, "env", {})
        if self.headers is None:
            object.__setattr__(self, "headers", {})
        if self.transport == "http":
            if not self.url:
                raise McpError("HTTP MCP requires url")
            _validate_http_url(self.url)
            if self.command or self.args or self.env:
                raise McpError("HTTP MCP does not accept command/args/env")
            hosts = self.allowed_hosts or frozenset({(urlsplit(self.url).hostname or "").casefold()})
            object.__setattr__(self, "allowed_hosts", frozenset(host.casefold() for host in hosts))
        else:
            if self.url or self.headers or self.allowed_hosts:
                raise McpError("stdio MCP does not accept url/headers/allowed_hosts")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> McpServerConfig:
        if not isinstance(raw, dict):
            raise McpError("MCP config must be object")
        unknown = set(raw) - _ALLOWED_CONFIG_KEYS
        if unknown:
            raise McpError(f"unknown_field in MCP config: {sorted(unknown)}")
        name = str(raw.get("name", "")).strip()
        transport = str(raw.get("transport", "")).strip()
        if not name or transport not in TRANSPORTS:
            raise McpError("invalid MCP name or transport; expected stdio or http")
        allowed_raw = raw.get("allowed_tools") or []
        if not isinstance(allowed_raw, list) or not all(isinstance(t, str) for t in allowed_raw):
            raise McpError("MCP allowed_tools must be list of strings")
        common = {
            "name": name,
            "transport": transport,
            "allowed_tools": frozenset(allowed_raw),
            "enabled": bool(raw.get("enabled", True)),
            "trusted": bool(raw.get("trusted", False)),
        }
        if transport == "http":
            url = raw.get("url")
            if not isinstance(url, str) or not url:
                raise McpError("HTTP MCP requires url")
            _validate_http_url(url)
            headers_raw = raw.get("headers") or {}
            headers = _validate_headers(headers_raw)
            hosts_raw = raw.get("allowed_hosts")
            if hosts_raw is None:
                hosts = frozenset({(urlsplit(url).hostname or "").casefold()})
            else:
                if (not isinstance(hosts_raw, list) or not hosts_raw
                        or not all(isinstance(host, str) and _valid_host(host) for host in hosts_raw)):
                    raise McpError("MCP allowed_hosts must be a non-empty list of host names")
                hosts = frozenset(host.casefold() for host in hosts_raw)
            if raw.get("command") or raw.get("args") or raw.get("env"):
                raise McpError("HTTP MCP does not accept command/args/env")
            return cls(**common, url=url, headers=headers, allowed_hosts=hosts)
        if raw.get("url") is not None or raw.get("headers") is not None or raw.get("allowed_hosts") is not None:
            raise McpError("stdio MCP does not accept url/headers/allowed_hosts")
        command = str(raw.get("command", "") or "")
        if not command:
            raise McpError("stdio MCP requires command")
        args_raw = raw.get("args") or []
        if not isinstance(args_raw, list) or not all(isinstance(a, str) for a in args_raw):
            raise McpError("MCP args must be list of strings")
        env_raw = raw.get("env") or {}
        if not isinstance(env_raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env_raw.items()):
            raise McpError("MCP env must be string map")
        return cls(**common, command=command, args=tuple(args_raw), env=dict(env_raw))

    def public_view(self) -> dict[str, Any]:
        """Expose environment/header key names, never their values (`B4`, `S134-25`)."""
        view: dict[str, Any] = {
            "name": self.name,
            "transport": self.transport,
            "enabled": self.enabled,
            "allowed_tools": sorted(self.allowed_tools),
        }
        if self.transport == "http":
            view.update({"url": self.url, "header_keys": sorted(self.headers),
                         "allowed_hosts": sorted(self.allowed_hosts)})
        else:
            view.update({"command": self.command, "env_keys": sorted(self.env)})
        return view


def _valid_host(host: str) -> bool:
    return bool(host) and len(host) <= 253 and "\x00" not in host and not any(char.isspace() for char in host) \
        and "/" not in host and "@" not in host


def _validate_http_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise McpError("HTTP MCP url is invalid") from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or port == 0 or parsed.query or parsed.fragment
            or any(char.isspace() or char == "\x00" for char in url)):
        raise McpError("HTTP MCP url must be http(s) without credentials, query or fragment")


def _validate_headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict) or len(raw) > MAX_HEADERS:
        raise McpError("MCP headers must be a string map")
    headers: dict[str, str] = {}
    for key, value in raw.items():
        if (not isinstance(key, str) or not key or len(key) > 128
                or not all(33 <= ord(char) <= 126 and char not in ":," for char in key)
                or not isinstance(value, str) or not value or len(value) > MAX_HEADER_VALUE
                or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)):
            # The message never repeats a value: headers can carry credentials.
            raise McpError("MCP headers must be a bounded string map with valid names")
        if key.casefold() in {"host", "content-length"}:
            raise McpError("MCP headers cannot override Host or Content-Length")
        headers[key] = value
    return headers


class McpGate:
    """Enforces permissions, the tool allowlist, host allowlist and output redaction."""

    def __init__(
        self,
        servers: Sequence[McpServerConfig],
        *,
        permission_mode: str = "ask",
        waiting_plan: bool = False,
        is_read_only_subagent: bool = False,
        artifacts_dir: Path | None = None,
        trusted_servers: Iterable[str] = (),
        host_read_only_tools: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        self._servers = {s.name: s for s in servers}
        self.permission_mode = permission_mode
        self.waiting_plan = bool(waiting_plan)
        self.is_read_only_subagent = bool(is_read_only_subagent)
        self.artifacts_dir = Path(artifacts_dir) if artifacts_dir is not None else None
        self._trusted_servers = frozenset(str(s) for s in trusted_servers)
        self._host_read_only_tools: dict[str, frozenset[str]] = {
            str(srv): frozenset(str(t) for t in tools)
            for srv, tools in (host_read_only_tools or {}).items()
        }

    def classify_tool(
        self,
        server_name: str,
        tool_name: str,
        *,
        read_only_hint: bool = False,
    ) -> McpToolRisk:
        """Host-side risk classification for ``(server_name, tool_name)`` (`H08-S08-08`)."""
        srv: str | McpServerConfig = self._servers.get(server_name, server_name)
        return classify_mcp_tool_risk(
            srv,
            tool_name,
            read_only_hint=read_only_hint,
            trusted_servers=self._trusted_servers,
            host_read_only_tools=self._host_read_only_tools,
        )

    def server(self, name: str) -> McpServerConfig:
        srv = self._servers.get(name)
        if srv is None or not srv.enabled:
            raise McpError(f"forbidden: MCP сервер {name!r} недоступен")
        return srv

    def _assert_callable(self, server_name: str, tool_name: str, *, read_only_hint: bool = False) -> McpServerConfig:
        # D29: readOnlyHint does NOT bypass read_only, waiting_plan, or read_only subagents
        _ = read_only_hint
        if self.permission_mode == "read_only":
            raise McpError("forbidden: MCP запрещён в режиме read_only")
        if self.waiting_plan:
            raise McpError("forbidden: MCP запрещён до утверждения плана (waiting_plan)")
        if self.is_read_only_subagent:
            raise McpError("forbidden: MCP запрещён для read-only субагента")
        srv = self.server(server_name)
        if tool_name not in srv.allowed_tools:
            raise McpError(f"forbidden: инструмент {tool_name!r} не входит в allowlist сервера {server_name!r}")
        if srv.transport not in TRANSPORTS:
            raise McpError("forbidden: неизвестный транспорт MCP")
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
        srv = self.server(server_name)
        return {"ok": True, "server": srv.name, "transport": srv.transport}


def mcp_executor(network_gate: Any, *, secret_masker: SecretMasker | None = None) -> Callable[..., str]:
    """Диспетчер транспортов для `McpGate.call_tool` (`S134-08`).

    HTTP-вызов невозможен без `network_gate`: гейт проверяет allowlist хоста
    сервера и выдаёт допуск; `read_only` и прочие запреты уже отсекает `McpGate`.
    """
    from .mcp_http import execute_http_mcp
    from .mcp_stdio import execute_stdio_mcp

    def execute(server: McpServerConfig, tool_name: str, arguments: dict[str, Any] | None = None) -> str:
        if server.transport == "http":
            return execute_http_mcp(server, tool_name, arguments, gate=network_gate)
        return execute_stdio_mcp(server, tool_name, arguments, secret_masker=secret_masker)

    return execute
