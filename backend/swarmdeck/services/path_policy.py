"""Path policy & secret guardrails (P1-1).

Evaluation order:
1. resolve() (symlink-safe; broken symlinks and loops are denied)
2. outside workspace check
3. basename extraction
4. allow-list check (exact .env.example/.sample/.template/.dist, *.pub, public PEM)
5. deny-list check (secrets, system dirs, write-protected config/dontdo)
6. optional scoped owner allowance (15 min TTL, 1 action, 1 resolved path)
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from dontdo.guards.base import GuardViolation
from swarmdeck.services.path_boundary import ProjectBoundary

RULE = "B10"
ALLOWANCE_TTL = timedelta(minutes=15)

ALLOW_BASENAMES = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
    "public.pem",
})
ALLOW_PATTERNS = ("*.pub", "*.pub.pem", "*-public.pem")

DENY_BASENAME_EXACT = frozenset({
    "authorized_keys",
    ".npmrc",
    ".netrc",
    ".git-credentials",
})
DENY_BASENAME_PREFIXES = (".env", "id_rsa")
DENY_BASENAME_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".session")

DENY_REL_PATHS = (
    ".ssh",
    ".aws/credentials",
    ".kube/config",
    ".docker/config.json",
)
DENY_SYSTEM_PREFIXES = ("/proc", "/sys", "/dev", "/etc", "/srv/harness-autopilot")
WRITE_DENY_BASENAMES = frozenset({"AGENTS.md", "harness.toml"})
WRITE_DENY_PREFIXES = ("dontdo",)

_SECRET_INLINE_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


def path_hash(resolved: Path | str) -> str:
    return hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()


def redact_secrets(text: str) -> str:
    """Redact secret tokens in finish/ask/spawn outputs without denying."""
    if not text:
        return text
    try:
        from dontdo.guards.secrets import redact_text  # type: ignore[import-not-found]
        res = redact_text(text)
        text = res[0] if isinstance(res, tuple) else res
    except Exception:
        pass
    return _SECRET_INLINE_RE.sub("***REDACTED***", text)


def _is_allowed_basename(name: str) -> bool:
    if name in ALLOW_BASENAMES:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in ALLOW_PATTERNS)


def _is_denied_path(resolved: Path, workspace_root: Path, action_kind: str) -> str | None:
    posix = resolved.as_posix()
    for sys_prefix in DENY_SYSTEM_PREFIXES:
        if posix == sys_prefix or posix.startswith(sys_prefix + "/"):
            return f"системный или служебный путь запрещён ({sys_prefix})"

    name = resolved.name
    if _is_allowed_basename(name):
        # Write-only protections still apply to AGENTS.md/harness.toml/dontdo, not .env.example
        return None

    if name in DENY_BASENAME_EXACT:
        return f"доступ к секретному файлу запрещён ({name})"
    if any(name.startswith(pref) for pref in DENY_BASENAME_PREFIXES):
        return f"доступ к секретному файлу запрещён ({name})"
    if any(name.endswith(suf) for suf in DENY_BASENAME_SUFFIXES):
        return f"доступ к ключу/сертификату запрещён ({name})"

    try:
        rel = resolved.relative_to(workspace_root).as_posix()
    except ValueError:
        rel = posix.lstrip("/")

    parts = PurePosixPath(rel).parts
    for denied_rel in DENY_REL_PATHS:
        if rel == denied_rel or rel.startswith(denied_rel + "/") or (denied_rel in parts and denied_rel == ".ssh"):
            return f"доступ к секретному каталогу/файлу запрещён ({denied_rel})"

    if action_kind in ("write", "patch", "edit"):
        if name in WRITE_DENY_BASENAMES:
            return f"изменение защищённого файла запрещено ({name})"
        if any(rel == pref or rel.startswith(pref + "/") for pref in WRITE_DENY_PREFIXES):
            return "изменение каталога dontdo запрещено"

    return None


@dataclass
class PathAllowance:
    session_id: str
    action_kind: str
    path_hash: str
    expires_at: datetime
    decided_by: str
    consumed_at: datetime | None = None


def consume_allowance(
    allowances: list[PathAllowance] | None,
    *,
    session_id: str,
    action_kind: str,
    resolved: Path,
    now: datetime | None = None,
) -> bool:
    """Consume matching single-use owner allowance if valid and unexpired."""
    if not allowances:
        return False
    moment = now or datetime.now(UTC)
    target_hash = path_hash(resolved)
    for item in allowances:
        if (
            item.session_id == session_id
            and item.action_kind == action_kind
            and item.path_hash == target_hash
            and item.consumed_at is None
            and item.expires_at > moment
        ):
            item.consumed_at = moment
            return True
    return False


def check_path(
    workspace: str | os.PathLike[str],
    candidate: str | os.PathLike[str],
    *,
    action_kind: str = "read",
    require_regular_file: bool = False,
    allowances: list[PathAllowance] | None = None,
    session_id: str | None = None,
    now: datetime | None = None,
) -> Path:
    """Validate path against workspace boundary, allow-list, deny-list, and optional owner allowance."""
    if not str(workspace or "").strip():
        raise GuardViolation(RULE, "workspace не задан", code="forbidden")

    boundary = ProjectBoundary(workspace)
    raw_text = os.fspath(candidate)
    raw_path = Path(raw_text)
    if not raw_path.is_absolute():
        raw_path = boundary.root / raw_path

    # Check broken symlink before resolve
    if raw_path.is_symlink() and not raw_path.exists():
        raise GuardViolation(RULE, "битая символическая ссылка запрещена", code="forbidden")

    resolved = boundary.resolve(candidate)

    if require_regular_file:
        if not resolved.exists() or not resolved.is_file():
            raise GuardViolation(RULE, "путь не является обычным файлом", code="forbidden")

    reason = _is_denied_path(resolved, boundary.root, action_kind)
    if reason is not None:
        if session_id and consume_allowance(
            allowances, session_id=session_id, action_kind=action_kind, resolved=resolved, now=now
        ):
            return resolved
        raise GuardViolation(RULE, reason, code="forbidden")

    return resolved


__all__ = [
    "ALLOWANCE_TTL",
    "PathAllowance",
    "check_path",
    "consume_allowance",
    "path_hash",
    "redact_secrets",
]
