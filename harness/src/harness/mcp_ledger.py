"""MCP Ledger with ownership markers, user-entry precedence, and startup hash verification (H08-S07-05)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_text

LEDGER_SCHEMA_VERSION = 1
MARKER_BEGIN_PREFIX = "# BEGIN SQWIDIX-PLUGIN:"
MARKER_END_PREFIX = "# END SQWIDIX-PLUGIN:"

_PLUGIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")


class McpLedgerError(ValueError):
    """Validation, security, or persistence error for MCP Ledger operations."""


def validate_plugin_id(plugin_id: str) -> str:
    if not isinstance(plugin_id, str) or not _PLUGIN_ID_RE.fullmatch(plugin_id) or ".." in plugin_id:
        raise McpLedgerError(f"invalid plugin_id: {plugin_id!r}")
    return plugin_id


def validate_server_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip() or any(ch in name for ch in ("\n", "\r", "\x00")):
        raise McpLedgerError(f"invalid MCP server name: {name!r}")
    return name.strip()


def marker_begin(plugin_id: str) -> str:
    return f"{MARKER_BEGIN_PREFIX}{validate_plugin_id(plugin_id)}"


def marker_end(plugin_id: str) -> str:
    return f"{MARKER_END_PREFIX}{validate_plugin_id(plugin_id)}"


def parse_marker_blocks(text: str) -> dict[str, str]:
    """Parse `# BEGIN SQWIDIX-PLUGIN:<id>` ... `# END SQWIDIX-PLUGIN:<id>` blocks from text."""
    blocks: dict[str, str] = {}
    lines = text.splitlines()
    active_id: str | None = None
    buf: list[str] = []
    for line in lines:
        stripped = line.strip()
        if active_id is None:
            if stripped.startswith(MARKER_BEGIN_PREFIX):
                cand = stripped[len(MARKER_BEGIN_PREFIX) :].strip()
                active_id = validate_plugin_id(cand)
                buf = []
        else:
            if stripped == f"{MARKER_END_PREFIX}{active_id}":
                blocks[active_id] = "\n".join(buf)
                active_id = None
                buf = []
            else:
                buf.append(line)
    if active_id is not None:
        raise McpLedgerError(f"unterminated marker block for plugin {active_id!r}")
    return blocks


def apply_marker_block(text: str, plugin_id: str, block_body: str) -> str:
    """Insert or replace only `plugin_id`'s marker block, preserving user text and other plugins."""
    pid = validate_plugin_id(plugin_id)
    begin = marker_begin(pid)
    end = marker_end(pid)
    clean_body = block_body.strip("\n")
    rendered = f"{begin}\n{clean_body}\n{end}" if clean_body else f"{begin}\n{end}"

    lines = text.splitlines()
    out: list[str] = []
    replaced = False
    in_target = False
    for line in lines:
        stripped = line.strip()
        if not in_target and stripped == begin:
            in_target = True
            replaced = True
            out.extend(rendered.splitlines())
            continue
        if in_target:
            if stripped == end:
                in_target = False
            continue
        out.append(line)
    if in_target:
        raise McpLedgerError(f"unterminated marker block for plugin {pid!r}")
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.extend(rendered.splitlines())
    return "\n".join(out).rstrip("\n") + "\n"


def remove_marker_block(text: str, plugin_id: str) -> str:
    """Remove only `plugin_id`'s marker block, leaving user content and other plugins intact."""
    pid = validate_plugin_id(plugin_id)
    begin = marker_begin(pid)
    end = marker_end(pid)
    lines = text.splitlines()
    out: list[str] = []
    in_target = False
    for line in lines:
        stripped = line.strip()
        if not in_target and stripped == begin:
            in_target = True
            continue
        if in_target:
            if stripped == end:
                in_target = False
            continue
        out.append(line)
    if in_target:
        raise McpLedgerError(f"unterminated marker block for plugin {pid!r}")
    # Collapse trailing blank lines left behind by removal while keeping user formatting tidy.
    while out and not out[-1].strip():
        out.pop()
    return ("\n".join(out) + "\n") if out else ""


def _render_plugin_toml_block(plugin_id: str, servers: Mapping[str, Mapping[str, Any]]) -> str:
    """Render deterministic TOML-compatible lines for a plugin's managed MCP servers."""
    lines: list[str] = []
    for server_name in sorted(servers):
        cfg = servers[server_name]
        lines.append(f'[mcp_servers."{server_name}"]')
        lines.append(f'managed_by = "{plugin_id}"')
        for key in sorted(cfg):
            val = cfg[key]
            lines.append(f"{key} = {json.dumps(val, ensure_ascii=False)}")
    return "\n".join(lines)


def compute_extension_hash(path: Path | str) -> str:
    """Compute a deterministic SHA-256 digest for an installed plugin file or directory (rejecting symlinks)."""
    target = Path(path)
    try:
        st = target.lstat()
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"extension path not found: {target}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise McpLedgerError(f"refusing symlink extension path: {target}")

    hasher = hashlib.sha256()
    if stat.S_ISREG(st.st_mode):
        hasher.update(target.read_bytes())
        return hasher.hexdigest()

    if not stat.S_ISDIR(st.st_mode):
        raise McpLedgerError(f"unsupported extension file type: {target}")

    for cur_root, dirs, files in os.walk(target, followlinks=False):
        dirs.sort()
        files.sort()
        cur_path = Path(cur_root)
        rel_dir = cur_path.relative_to(target)
        for d in dirs:
            d_st = (cur_path / d).lstat()
            if stat.S_ISLNK(d_st.st_mode):
                raise McpLedgerError(f"refusing symlink inside extension directory: {cur_path / d}")
        for fname in files:
            fpath = cur_path / fname
            f_st = fpath.lstat()
            if stat.S_ISLNK(f_st.st_mode):
                raise McpLedgerError(f"refusing symlink inside extension directory: {fpath}")
            if not stat.S_ISREG(f_st.st_mode):
                raise McpLedgerError(f"refusing non-regular file inside extension directory: {fpath}")
            rel_posix = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            raw = fpath.read_bytes()
            hasher.update(rel_posix.encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update(hashlib.sha256(raw).digest())
            hasher.update(b"\n")
    return hasher.hexdigest()


@dataclass(frozen=True)
class McpConflict:
    server_name: str
    plugin_id: str
    existing_owner: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_name": self.server_name,
            "plugin_id": self.plugin_id,
            "existing_owner": self.existing_owner,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> McpConflict:
        return cls(
            server_name=str(data.get("server_name") or ""),
            plugin_id=str(data.get("plugin_id") or ""),
            existing_owner=str(data.get("existing_owner") or ""),
            reason=str(data.get("reason") or ""),
        )


@dataclass(frozen=True)
class McpInstallResult:
    plugin_id: str
    installed: tuple[str, ...]
    skipped_conflicts: tuple[McpConflict, ...]
    digest: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "installed": list(self.installed),
            "skipped_conflicts": [c.to_dict() for c in self.skipped_conflicts],
            "digest": self.digest,
        }


@dataclass(frozen=True)
class McpUninstallResult:
    plugin_id: str
    removed: tuple[str, ...]
    preserved_user_entries: tuple[str, ...]
    preserved_other_plugins: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "removed": list(self.removed),
            "preserved_user_entries": list(self.preserved_user_entries),
            "preserved_other_plugins": list(self.preserved_other_plugins),
        }


@dataclass(frozen=True)
class ExtensionHashStatus:
    plugin_id: str
    expected_sha256: str
    actual_sha256: str | None
    ok: bool
    status: str  # "ok" | "mismatch" | "missing" | "unreadable"
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "ok": self.ok,
            "status": self.status,
            "path": self.path,
        }


@dataclass(frozen=True)
class StartupHashReport:
    ok: bool
    verified: tuple[ExtensionHashStatus, ...]
    mismatches: tuple[ExtensionHashStatus, ...]
    missing: tuple[ExtensionHashStatus, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verified": [item.to_dict() for item in self.verified],
            "mismatches": [item.to_dict() for item in self.mismatches],
            "missing": [item.to_dict() for item in self.missing],
        }


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise McpLedgerError(f"refusing symlink {label}: {path}")


class McpLedger:
    """Ownership-tracked MCP ledger with user-entry precedence, marker blocks, and hash verification."""

    def __init__(
        self,
        ledger_path: Path | str,
        *,
        config_path: Path | str | None = None,
    ) -> None:
        self._ledger_path = Path(ledger_path)
        self._config_path = Path(config_path) if config_path is not None else None
        _reject_symlink(self._ledger_path, "ledger_path")
        if self._config_path is not None:
            _reject_symlink(self._config_path, "config_path")

    @property
    def ledger_path(self) -> Path:
        return self._ledger_path

    @property
    def config_path(self) -> Path | None:
        return self._config_path

    def _empty_state(self) -> dict[str, Any]:
        return {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "user_entries": {},
            "plugin_entries": {},
            "plugin_digests": {},
            "conflicts": [],
        }

    def load(self) -> dict[str, Any]:
        _reject_symlink(self._ledger_path, "ledger_path")
        if not self._ledger_path.exists():
            return self._empty_state()
        raw = json.loads(self._ledger_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("schema_version") != LEDGER_SCHEMA_VERSION:
            raise McpLedgerError("unsupported or corrupt MCP ledger schema")
        return {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "user_entries": dict(raw.get("user_entries") or {}),
            "plugin_entries": {
                str(pid): dict(entries)
                for pid, entries in (raw.get("plugin_entries") or {}).items()
                if isinstance(entries, Mapping)
            },
            "plugin_digests": {
                str(pid): dict(meta)
                for pid, meta in (raw.get("plugin_digests") or {}).items()
                if isinstance(meta, Mapping)
            },
            "conflicts": list(raw.get("conflicts") or []),
        }

    def _save(self, state: dict[str, Any]) -> None:
        _reject_symlink(self._ledger_path, "ledger_path")
        self._ledger_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        atomic_write_text(self._ledger_path, payload, mode=0o600, create_parents=True)

    def _read_config_text(self) -> str:
        if self._config_path is None:
            return ""
        _reject_symlink(self._config_path, "config_path")
        if not self._config_path.exists():
            return ""
        return self._config_path.read_text(encoding="utf-8")

    def _write_config_text(self, text: str) -> None:
        if self._config_path is None:
            return
        _reject_symlink(self._config_path, "config_path")
        self._config_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        atomic_write_text(self._config_path, text, mode=0o600, create_parents=True)

    def set_user_server(self, name: str, config: Mapping[str, Any]) -> None:
        """Register or update a user-owned MCP server entry (takes precedence over all plugins)."""
        sname = validate_server_name(name)
        if not isinstance(config, Mapping):
            raise McpLedgerError("MCP server config must be a mapping")
        state = self.load()
        state["user_entries"][sname] = dict(config)
        self._save(state)

    def remove_user_server(self, name: str) -> bool:
        sname = validate_server_name(name)
        state = self.load()
        if sname not in state["user_entries"]:
            return False
        del state["user_entries"][sname]
        self._save(state)
        return True

    def install_plugin(
        self,
        plugin_id: str,
        servers: Mapping[str, Mapping[str, Any]],
        *,
        extension_path: Path | str | None = None,
        extension_sha256: str | None = None,
    ) -> McpInstallResult:
        """Install plugin-managed MCP entries without ever overwriting user entries or other plugins."""
        pid = validate_plugin_id(plugin_id)
        if not isinstance(servers, Mapping):
            raise McpLedgerError("plugin servers must be a mapping")

        digest: str | None = None
        ext_path_str: str | None = None
        if extension_path is not None:
            ext_path_str = os.path.realpath(str(extension_path))
            computed = compute_extension_hash(extension_path)
            if extension_sha256 is not None:
                if not _SHA256_RE.fullmatch(extension_sha256) or computed != extension_sha256:
                    raise McpLedgerError(
                        f"extension hash mismatch during install for {pid}: expected {extension_sha256}, got {computed}"
                    )
            digest = computed
        elif extension_sha256 is not None:
            if not _SHA256_RE.fullmatch(extension_sha256):
                raise McpLedgerError(f"invalid extension_sha256 for {pid}")
            digest = extension_sha256

        state = self.load()
        user_entries: dict[str, dict[str, Any]] = state["user_entries"]
        plugin_entries: dict[str, dict[str, dict[str, Any]]] = state["plugin_entries"]

        installed_for_plugin: dict[str, dict[str, Any]] = {}
        conflicts: list[McpConflict] = []

        for raw_name, raw_cfg in servers.items():
            sname = validate_server_name(raw_name)
            if not isinstance(raw_cfg, Mapping):
                raise McpLedgerError(f"server config for {sname!r} must be a mapping")

            if sname in user_entries:
                conflicts.append(
                    McpConflict(
                        server_name=sname,
                        plugin_id=pid,
                        existing_owner="user",
                        reason="user_entry_precedence",
                    )
                )
                continue

            other_owner: str | None = None
            for other_pid, other_servers in plugin_entries.items():
                if other_pid != pid and sname in other_servers:
                    other_owner = other_pid
                    break
            if other_owner is not None:
                conflicts.append(
                    McpConflict(
                        server_name=sname,
                        plugin_id=pid,
                        existing_owner=f"plugin:{other_owner}",
                        reason="plugin_entry_conflict",
                    )
                )
                continue

            installed_for_plugin[sname] = dict(raw_cfg)

        plugin_entries[pid] = installed_for_plugin
        if digest is not None:
            state["plugin_digests"][pid] = {
                "sha256": digest,
                "path": ext_path_str,
                "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }

        # Replace prior conflicts recorded for this plugin_id while keeping others.
        kept_conflicts = [c for c in state["conflicts"] if not (isinstance(c, Mapping) and c.get("plugin_id") == pid)]
        kept_conflicts.extend(c.to_dict() for c in conflicts)
        state["conflicts"] = kept_conflicts
        self._save(state)

        if self._config_path is not None:
            current_cfg = self._read_config_text()
            if installed_for_plugin:
                block_body = _render_plugin_toml_block(pid, installed_for_plugin)
                updated_cfg = apply_marker_block(current_cfg, pid, block_body)
            else:
                updated_cfg = remove_marker_block(current_cfg, pid)
            self._write_config_text(updated_cfg)

        return McpInstallResult(
            plugin_id=pid,
            installed=tuple(sorted(installed_for_plugin)),
            skipped_conflicts=tuple(conflicts),
            digest=digest,
        )

    def uninstall_plugin(self, plugin_id: str) -> McpUninstallResult:
        """Remove ONLY `plugin_id`'s managed entries, leaving user entries and other plugins untouched."""
        pid = validate_plugin_id(plugin_id)
        state = self.load()
        removed_map = state["plugin_entries"].pop(pid, {})
        state["plugin_digests"].pop(pid, None)
        state["conflicts"] = [
            c for c in state["conflicts"] if not (isinstance(c, Mapping) and c.get("plugin_id") == pid)
        ]
        self._save(state)

        if self._config_path is not None and self._config_path.exists():
            updated_cfg = remove_marker_block(self._read_config_text(), pid)
            self._write_config_text(updated_cfg)

        return McpUninstallResult(
            plugin_id=pid,
            removed=tuple(sorted(removed_map)),
            preserved_user_entries=tuple(sorted(state["user_entries"])),
            preserved_other_plugins=tuple(sorted(state["plugin_entries"])),
        )

    def effective_servers(self) -> dict[str, dict[str, Any]]:
        """Return merged MCP server definitions with strict user-entry precedence."""
        state = self.load()
        merged: dict[str, dict[str, Any]] = {}
        for pid in sorted(state["plugin_entries"]):
            for sname, cfg in state["plugin_entries"][pid].items():
                merged[sname] = {**cfg, "_owner": f"plugin:{pid}"}
        # User entries always win regardless of ordering.
        for sname, cfg in state["user_entries"].items():
            merged[sname] = {**cfg, "_owner": "user"}
        return merged

    def conflicts(self) -> list[McpConflict]:
        state = self.load()
        return [McpConflict.from_dict(c) for c in state["conflicts"] if isinstance(c, Mapping)]

    def verify_startup_extension_hashes(
        self,
        extension_paths: Mapping[str, Path | str] | None = None,
    ) -> StartupHashReport:
        """Verify all recorded plugin extension digests against installed files on startup."""
        state = self.load()
        digests = state["plugin_digests"]
        overrides = {str(k): v for k, v in (extension_paths or {}).items()}

        verified: list[ExtensionHashStatus] = []
        mismatches: list[ExtensionHashStatus] = []
        missing: list[ExtensionHashStatus] = []

        for pid in sorted(digests):
            meta = digests[pid]
            expected = str(meta.get("sha256") or "")
            raw_path = overrides.get(pid, meta.get("path"))
            path_str = str(raw_path) if raw_path is not None else None
            if not path_str:
                status_obj = ExtensionHashStatus(
                    plugin_id=pid,
                    expected_sha256=expected,
                    actual_sha256=None,
                    ok=False,
                    status="missing",
                    path=None,
                )
                missing.append(status_obj)
                continue

            try:
                actual = compute_extension_hash(path_str)
            except FileNotFoundError:
                status_obj = ExtensionHashStatus(
                    plugin_id=pid,
                    expected_sha256=expected,
                    actual_sha256=None,
                    ok=False,
                    status="missing",
                    path=path_str,
                )
                missing.append(status_obj)
                continue
            except (McpLedgerError, OSError):
                status_obj = ExtensionHashStatus(
                    plugin_id=pid,
                    expected_sha256=expected,
                    actual_sha256=None,
                    ok=False,
                    status="unreadable",
                    path=path_str,
                )
                mismatches.append(status_obj)
                continue

            if actual == expected and _SHA256_RE.fullmatch(expected):
                verified.append(
                    ExtensionHashStatus(
                        plugin_id=pid,
                        expected_sha256=expected,
                        actual_sha256=actual,
                        ok=True,
                        status="ok",
                        path=path_str,
                    )
                )
            else:
                mismatches.append(
                    ExtensionHashStatus(
                        plugin_id=pid,
                        expected_sha256=expected,
                        actual_sha256=actual,
                        ok=False,
                        status="mismatch",
                        path=path_str,
                    )
                )

        return StartupHashReport(
            ok=not mismatches and not missing,
            verified=tuple(verified),
            mismatches=tuple(mismatches),
            missing=tuple(missing),
        )


def verify_startup_extension_hashes(
    ledger_path: Path | str,
    *,
    extension_paths: Mapping[str, Path | str] | None = None,
) -> StartupHashReport:
    """Convenience function to verify recorded plugin extension hashes from `ledger_path` on startup."""
    return McpLedger(ledger_path).verify_startup_extension_hashes(extension_paths=extension_paths)


__all__ = [
    "ExtensionHashStatus",
    "LEDGER_SCHEMA_VERSION",
    "MARKER_BEGIN_PREFIX",
    "MARKER_END_PREFIX",
    "McpConflict",
    "McpInstallResult",
    "McpLedger",
    "McpLedgerError",
    "McpUninstallResult",
    "StartupHashReport",
    "apply_marker_block",
    "compute_extension_hash",
    "marker_begin",
    "marker_end",
    "parse_marker_blocks",
    "remove_marker_block",
    "validate_plugin_id",
    "validate_server_name",
    "verify_startup_extension_hashes",
]
