"""One-shot workspace settings operations for the trusted desktop host.

The host binds the workspace and handles native confirmation. Repository files
are data, not a source of permissions or credentials for this process.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
import queue
import re
import socket
import ssl
import stat
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, BinaryIO, TextIO
from urllib.parse import SplitResult, urlsplit

from harness.atomic_write import ConflictError, atomic_write_bytes, safe_open_read_bytes
from harness.commands import ProjectCommand, load_project_commands, render_command_preview
from harness.cycle import folder_token_for
from harness.desktop_contract import NAME_RE, safe_rel_path
from harness.hooks import VALID_HOOK_EVENTS
from harness.mcp import McpError, McpServerConfig
from harness.network_gate import NetworkDeniedError, resolve_and_validate_public_ip
from harness.port import ToolError
from harness.project_memory import ProjectMemoryStore
from harness.safety import redact
from harness.skills_progressive import MAX_SKILL_BYTES, SkillsProgressiveIndex
from harness.subagent_registry import MAX_ROLE_BYTES, SubagentRegistry, default_registry, validate_custom_role_markdown

_SECTIONS = ("skills", "hooks", "mcp", "subagents", "data-memory")
_MAX_CONFIG_BYTES = 128 * 1024
_MAX_FACTS_BYTES = 1024 * 1024
_MAX_FACTS = 200
_MAX_ARGS_BYTES = 16_000  # RPC permits up to 4,000 characters, including non-ASCII.
_MAX_PREVIEW_BYTES = 256 * 1024
_PROBE_TIMEOUT = 6.0
_PROBE_MAX_BYTES = 64 * 1024
_MCP_VERSION = "2025-11-25"
_MCP_VERSIONS = frozenset({_MCP_VERSION, "2025-06-18", "2025-03-26"})
_NAME_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")


class WorkspaceError(ValueError):
    """Controlled bridge failure; message and codes must not contain raw input."""

    def __init__(self, message: str, *, category: str = "invalid_request",
                 code: str = "invalid_param", exit_code: int = 2) -> None:
        super().__init__(message)
        self.category = category
        self.code = code
        self.exit_code = exit_code


def _unavailable(message: str) -> WorkspaceError:
    return WorkspaceError(message, category="unavailable", code="unavailable", exit_code=4)


def _network_denied() -> WorkspaceError:
    return WorkspaceError("MCP probe requires a public HTTPS endpoint without URL credentials, query, or fragment.",
                          category="forbidden", code="network_denied")


def _probe_failed(message: str) -> WorkspaceError:
    return WorkspaceError(message, category="unavailable", code="mcp_probe_failed", exit_code=4)


def _root(path: Path, *, missing_ok: bool = False) -> Path:
    root = Path(path)
    try:
        if not root.is_absolute() or ".." in root.parts:
            raise WorkspaceError("An absolute workspace or state directory is required.")
        if not stat.S_ISDIR(root.lstat().st_mode) or root.resolve(strict=True) != root:
            raise WorkspaceError("The workspace or state directory must be a real directory.")
    except FileNotFoundError:
        if not missing_ok:
            raise WorkspaceError("The workspace directory does not exist.") from None
    except (OSError, RuntimeError):
        raise _unavailable("The workspace or state directory is unavailable.") from None
    return root


def _scoped_entry(root: Path, *parts: str, directory: bool = False) -> Path | None:
    """Reject links, special files and mount crossings before invoking domain loaders."""
    try:
        device = root.lstat().st_dev
        path = root
        for i, part in enumerate(parts):
            path = path / part
            info = path.lstat()
            wants_dir = directory or i < len(parts) - 1
            if info.st_dev != device or not (
                stat.S_ISDIR(info.st_mode) if wants_dir else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            ):
                raise _unavailable("Workspace settings path is not a safe file or directory.")
        return path
    except FileNotFoundError:
        return None
    except OSError:
        raise _unavailable("Workspace settings path is unavailable.") from None


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json_config(workspace: Path, name: str) -> tuple[dict[str, Any], str]:
    if _scoped_entry(workspace, ".harness", name) is None:
        return {}, ""
    try:
        raw, digest, _ = safe_open_read_bytes(workspace, f".harness/{name}", max_bytes=_MAX_CONFIG_BYTES)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object_pairs)
        if not isinstance(data, dict):
            raise ValueError("expected JSON object")
    except (ValueError, RecursionError, ToolError, OSError):
        raise WorkspaceError("Invalid or unreadable workspace settings configuration.") from None
    return data, digest


def _skills(workspace: Path) -> list[dict[str, Any]]:
    root = _scoped_entry(workspace, ".harness", "skills", directory=True)
    if root is None:
        return []
    try:
        index = SkillsProgressiveIndex([root])
        items = []
        for name in index.names():
            # The progressive index's public prompt view is intentionally unstructured.
            # Use its entries here instead of reparsing prompt text or opening skill bodies in the UI.
            entry = index._entries[name]
            rel = Path(".harness", "skills", entry.rel_path)
            _, digest, _ = safe_open_read_bytes(workspace, rel, max_bytes=MAX_SKILL_BYTES)
            items.append({"name": name, "description": redact(entry.description), "sha256": digest, "trusted": False})
        return items
    except (ValueError, ToolError, OSError):
        raise _unavailable("Cannot read the workspace skill index.") from None


def _hooks(workspace: Path) -> list[dict[str, Any]]:
    data, digest = _json_config(workspace, "hooks.json")
    rows = data.get("hooks", [])
    if not isinstance(rows, list):
        raise WorkspaceError("Workspace hooks must be a list of hook definitions.")
    items = []
    for i, row in enumerate(rows):
        # The current renderer has no PermissionRequest item; PostCompact is not a runtime hook.
        if not isinstance(row, dict) or row.get("event") not in VALID_HOOK_EVENTS or row["event"] == "PermissionRequest":
            continue
        matcher = row.get("matcher")
        items.append({"id": f"hook-{i + 1}", "event": row["event"],
                      "matcher": redact(matcher)[:256] if isinstance(matcher, str) else "*",
                      "sha256": digest, "trusted": False, "onError": "block"})
    return items


def _registry(workspace: Path) -> SubagentRegistry:
    if _scoped_entry(workspace, ".harness", "roles", directory=True) is None:
        return default_registry()
    return default_registry(workspace)


def _subagents(workspace: Path) -> list[dict[str, Any]]:
    # S139-02: the role markdown now activates inject_agents_md; the UI reports the real flag.
    return [{"name": spec.name, "description": redact(spec.description), "model": redact(spec.model or ""),
             "readOnly": spec.read_only, "injectAgentsMd": spec.inject_agents_md, "prompt": redact(spec.prompt)}
            for spec in _registry(workspace).list_all()]


def _memory(workspace: Path, state_dir: Path | None) -> list[dict[str, Any]]:
    if state_dir is None:
        return []
    state_dir = _root(state_dir, missing_ok=True)
    token_hex = folder_token_for(workspace).split(":", 1)[1]
    path = _scoped_entry(state_dir, "project-memory", token_hex, "facts.json")
    if path is None:
        return []
    try:
        if path.lstat().st_size > _MAX_FACTS_BYTES:
            raise _unavailable("The workspace fact store exceeds the read limit.")
        # The exact storage directory comes from trusted host state, never from repository config.
        store = ProjectMemoryStore(workspace, path.parent)
        items = []
        for fact in store.list_facts()[-_MAX_FACTS:]:
            if not safe_rel_path(fact.rel_path):
                continue
            try:
                # Use the same literal check as the store, without prune_stale()'s write.
                store._verify_quote(fact.rel_path, fact.quote)
            except (ValueError, OSError, ToolError):
                continue
            fact_id = redact(fact.fact_id)
            items.append({"id": fact_id, "key": fact_id, "value": redact(fact.text), "quote": redact(fact.quote),
                          "sourcePath": redact(fact.rel_path)})
        return items
    except (OSError, RecursionError, ToolError):
        raise _unavailable("Cannot read the workspace fact store.") from None


def _mcp_rows(workspace: Path) -> dict[str, Any]:
    data, _ = _json_config(workspace, "mcp.json")
    rows = data.get("servers", {})
    if not isinstance(rows, dict):
        raise WorkspaceError("Workspace MCP servers must be a named configuration object.")
    return rows


def _mcp_probe_url(name: str, row: Any) -> str | None:
    if (not NAME_RE.fullmatch(name) or not isinstance(row, dict) or row.get("name", name) != name
            or type(row.get("enabled", True)) is not bool):
        raise WorkspaceError("Invalid workspace MCP definition.")
    # Keep legacy HTTP declarations (including URL-only shorthand) as probe inputs only.
    transport = row.get("transport", "http" if isinstance(row.get("url"), str) else None)
    if transport != "http":
        return None
    url = row.get("url")
    if not isinstance(url, str) or not url:
        raise WorkspaceError("An HTTP MCP probe requires a URL.")
    return url  # No headers, environment or tool configuration reaches the probe.


def _mcp_stdio_config(name: str, row: dict[str, Any]) -> McpServerConfig:
    if not isinstance(row.get("command"), str):
        raise WorkspaceError("Invalid workspace stdio MCP server definition.")
    try:
        return McpServerConfig.from_dict({**row, "name": name})
    except McpError:
        raise WorkspaceError("Invalid workspace stdio MCP server definition. HTTP is probe only.") from None


def _https_url(url: str) -> SplitResult:
    try:
        # Refuse alternate request-target forms and URL-embedded credentials. Use ASCII URLs
        # (international hosts and paths must already be IDNA and percent encoded).
        if (not url or len(url) > 2048 or any(not 0x21 <= ord(c) <= 0x7E for c in url)
                or any(c in url for c in "\\?#")):
            raise ValueError
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
        if (parsed.scheme != "https" or not host or "@" in parsed.netloc or "%" in host
                or port == 0 or parsed.netloc.endswith(":") or parsed.path.startswith("//")):
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            labels = host.rstrip(".").split(".")
            if (len(host) > 253 or len(labels) < 2 or not all(_NAME_LABEL.fullmatch(label) for label in labels)
                    or labels[-1] in {"local", "localhost", "internal", "lan", "onion"}
                    or host.rstrip(".").endswith(".home.arpa")):
                raise ValueError from None
        else:
            if not _public_address(address):
                raise ValueError
        return parsed
    except ValueError:
        raise _network_denied() from None


def _public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # is_global alone is insufficient for multicast or special-purpose IPv6 ranges.
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        return (address in _GLOBAL_IPV6 and address.sixtofour is None
                and address.teredo is None and address.scope_id is None and not address.is_site_local)
    return True


_GLOBAL_IPV6 = ipaddress.IPv6Network("2000::/3")


def _mcp_inventory(workspace: Path) -> dict[str, Any]:
    items, probes = [], []
    for name, row in sorted(_mcp_rows(workspace).items()):
        url = _mcp_probe_url(name, row)
        if url is not None:
            if row.get("enabled", True):
                try:
                    endpoint = redact(f"https://{_https_url(url).netloc}")
                except WorkspaceError:
                    endpoint = "Blocked endpoint"
                probes.append({"name": redact(name), "endpoint": endpoint, "mode": "probe_only"})
            continue
        server = _mcp_stdio_config(name, row)
        items.append({"name": redact(server.name), "transport": server.transport,
                      "endpoint": "Local process (not run)", "trusted": False})
    return {"type": "workspace.settings", "section": "mcp", "items": items, "probes": probes}


def workspace_settings(workspace: Path, section: str, *, state_dir: Path | None = None) -> dict[str, Any]:
    """Project the canonical workspace metadata to one renderer settings frame."""
    root = _root(workspace)
    if section == "mcp":
        return _mcp_inventory(root)
    loaders = {"skills": _skills, "hooks": _hooks, "subagents": _subagents}
    if section == "data-memory":
        items = _memory(root, state_dir)
    elif section in loaders:
        items = loaders[section](root)
    else:
        raise WorkspaceError("Unknown workspace settings section.")
    return {"type": "workspace.settings", "section": section, "items": items}


def _commands(workspace: Path) -> dict[str, ProjectCommand]:
    root = _root(workspace)
    if _scoped_entry(root, ".harness", "commands", directory=True) is None:
        return {}
    try:
        return load_project_commands(root, registry=_registry(root))
    except (ValueError, OSError, ToolError):
        raise WorkspaceError("Invalid or unreadable workspace command definition.") from None


def list_commands(workspace: Path) -> dict[str, Any]:
    return {"type": "commands.list", "commands": [
        {"name": cmd.name, "preview": redact(cmd.template.partition("\n")[0] or cmd.description)[:160]}
        for cmd in _commands(workspace).values()
    ]}


def preview_command(workspace: Path, name: str, args_text: str = "") -> dict[str, Any]:
    cmd = _commands(workspace).get(name)
    if cmd is None:
        raise WorkspaceError("Workspace command not found.")
    args_size = len(args_text.encode("utf-8"))
    estimate = len(cmd.template.encode("utf-8")) + (cmd.template.count("$") + cmd.template.count("--")) * args_size
    if args_size > _MAX_ARGS_BYTES or estimate > _MAX_PREVIEW_BYTES:
        raise WorkspaceError("Workspace command preview exceeds the size limit.")
    try:
        preview = render_command_preview(cmd, args_text)["rendered"]
    except ValueError:
        raise WorkspaceError("Invalid workspace command preview.") from None
    return {"type": "commands.preview", "command": name, "preview": preview, "untrusted": True}


def save_role(workspace: Path, name: str, markdown: str) -> dict[str, Any]:
    root = _root(workspace)
    # Normalize editor newlines for the canonical frontmatter parser; keep secret values
    # out of persisted markdown, and validate exactly the content that will be installed.
    markdown = markdown.replace("\r\n", "\n")
    try:
        if len(markdown.encode("utf-8")) > MAX_ROLE_BYTES or "\0" in markdown:
            raise ValueError
        markdown = redact(markdown)
        validate_custom_role_markdown(markdown, expected_name=name)
    except ValueError:
        raise WorkspaceError("Role markdown is invalid, protected, or does not match the requested role name.") from None
    data = markdown.encode("utf-8")
    path = Path(".harness", "roles", f"{name}.md")
    try:
        existing = _scoped_entry(root, *path.parts)
        digest = safe_open_read_bytes(root, path, max_bytes=MAX_ROLE_BYTES)[1] if existing is not None else None
        capacity = os.statvfs(root)
        if capacity.f_bavail * capacity.f_frsize < len(data) + 16 * 1024 or capacity.f_favail < 3:
            raise _unavailable("Insufficient workspace storage for a role file.")
        atomic_write_bytes(path, data, workspace=root, mode=0o600, create_parents=True,
                           expected_base_sha256=digest, expect_missing=existing is None)
    except ConflictError:
        raise WorkspaceError("The workspace role changed during save.", category="conflict", code="conflict", exit_code=3) from None
    except (ValueError, OSError, ToolError) as exc:
        if isinstance(exc, WorkspaceError):
            raise
        raise _unavailable("Cannot safely save the workspace role.") from None
    return {"type": "roles.save", "role": name, "saved": True}


class _ProbeBudget:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + _PROBE_TIMEOUT
        self.lock = threading.Lock()
        self.closed = False
        self.sock: socket.socket | None = None

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self.closed:
            raise TimeoutError
        return remaining

    def watch(self, sock: socket.socket) -> None:
        with self.lock:
            sock.settimeout(self.remaining())
            self.sock = sock

    def abort(self) -> None:
        with self.lock:
            self.closed = True
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


class _PinnedMcpConnection(http.client.HTTPSConnection):
    """Connect to a vetted numeric IP, retaining the original name for Host and TLS."""

    def __init__(self, host: str, port: int, pinned_ip: str, budget: _ProbeBudget) -> None:
        # Use the default trust store and verification, but never opt in to TLS key logging.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        super().__init__(host, port=port, timeout=budget.remaining(), context=context)
        self._pinned_ip = pinned_ip
        self._budget = budget

    def connect(self) -> None:
        address = ipaddress.ip_address(self._pinned_ip)
        family = socket.AF_INET if address.version == 4 else socket.AF_INET6
        raw_sock = socket.socket(family, socket.SOCK_STREAM)
        tls_sock = None
        try:
            self._budget.watch(raw_sock)
            raw_sock.connect((str(address), self.port))
            tls_sock = self._context.wrap_socket(raw_sock, server_hostname=self.host, do_handshake_on_connect=False)
            self._budget.watch(tls_sock)
            tls_sock.do_handshake()
            self.sock = tls_sock
        except BaseException:
            (tls_sock if tls_sock is not None else raw_sock).close()
            raise


def _check_initialize(raw: bytes, *, stream: bool = False) -> bool:
    rpc = json.loads(raw.decode("utf-8"), object_pairs_hook=_object_pairs)
    if not isinstance(rpc, dict) or rpc.get("jsonrpc") != "2.0":
        raise ValueError
    if type(rpc.get("id")) is not int or rpc["id"] != 1:
        if stream:
            return False  # SSE may carry unrelated notifications before the response.
        raise ValueError
    result = rpc.get("result")
    if "error" in rpc or not isinstance(result, dict) or result.get("protocolVersion") not in _MCP_VERSIONS:
        raise ValueError
    info = result.get("serverInfo")
    if (not isinstance(result.get("capabilities"), dict) or not isinstance(info, dict)
            or not all(isinstance(info.get(key), str) and info[key] for key in ("name", "version"))):
        raise ValueError
    return True


def _initialize_response(response: http.client.HTTPResponse) -> None:
    if 300 <= response.status < 400:
        raise _probe_failed("MCP probe refused a redirect.")
    if response.status in (401, 403):
        raise _probe_failed("MCP endpoint requires authorization; the desktop probe does not send credentials.")
    if response.status != 200:
        raise _probe_failed("MCP endpoint did not accept initialization.")
    if response.getheader("Content-Encoding", "identity").casefold() != "identity":
        raise _probe_failed("MCP endpoint returned an unsupported response encoding.")
    content_type = response.getheader("Content-Type", "").partition(";")[0].strip().casefold()
    try:
        if content_type == "application/json":
            raw = response.read(_PROBE_MAX_BYTES + 1)
            if len(raw) <= _PROBE_MAX_BYTES and _check_initialize(raw):
                return
        elif content_type == "text/event-stream":
            remaining = _PROBE_MAX_BYTES
            data: list[bytes] = []
            while remaining > 0:
                line = response.readline(remaining + 1)
                if not line or len(line) > remaining:
                    break
                remaining -= len(line)
                line = line.rstrip(b"\r\n")
                if not line and data:
                    if _check_initialize(b"\n".join(data), stream=True):
                        return
                    data.clear()
                elif line.startswith(b"data:"):
                    value = line[5:]
                    data.append(value[1:] if value.startswith(b" ") else value)
    except (ValueError, TypeError, RecursionError):
        pass
    raise _probe_failed("MCP endpoint did not return a valid bounded initialize response.")


def _resolve_public(host: str, port: int, **kwargs: Any) -> list[tuple[Any, ...]]:
    infos = socket.getaddrinfo(host, port, **kwargs)
    # Supplement the shared gate's IP checks with this probe's strictly public policy
    # for every DNS answer, including addresses like carrier-grade NAT and IPv6 relays.
    if any(not _public_address(ipaddress.ip_address(info[4][0])) for info in infos):
        raise _network_denied()
    return infos


def _initialize_https(url: str, parsed: SplitResult, budget: _ProbeBudget) -> None:
    # The host approval grants one operation; there is no persisted network grant.
    try:
        _, pinned_ip = resolve_and_validate_public_ip(url, resolver=_resolve_public)
    except WorkspaceError:
        raise
    except (NetworkDeniedError, ValueError):
        raise _network_denied() from None
    conn = _PinnedMcpConnection(parsed.hostname or "", parsed.port or 443, pinned_ip, budget)
    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": _MCP_VERSION, "capabilities": {}, "clientInfo": {"name": "Sqwidix Desktop", "version": "1"},
        }}).encode("ascii")
        conn.request("POST", parsed.path or "/", body=body, headers={
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Connection": "close",
        })
        with conn.getresponse() as response:
            _initialize_response(response)
    finally:
        conn.close()


def _bounded_initialize(url: str, parsed: SplitResult) -> None:
    # DNS and some stdlib HTTP reads can block longer than a socket's idle timeout.
    # Bound the entire call as well, closing the watched transport on timeout; a
    # late resolver result cannot connect because the remaining budget is checked first.
    budget = _ProbeBudget()
    result: queue.Queue[WorkspaceError | None] = queue.Queue(maxsize=1)

    def run() -> None:
        try:
            _initialize_https(url, parsed, budget)
            result.put_nowait(None)
        except WorkspaceError as exc:
            result.put_nowait(exc)
        except (OSError, http.client.HTTPException, ValueError):
            result.put_nowait(_probe_failed("MCP endpoint did not complete the HTTPS initialize request."))

    threading.Thread(target=run, daemon=True, name="desktop-mcp-initialize").start()
    try:
        error = result.get(timeout=budget.remaining())
    except (queue.Empty, TimeoutError):
        raise _probe_failed("MCP initialize timed out.") from None
    finally:
        budget.abort()
    if error is not None:
        raise error


def test_mcp_connection(workspace: Path, name: str, *, approved: bool = False) -> dict[str, Any]:
    """Probe a configured HTTP endpoint; never execute MCP tools or a local process."""
    if approved is not True:
        raise WorkspaceError("MCP connectivity probe requires native confirmation.",
                             category="forbidden", code="confirmation_required")
    rows = _mcp_rows(_root(workspace))
    if name not in rows:
        raise WorkspaceError("Workspace MCP entry is not configured.")
    row = rows[name]
    url = _mcp_probe_url(name, row)
    if not row.get("enabled", True):
        raise WorkspaceError("Workspace MCP entry is disabled.", category="forbidden", code="invalid_param")
    if url is None:
        _mcp_stdio_config(name, row)
        return {"type": "mcp.testConnection", "server": name, "status": "unsupported"}
    _bounded_initialize(url, _https_url(url))
    return {"type": "mcp.testConnection", "server": name, "status": "probe_succeeded", "mode": "probe_only"}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise WorkspaceError("Invalid desktop workspace arguments. Use --help for syntax.")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="harness desktop-workspace", allow_abbrev=False)
    operations = parser.add_subparsers(dest="operation", required=True)
    for operation in ("settings", "commands-list", "commands-preview", "roles-save", "mcp-test"):
        sub = operations.add_parser(operation, allow_abbrev=False)
        sub.add_argument("--workspace", required=True, type=Path)
        if operation == "settings":
            sub.add_argument("--section", required=True, choices=_SECTIONS)
            sub.add_argument("--state-dir", type=Path)
        if operation in ("commands-preview", "roles-save", "mcp-test"):
            sub.add_argument("--name", required=True)
        if operation == "mcp-test":
            sub.add_argument("--approved", action="store_true")
    return parser


def _stdin_text(stream: BinaryIO | TextIO, limit: int) -> str:
    try:
        raw = getattr(stream, "buffer", stream).read(limit + 1)
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        if len(text.encode("utf-8")) > limit:
            raise ValueError
        return text
    except (OSError, ValueError):
        raise WorkspaceError("Input must be valid UTF-8 within the size limit.") from None


def main(argv: Sequence[str] | None = None, *, stdin: BinaryIO | TextIO | None = None,
         stdout: TextIO | None = None) -> int:
    """Write one JSON frame to stdout; arguments and remote responses are not logged."""
    source = sys.stdin if stdin is None else stdin
    output = sys.stdout if stdout is None else stdout
    try:
        args = _parser().parse_args(argv)
        if args.operation == "settings":
            frame = workspace_settings(args.workspace, args.section, state_dir=args.state_dir)
        elif args.operation == "commands-list":
            frame = list_commands(args.workspace)
        elif args.operation == "commands-preview":
            frame = preview_command(args.workspace, args.name, _stdin_text(source, _MAX_ARGS_BYTES))
        elif args.operation == "roles-save":
            frame = save_role(args.workspace, args.name, _stdin_text(source, MAX_ROLE_BYTES))
        else:
            frame = test_mcp_connection(args.workspace, args.name, approved=args.approved)
        exit_code = 0
    except (WorkspaceError, ValueError, OSError, ToolError) as exc:
        error = exc if isinstance(exc, WorkspaceError) else _unavailable("Workspace operation failed.")
        exit_code = error.exit_code
        frame = {"type": "error", "category": error.category, "code": error.code,
                 "message": str(error), "exit_code": exit_code}
    print(json.dumps(frame, separators=(",", ":")), file=output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
