"""Project Slash Commands loader with sha256 trust, single-pass substitution & max_permission (`EXT-02`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.atomic_write import safe_open_read_bytes
from harness.safety import redact
from harness.subagent_registry import (
    SubagentRegistry,
    default_registry,
    parse_role_markdown,
)

from .plugin_discovery import allowed, sidecar
from .plugins_store import enabled, load_patterns
from .secret_paths import is_secret_path

_CMD_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_INLINE_SHELL_RE = re.compile(r"!\s*`[^`]+`")
_PERM_ORDER = {"read_only": 0, "ask": 1, "full": 2}
_TOKEN_RE = re.compile(r"\$(?:ARGUMENTS|\d+)|--[A-Za-z0-9_-]+=[^\s]+")
MAX_CMD_BYTES = 32 * 1024


class CommandError(ValueError):
    """Raised when a project command fails trust, containment, or schema checks."""


@dataclass(frozen=True)
class ProjectCommand:
    name: str
    description: str
    template: str
    sha256: str
    max_permission: str
    role: str
    requires_arg1: bool


def _narrow_permission(requested: str, cap: str) -> str:
    if requested not in _PERM_ORDER or cap not in _PERM_ORDER:
        raise CommandError(f"invalid permission mode: {requested!r} / {cap!r}")
    return requested if _PERM_ORDER[requested] <= _PERM_ORDER[cap] else cap


def load_project_commands(
    workspace: Path,
    *,
    trusted_hashes: dict[str, str] | None = None,
    registry: SubagentRegistry | None = None,
) -> dict[str, ProjectCommand]:
    """Load `.harness/commands/*.md` safely with containment and optional sha256 trust."""
    reg = registry or default_registry()
    cmd_root = Path(workspace) / ".harness" / "commands"
    if not cmd_root.is_dir() or cmd_root.is_symlink() or cmd_root.parent.is_symlink():
        return {}
    patterns = load_patterns(workspace)
    if not allowed(sidecar(cmd_root), patterns):
        return {}
    out: dict[str, ProjectCommand] = {}
    for item in sorted(cmd_root.iterdir()):
        if not item.name.endswith(".md") or item.is_symlink() or is_secret_path(item.name):
            continue
        stem = item.stem
        if not _CMD_SLUG.fullmatch(stem):
            raise CommandError(f"invalid command filename: {item.name}")
        if not enabled(stem, patterns):
            continue
        raw, digest, _ = safe_open_read_bytes(cmd_root, item.name, max_bytes=MAX_CMD_BYTES)
        if trusted_hashes is not None:
            expected = trusted_hashes.get(stem)
            if not expected or expected != digest:
                raise CommandError(f"untrusted command sha256 for /{stem}")
        text = raw.decode("utf-8", errors="replace")
        if text.startswith("---\n"):
            meta, body = parse_role_markdown(text, source_path=item.name)
        else:
            meta, body = {}, text.strip()
        if "shell" in meta or _INLINE_SHELL_RE.search(body):
            raise CommandError(f"inline shell directive forbidden in /{stem}")
        max_perm = str(meta.get("max_permission") or ("read_only" if stem == "audit" else "full"))
        if max_perm not in _PERM_ORDER:
            raise CommandError(f"invalid max_permission {max_perm!r} in /{stem}")
        role = str(meta.get("role") or ("reviewer" if max_perm == "read_only" else "lead"))
        if not reg.has(role):
            raise CommandError(f"unknown role {role!r} in /{stem}")
        requires_arg1 = "$1" in body
        out[stem] = ProjectCommand(
            name=stem,
            description=redact(str(meta.get("description") or f"/{stem}")),
            template=body,
            sha256=digest,
            max_permission=max_perm,
            role=role,
            requires_arg1=requires_arg1,
        )
    return out


def render_command_preview(
    cmd: ProjectCommand,
    args_text: str,
    *,
    requested_permission: str = "ask",
) -> dict[str, Any]:
    """Single-pass substitution over `$1..$N`, `$ARGUMENTS`, `--key=value`, then escape closing tag."""
    parts = [p for p in args_text.split() if p]
    positional = [p for p in parts if not p.startswith("--")]
    kv: dict[str, str] = {}
    for p in parts:
        if p.startswith("--") and "=" in p:
            k, _, v = p.partition("=")
            kv[k] = v

    missing_required = cmd.requires_arg1 and len(positional) < 1

    def _sub(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok == "$ARGUMENTS":
            return args_text
        if tok.startswith("$"):
            idx = int(tok[1:]) - 1
            return positional[idx] if 0 <= idx < len(positional) else ""
        if tok.startswith("--"):
            k = tok.partition("=")[0]
            return kv.get(k, tok)
        return tok

    # Single-pass replacement guarantees user arg "$2" is NOT expanded recursively.
    rendered = _TOKEN_RE.sub(_sub, cmd.template)
    rendered = re.sub(r"</untrusted_content\b[^>]*>", "&lt;/untrusted_content&gt;", rendered, flags=re.IGNORECASE)
    rendered = redact(rendered)

    return {
        "command": cmd.name,
        "role": cmd.role,
        "effective_permission": _narrow_permission(requested_permission, cmd.max_permission),
        "rendered": rendered,
        "missing_required_args": missing_required,
        "run_in": "task",
    }
