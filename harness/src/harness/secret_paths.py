"""Canonical secret-path and VCS/CLI-config policy (SEC-08 / N1, SEC-09 / N2).

Single source of truth loaded from `secret_paths.json`.
"""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path
from typing import Any

from harness.port import ToolError

_DATA_FILE = Path(__file__).with_name("secret_paths.json")


def _load_policy() -> dict[str, Any]:
    return json.loads(_DATA_FILE.read_text(encoding="utf-8"))


POLICY: dict[str, Any] = _load_policy()
POLICY_VERSION: int = int(POLICY["version"])

SECRET_COMPONENTS: frozenset[str] = frozenset(POLICY["components"])
SECRET_PREFIXES: tuple[str, ...] = tuple(POLICY["prefixes"])
SECRET_SUFFIXES: tuple[str, ...] = tuple(POLICY["suffixes"])
SECRET_EXACT_NAMES: frozenset[str] = frozenset(POLICY["exact_names"])
READ_ALLOWLIST_EXACT: frozenset[str] = frozenset(POLICY["read_allowlist_exact"])
READ_ALLOWLIST_SUFFIXES: tuple[str, ...] = tuple(POLICY["read_allowlist_suffixes"])
VCS_AND_CONFIG_COMPONENTS: frozenset[str] = frozenset(POLICY["vcs_and_config_components"])
VCS_AND_CONFIG_EXACT: frozenset[str] = frozenset(POLICY["vcs_and_config_exact"])


def _normalize_and_split(raw_path: str) -> list[str]:
    """Validate control characters, NFKC-normalize, reject NTFS ADS `:`, and split path components."""
    if not isinstance(raw_path, str) or not raw_path:
        raise ToolError("недопустимый пустой путь")
    for ch in raw_path:
        if ord(ch) < 0x20:
            raise ToolError("путь содержит недопустимый управляющий символ")
    norm = unicodedata.normalize("NFKC", raw_path)
    # Allow Windows drive letter only if someone passes an OS path on Windows, reject any `:` elsewhere (NTFS ADS)
    check_colon = norm[2:] if (len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":") else norm
    if ":" in check_colon:
        raise ToolError("путь содержит недопустимый символ ':'")
    unified = norm.replace("\\", "/")
    parts: list[str] = []
    for part in unified.split("/"):
        cleaned = part.casefold().rstrip(". ")
        if cleaned:
            parts.append(cleaned)
    return parts


def _safe_split_no_raise(raw_path: str) -> list[str] | None:
    try:
        return _normalize_and_split(raw_path)
    except ToolError:
        return None


def _is_read_allowlisted_basename(basename_cf: str) -> bool:
    if basename_cf in READ_ALLOWLIST_EXACT:
        return True
    return any(basename_cf.endswith(suf) for suf in READ_ALLOWLIST_SUFFIXES)


def is_secret_path(path: str) -> bool:
    """Return True if any path component matches the canonical secret-deny policy.

    Rejects control chars, NUL, `:` (NTFS ADS) by treating malformed paths as denied (fail-closed).
    """
    parts = _safe_split_no_raise(path)
    if parts is None:
        return True
    if not parts:
        return False
    for idx, part in enumerate(parts):
        if part in SECRET_COMPONENTS:
            return True
        if any(part.startswith(p) for p in SECRET_PREFIXES):
            return True
        if any(part.endswith(s) for s in SECRET_SUFFIXES):
            return True
        if idx == len(parts) - 1 and part in SECRET_EXACT_NAMES:
            return True
    return False


def is_secret_read_denied(path: str) -> bool:
    """Return True if reading `path` is denied by secret policy (honors read-allowlist on basename)."""
    parts = _safe_split_no_raise(path)
    if parts is None:
        return True
    if not parts:
        return False
    # Parent directory secret components (e.g., .git/, secrets/, .env/) are ALWAYS denied even if basename is *.pub
    for part in parts[:-1]:
        if part in SECRET_COMPONENTS or any(part.startswith(p) for p in SECRET_PREFIXES) or any(part.endswith(s) for s in SECRET_SUFFIXES):
            return True
    last = parts[-1]
    if _is_read_allowlisted_basename(last):
        return False
    return (
        last in SECRET_COMPONENTS
        or last in SECRET_EXACT_NAMES
        or any(last.startswith(p) for p in SECRET_PREFIXES)
        or any(last.endswith(s) for s in SECRET_SUFFIXES)
    )


def is_vcs_or_config_path(path: str, *, allow_harness_session_artifacts: bool = False) -> bool:
    """Return True if path targets `.git`, `.harness` (unless session artifacts), or CLI config files (N2)."""
    parts = _safe_split_no_raise(path)
    if parts is None:
        return True
    if not parts:
        return False
    for idx, part in enumerate(parts):
        if part == ".git":
            return True
        if part == ".harness":
            if allow_harness_session_artifacts and idx + 2 < len(parts) and parts[idx + 1] == "sessions":
                continue
            return True
    if parts[-1] in VCS_AND_CONFIG_EXACT:
        return True
    return False


def assert_write_path_allowed(path: str, *, allow_harness_session_artifacts: bool = False) -> None:
    """Fail-closed gate for any tool write/patch path."""
    _normalize_and_split(path)
    if is_vcs_or_config_path(path, allow_harness_session_artifacts=allow_harness_session_artifacts):
        raise ToolError(f"защищённый путь VCS/конфига: запись запрещена ({path})")
    if is_secret_path(path):
        raise ToolError(f"файл с секретами защищён от изменения: {path}")
