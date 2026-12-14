"""S138-02: inert project enablement rules. Rules can narrow, never grant, trust."""

from __future__ import annotations

import fnmatch
import json
import re
import stat
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .atomic_write import (
    atomic_write_bytes,
    file_identity,
    safe_open_read_bytes,
    safe_unlink,
)
from .plugin_capabilities import utc_now_iso, validate_capabilities
from .plugins import PLUGIN_ID_RE, PLUGIN_VERSION_RE, PluginError, PluginManifest, resolve_enabled
from .port import ToolError
from .safety import contains_secret
from .secret_paths import is_secret_path
from .trust import TrustStore

STORE = Path(".harness/plugins.toml")
GRANTS_STORE = Path(".harness/plugin-grants.json")
_MAX_STORE_BYTES = 128 * 1024
_MAX_GRANTS_BYTES = 512 * 1024
_PATTERN = re.compile(r"[a-z0-9*?][a-z0-9._?*-]{0,63}")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")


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


# --- H08-S02-02 / H08-S10-12 / H08-S10-15: External plugin trust & secret/capability grants ---
# Stored OUTSIDE the hashed plugin directory (.harness/plugin-grants.json) so grants never
# mutate or invalidate canonical_tree_hash / package-digest. Automatically reset when version
# or package_digest / secret_grant_revision changes.


@dataclass(frozen=True)
class PluginGrantRecord:
    """External trust & secret/capability grant bound to exact plugin version and package-digest."""

    plugin_id: str
    version: str
    package_digest: str
    secret_grant_revision: str
    trusted: bool = True
    capabilities: tuple[str, ...] = ()
    secret_names: tuple[str, ...] = ()
    granted_at: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.plugin_id, str) or PLUGIN_ID_RE.fullmatch(self.plugin_id) is None:
            raise PluginStoreError("plugin_grant_invalid")
        if not isinstance(self.version, str) or PLUGIN_VERSION_RE.fullmatch(self.version) is None:
            raise PluginStoreError("plugin_grant_invalid")
        if not isinstance(self.package_digest, str) or _SHA256_RE.fullmatch(self.package_digest.strip().lower()) is None:
            raise PluginStoreError("plugin_grant_invalid")
        object.__setattr__(self, "package_digest", self.package_digest.strip().lower())
        if not isinstance(self.secret_grant_revision, str) or not self.secret_grant_revision.strip():
            raise PluginStoreError("plugin_grant_invalid")
        if type(self.trusted) is not bool:
            raise PluginStoreError("plugin_grant_invalid")
        caps = validate_capabilities(tuple(self.capabilities))
        object.__setattr__(self, "capabilities", caps)
        cleaned_secrets: list[str] = []
        for name in self.secret_names:
            if not isinstance(name, str) or _SECRET_NAME_RE.fullmatch(name) is None or contains_secret(name):
                raise PluginStoreError("plugin_grant_invalid")
            if name not in cleaned_secrets:
                cleaned_secrets.append(name)
        object.__setattr__(self, "secret_names", tuple(sorted(cleaned_secrets)))

    def matches_revision(
        self,
        *,
        version: str,
        package_digest: str,
        secret_grant_revision: str | None = None,
    ) -> bool:
        expected_rev = secret_grant_revision if secret_grant_revision is not None else package_digest.strip().lower()
        return (
            self.version == version
            and self.package_digest == package_digest.strip().lower()
            and self.secret_grant_revision == expected_rev
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "version": self.version,
            "package_digest": self.package_digest,
            "secret_grant_revision": self.secret_grant_revision,
            "trusted": self.trusted,
            "capabilities": list(self.capabilities),
            "secret_names": list(self.secret_names),
            "granted_at": self.granted_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PluginGrantRecord:
        if not isinstance(data, Mapping):
            raise PluginStoreError("plugin_grant_invalid")
        allowed = {
            "plugin_id",
            "version",
            "package_digest",
            "secret_grant_revision",
            "trusted",
            "capabilities",
            "secret_names",
            "granted_at",
        }
        if set(data) - allowed:
            raise PluginStoreError("plugin_grant_invalid")
        try:
            return cls(
                plugin_id=data["plugin_id"],
                version=data["version"],
                package_digest=data["package_digest"],
                secret_grant_revision=data["secret_grant_revision"],
                trusted=data.get("trusted", True),
                capabilities=tuple(data.get("capabilities", ())),
                secret_names=tuple(data.get("secret_names", ())),
                granted_at=str(data.get("granted_at", "")),
            )
        except (KeyError, TypeError) as exc:
            raise PluginStoreError("plugin_grant_invalid") from exc


def grants_store_path(workspace: Path) -> Path:
    """Path to the external plugin grants store outside any hashed plugin directory."""
    return workspace_root(workspace) / GRANTS_STORE


def _load_grants_raw(root: Path) -> dict[str, PluginGrantRecord]:
    store_file = root / GRANTS_STORE
    try:
        info = store_file.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        raise PluginStoreError("plugin_grants_store_invalid") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise PluginStoreError("plugin_grants_store_invalid")
    try:
        data, _digest, _opened = safe_open_read_bytes(root, GRANTS_STORE, max_bytes=_MAX_GRANTS_BYTES)
        payload = json.loads(data.decode("utf-8"))
    except (OSError, ToolError, UnicodeDecodeError, json.JSONDecodeError):
        raise PluginStoreError("plugin_grants_store_invalid") from None
    if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("grants"), list):
        raise PluginStoreError("plugin_grants_store_invalid")
    records: dict[str, PluginGrantRecord] = {}
    for item in payload["grants"]:
        rec = PluginGrantRecord.from_dict(item)
        if rec.plugin_id in records:
            raise PluginStoreError("plugin_grants_store_invalid")
        records[rec.plugin_id] = rec
    return records


def _write_grants_raw(root: Path, records: Mapping[str, PluginGrantRecord]) -> None:
    body = {
        "version": 1,
        "grants": [records[key].to_dict() for key in sorted(records)],
    }
    raw = (json.dumps(body, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) > _MAX_GRANTS_BYTES:
        raise PluginStoreError("plugin_grants_store_invalid")
    try:
        atomic_write_bytes(GRANTS_STORE, raw, workspace=root, mode=0o600, create_parents=True)
    except (OSError, ToolError):
        raise PluginStoreError("plugin_grants_write_failed") from None


def load_plugin_grants(workspace: Path) -> dict[str, PluginGrantRecord]:
    """Read all external plugin grants for `workspace`."""
    return _load_grants_raw(workspace_root(workspace))


def save_plugin_grant(
    workspace: Path,
    *,
    plugin_id: str,
    version: str,
    package_digest: str,
    trusted: bool = True,
    capabilities: Sequence[str] = (),
    secret_names: Sequence[str] = (),
    secret_grant_revision: str | None = None,
    now: datetime | None = None,
) -> PluginGrantRecord:
    """Persist a plugin trust/secret/capability grant outside the plugin directory."""
    root = workspace_root(workspace)
    rev = secret_grant_revision if secret_grant_revision is not None else package_digest.strip().lower()
    record = PluginGrantRecord(
        plugin_id=plugin_id,
        version=version,
        package_digest=package_digest,
        secret_grant_revision=rev,
        trusted=trusted,
        capabilities=tuple(capabilities),
        secret_names=tuple(secret_names),
        granted_at=utc_now_iso(now),
    )
    records = _load_grants_raw(root)
    records[record.plugin_id] = record
    _write_grants_raw(root, records)
    return record


def revoke_plugin_grant(workspace: Path, plugin_id: str) -> bool:
    """Remove an external grant for `plugin_id` if present."""
    root = workspace_root(workspace)
    records = _load_grants_raw(root)
    if plugin_id not in records:
        return False
    del records[plugin_id]
    _write_grants_raw(root, records)
    return True


def get_active_plugin_grant(
    workspace: Path,
    plugin_id: str,
    *,
    version: str,
    package_digest: str,
    secret_grant_revision: str | None = None,
    auto_reset: bool = True,
) -> PluginGrantRecord | None:
    """Return active grant iff exact version + package_digest + secret_grant_revision match.

    When version or digest changed and `auto_reset=True`, automatically resets (deletes)
    the stale grant from the external store and returns None.
    """
    root = workspace_root(workspace)
    records = _load_grants_raw(root)
    record = records.get(plugin_id)
    if record is None:
        return None
    if record.matches_revision(
        version=version,
        package_digest=package_digest,
        secret_grant_revision=secret_grant_revision,
    ):
        return record
    if auto_reset:
        del records[plugin_id]
        _write_grants_raw(root, records)
    return None


def reconcile_plugin_grants(
    workspace: Path,
    installed: Mapping[str, tuple[str, str]],
) -> tuple[str, ...]:
    """Reset any external grants whose installed `(version, package_digest)` changed.

    Returns the sorted tuple of plugin IDs whose grants were reset.
    """
    root = workspace_root(workspace)
    if not (root / GRANTS_STORE).exists():
        return ()
    records = _load_grants_raw(root)
    reset: list[str] = []
    for plugin_id in list(records):
        current = installed.get(plugin_id)
        if current is None:
            del records[plugin_id]
            reset.append(plugin_id)
            continue
        version, digest = current
        if not records[plugin_id].matches_revision(version=version, package_digest=digest):
            del records[plugin_id]
            reset.append(plugin_id)
    if reset:
        _write_grants_raw(root, records)
    return tuple(sorted(reset))
