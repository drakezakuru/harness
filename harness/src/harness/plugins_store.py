"""S138-02: inert project enablement rules. Rules can narrow, never grant, trust."""

from __future__ import annotations

import fnmatch
import json
import re
import stat
import tomllib
from contextlib import contextmanager
from pathlib import Path

from .atomic_write import (
    atomic_write_bytes,
    file_identity,
    safe_open_read_bytes,
    safe_unlink,
)
from .plugins import PluginError, PluginManifest, resolve_enabled
from .port import ToolError
from .safety import contains_secret
from .secret_paths import is_secret_path
from .trust import TrustStore

STORE = Path(".harness/plugins.toml")
_MAX_STORE_BYTES = 128 * 1024
_PATTERN = re.compile(r"[a-z0-9*?][a-z0-9._?*-]{0,63}")


class PluginStoreError(PluginError):
    def __init__(self, code: str = "plugin_store_invalid") -> None:
        super().__init__(code, code)


def workspace_root(workspace: Path, *, trusted: bool = False) -> Path:
    """Check the lexical path before using it, not just the resolved destination."""
    try:
        root = Path(workspace).expanduser().absolute()
        if (not root.is_dir() or ".." in root.parts or root.resolve(strict=True) != root
                or is_secret_path(str(root)) or (root / STORE.parent).is_symlink()):
            raise PluginStoreError("plugin_workspace_invalid")
        if trusted and not TrustStore().is_trusted(root):
            raise PluginStoreError("permission_required")
        return root
    except (OSError, RuntimeError):
        raise PluginStoreError("plugin_workspace_invalid") from None


def _validate(pattern: str) -> None:
    if not isinstance(pattern, str) or not _PATTERN.fullmatch(pattern) or contains_secret(pattern):
        raise PluginStoreError("plugin_pattern_invalid")


def _snapshot(root: Path) -> tuple[tuple[str, ...], str | None, tuple[int, int, int] | None]:
    try:
        try:
            info = (root / STORE).lstat()
        except FileNotFoundError:
            return (), None, None
        if not stat.S_ISREG(info.st_mode):
            raise PluginStoreError()
        data, digest, opened = safe_open_read_bytes(root, STORE, max_bytes=_MAX_STORE_BYTES)
        decoded = tomllib.loads(data.decode("utf-8"))
        if set(decoded) != {"enabled"} or not isinstance(decoded["enabled"], list):
            raise PluginStoreError()
        rules = tuple(decoded["enabled"])
        for rule in rules:
            if not isinstance(rule, str):
                raise PluginStoreError()
            _validate(rule.removeprefix("-"))
        return rules, digest, file_identity(opened)
    except PluginStoreError:
        raise
    except (OSError, ToolError, ValueError, RecursionError):
        raise PluginStoreError() from None


def load_patterns(workspace: Path) -> tuple[str, ...]:
    return _snapshot(workspace_root(workspace))[0]


def enabled(name: str, patterns: tuple[str, ...]) -> bool:
    """Use P1 for loader names; a legacy mixed-case name shares its lowercase rule."""
    if not patterns:
        return True
    slug = name.lower()
    manifest = PluginManifest(slug, slug, "0.0.0")
    return resolve_enabled((manifest,), patterns)[slug]


def set_enabled(workspace: Path, pattern: str, *, enable: bool) -> tuple[str, ...]:
    """Append one last-match rule with optimistic preimage checking, never edit in place."""
    root = workspace_root(workspace, trusted=True)
    _validate(pattern)
    if pattern.startswith("builtin."):
        raise PluginStoreError("plugin_protected")
    rules, digest, identity = _snapshot(root)
    change = pattern if enable else "-" + pattern
    updated = tuple(r for r in rules if r.removeprefix("-") != pattern) + (change,)
    if updated == rules:
        return updated
    body = ("enabled = " + json.dumps(updated) + "\n").encode()
    if len(body) > _MAX_STORE_BYTES:
        raise PluginStoreError()

    @contextmanager
    def rollback(_path, previous, mode, proposed, _new_mode, _identity):
        try:
            yield
        except OSError:
            # A directory sync can fail *after* publication. Only undo our exact
            # proposed bytes, never overwrite a different intervening edit.
            try:
                if (root / STORE).exists():
                    current, sha, info = safe_open_read_bytes(root, STORE, max_bytes=_MAX_STORE_BYTES)
                    if current == proposed:
                        if previous is None:
                            safe_unlink(root, STORE, expected_sha256=sha, expected_identity=file_identity(info))
                        else:
                            atomic_write_bytes(STORE, previous, workspace=root, mode=mode,
                                               expected_base_sha256=sha, expected_identity=file_identity(info))
            except (OSError, ToolError):
                raise PluginStoreError("plugin_store_rollback_failed") from None
            raise

    try:
        atomic_write_bytes(STORE, body, workspace=root, mode=0o600, create_parents=True,
                           transaction=rollback, max_preimage_bytes=_MAX_STORE_BYTES,
                           expected_base_sha256=digest, expected_identity=identity, expect_missing=digest is None)
    except (OSError, ToolError):
        raise PluginStoreError("plugin_store_write_failed") from None
    return updated


def reason(manifest: PluginManifest, patterns: tuple[str, ...]) -> str:
    if manifest.builtin:
        return "builtin"
    if any(fnmatch.fnmatchcase(manifest.id, p.removeprefix("-")) for p in patterns):
        return "pattern"
    return "default"
