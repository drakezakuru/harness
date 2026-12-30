"""S138-02: a data-only inventory. Nothing here loads a prompt, registers a hook or starts MCP."""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_write import safe_open_read_bytes
from .plugin_capabilities import (
    ConsentRecord,
    consent_store_path,
    validate_capabilities,
)
from .plugin_package import MAX_INDEX_BYTES, MAX_MANIFEST_BYTES, _parse_components
from .plugins import (
    PLUGIN_ID_RE,
    PluginError,
    PluginManifest,
    PluginRegistry,
    builtin_manifests,
    check_engines,
    resolve_enabled,
)
from .plugins_store import load_patterns, reason, workspace_root
from .port import ToolError
from .safety import contains_secret
from .secret_paths import is_secret_path

_DIGEST = re.compile("[0-9a-f]{64}")
_HEADER = re.compile("[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_TYPES = {"skills": "skill", "commands": "command", "hooks": "hook", "mcp": "mcp"}


class DiscoveryError(PluginError):
    def __init__(self, code: str = "plugin_discovery_error") -> None:
        super().__init__(code, code)


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise DiscoveryError()
        result[key] = value
    return result


def _invalid(_: str) -> None:
    raise DiscoveryError()


def _json(data: bytes) -> dict[str, Any]:
    obj = json.loads(data.decode(), object_pairs_hook=_pairs, parse_constant=_invalid)
    if not isinstance(obj, dict):
        raise DiscoveryError()
    return obj


def _plain(path: Path) -> bool:
    text = str(path)
    return (text.isprintable() and "\\" not in text and ".." not in path.parts
            and unicodedata.normalize("NFKC", text) == text and not is_secret_path(text)
            and not contains_secret(text))


def _candidate(path: Path, *, directory: bool = False) -> bool:
    if not _plain(path):
        return False
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return False
    if directory:
        return stat.S_ISDIR(info.st_mode) and path.resolve(strict=True) == path.absolute()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _read(path: Path, limit: int = MAX_MANIFEST_BYTES) -> tuple[bytes, str]:
    if not _plain(path):
        raise DiscoveryError()
    data, digest, _ = safe_open_read_bytes(path.parent, path.name, max_bytes=limit)
    return data, digest


def _records(path: Path, field: str, key: str) -> dict[str, dict[str, Any]]:
    """Index paths/URLs are never followed. Match records only to real files we find."""
    try:
        path.lstat()
    except FileNotFoundError:
        return {}
    obj = _json(_read(path, MAX_INDEX_BYTES)[0])
    items = obj.get(field)
    if obj.get("version", 1) != 1 or not isinstance(items, list):
        raise DiscoveryError()
    result = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get(key), str):
            raise DiscoveryError()
        name = item[key]
        if name in result:
            raise DiscoveryError("plugin_duplicate_id")
        result[name] = item
    return result


def _external(manifest: PluginManifest) -> PluginManifest:
    if manifest.builtin or manifest.id.startswith("builtin.") or contains_secret(manifest.id):
        raise DiscoveryError("plugin_protected")
    validate_capabilities(manifest.capabilities)
    if (not manifest.name.isprintable() or contains_secret(manifest.name)
            or not manifest.engines.isprintable() or check_engines(manifest).event == "plugin_engines_invalid"):
        raise DiscoveryError()
    return manifest


def sidecar(directory: Path, *, kind: str = "plugin", name: str | None = None) -> PluginManifest | None:
    """A declared sidecar cannot silently disappear on malformed or unreadable input."""
    path = directory / "plugin.json"
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    try:
        obj = _json(_read(path)[0])
        obj.setdefault("name", obj.get("id"))
        obj.setdefault("kind", kind)
        manifest = _external(PluginManifest.from_dict(obj))
        if name is not None and (manifest.id != name or manifest.kind != kind):
            raise DiscoveryError()
        return manifest
    except (OSError, ToolError, ValueError, RecursionError):
        raise DiscoveryError() from None


def allowed(manifest: PluginManifest | None, patterns: tuple[str, ...]) -> bool:
    return manifest is None or (
        resolve_enabled((manifest,), patterns)[manifest.id] and check_engines(manifest).ok
    )


@dataclass(frozen=True)
class Entry:
    manifest: PluginManifest
    source: str
    path: str
    sha256: str
    header_names: tuple[str, ...] = ()
    components: tuple[str, ...] = ()
    available: bool = True
    group: PluginManifest | None = None

    def view(self, patterns: tuple[str, ...], *, inspect: bool = False) -> dict[str, Any]:
        manifest = self.manifest
        result = {
            "id": manifest.id, "type": _TYPES.get(manifest.kind, "plugin"),
            "enabled": self.available and allowed(manifest, patterns) and allowed(self.group, patterns),
            "version": manifest.version, "engines": manifest.engines or "*", "sha256": self.sha256,
            "path": self.path, "source": self.source,
        }
        if inspect:
            result.update(manifest=manifest.to_dict(), capabilities=list(manifest.capabilities),
                          components=list(self.components), engines_status=check_engines(manifest).to_dict(),
                          reason=reason(manifest, patterns), available=self.available)
            if manifest.kind == "mcp":
                result["header_names"] = list(self.header_names)
            if self.group:
                result["group"] = self.group.id
        return result


@dataclass(frozen=True)
class Catalog:
    entries: tuple[Entry, ...]
    patterns: tuple[str, ...]

    def inspect(self, name: str) -> dict[str, Any]:
        for item in self.entries:
            if item.manifest.id == name:
                return item.view(self.patterns, inspect=True)
        raise DiscoveryError("plugin_unknown")

    def recipe_registry(self, registered: PluginRegistry | None = None) -> tuple[PluginRegistry, tuple[str, ...]]:
        """Only metadata is copied. A workspace declaration cannot authorize MCP, commands or hooks."""
        registry = PluginRegistry.builtin()
        if registered is not None:
            for manifest in registered.manifests:
                if not manifest.builtin:
                    registry.add(manifest)
        patterns = list(self.patterns)
        for entry in self.entries:
            manifest = entry.manifest
            if manifest.builtin or manifest.kind in {"commands", "hooks", "mcp"}:
                continue
            if entry.source == "global" and manifest.kind != "package":
                continue  # a global cache entry alone does not enable that skill in this workspace
            registry.add(manifest)
            if not entry.available or not allowed(entry.group, self.patterns):
                patterns.append("-" + manifest.id)
        return registry, tuple(patterns)


def _legacy(name: str, kind: str, record: dict[str, Any] | None = None) -> PluginManifest:
    record = record or {}
    return _external(PluginManifest(name, name, record.get("version", "0.0.0"),
                                    kind=kind, engines=record.get("engines", "")))


def _walk_error(error: OSError) -> None:
    raise error


def skill_records(root: Path) -> dict[str, dict[str, Any]]:
    return _records(root / "skills-index.json", "skills", "name")


def skill_metadata(root: Path, folder: Path, index: dict[str, dict[str, Any]]) -> tuple[PluginManifest, str | None]:
    """Validate the declared sidecar and digest shape without reading `SKILL.md`.

    Returns the manifest and the shape-validated declared sha256 (if any). The declared
    digest is compared with the body only after a safe read via `check_skill_digest`;
    a well-formed but mismatching digest on an unreadable body stays unverified.
    """
    name = folder.name.lower()
    record = index.get(folder.name, {})
    expected: str | None = None
    if "sha256" in record:
        declared = record["sha256"]
        if not isinstance(declared, str) or not _DIGEST.fullmatch(declared):
            raise DiscoveryError()
        expected = declared
    individual = sidecar(folder, kind="skills", name=name) if folder != root else None
    return individual or _legacy(name, "skills", record), expected


def check_skill_digest(
    folder: Path, digest: str, expected: str | None, index: dict[str, dict[str, Any]],
) -> None:
    """Compare a safely read body digest with a shape-validated declaration."""
    if expected is not None and index.get(folder.name, {}).get("format") != "archive" and expected != digest:
        raise DiscoveryError()


def skill_manifest(root: Path, folder: Path, digest: str, index: dict[str, dict[str, Any]]) -> PluginManifest:
    """One identity and compatibility check for both the inspector and the skill loader."""
    manifest, expected = skill_metadata(root, folder, index)
    check_skill_digest(folder, digest, expected, index)
    return manifest


def _skills(root: Path, source: str) -> Iterator[Entry]:
    if not _candidate(root, directory=True):
        return
    index = skill_records(root)
    group = sidecar(root)
    if group:
        yield Entry(group, source, str(root / "plugin.json"), _read(root / "plugin.json")[1])
    for current, dirs, files in os.walk(root, topdown=True, onerror=_walk_error, followlinks=False):
        folder = Path(current)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and _candidate(folder / d, directory=True))
        path = folder / "SKILL.md"
        if "SKILL.md" not in files or not _candidate(path):
            continue
        name = folder.name.lower()
        if not PLUGIN_ID_RE.fullmatch(name):
            continue
        digest = _read(path, 64 * 1024)[1]
        yield Entry(skill_manifest(root, folder, digest, index), source, str(path), digest, group=group)


def _commands(root: Path) -> Iterator[Entry]:
    if not _candidate(root, directory=True):
        return
    group = sidecar(root)
    if group:
        yield Entry(group, "project", str(root / "plugin.json"), _read(root / "plugin.json")[1])
    for path in sorted(root.iterdir()):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}\.md", path.name) or not _candidate(path):
            continue
        yield Entry(_legacy(path.stem, "commands"), "project", str(path), _read(path, 32 * 1024)[1], group=group)


def _hooks(path: Path) -> Iterator[Entry]:
    if not _candidate(path):
        return
    raw, digest = _read(path)
    hooks = _json(raw).get("hooks")
    if isinstance(hooks, list):
        rows = []
        for i, hook in enumerate(hooks, 1):
            if not isinstance(hook, dict):
                raise DiscoveryError()
            name = hook.get("name", hook.get("id"))
            if name is None and isinstance(hook.get("event"), str):
                name = f"hook-{i}"  # same fallback as the Desktop inspector
            rows.append((name, hook))
    elif isinstance(hooks, dict):
        rows = list(hooks.items())
    else:
        raise DiscoveryError()
    for name, row in rows:
        if not isinstance(row, dict) or type(row.get("enabled", True)) is not bool:
            raise DiscoveryError()
        yield Entry(_legacy(name, "hooks"), "project", str(path), digest, available=row.get("enabled", True))


def _mcp(workspace: Path, trusted_file: Path | None) -> Iterator[Entry]:
    if trusted_file is not None:
        from .mcp_stdio import _trusted_profile

        path = trusted_file
        if not _plain(path):
            raise DiscoveryError()
        servers, digest = _trusted_profile(path, workspace=workspace)
    else:
        path = workspace / ".harness/mcp.json"
        if not _candidate(path):
            return
        data, digest = _read(path)
        obj = _json(data)
        servers = obj.get("servers", obj.get("mcpServers"))
    if not isinstance(servers, dict):
        raise DiscoveryError()
    for name, entry in servers.items():
        if not isinstance(entry, dict) or type(entry.get("enabled", True)) is not bool:
            raise DiscoveryError()
        headers = entry.get("headers", {})
        if not isinstance(headers, dict) or not all(_HEADER.fullmatch(k) and not contains_secret(k) for k in headers):
            raise DiscoveryError()
        yield Entry(_legacy(name.lower(), "mcp"), "trusted" if trusted_file else "project",
                    str(path), digest, header_names=tuple(sorted(headers)), available=entry.get("enabled", True))


def _packages(root: Path, source: str, workspace: Path) -> Iterator[Entry]:
    if not _candidate(root, directory=True):
        return
    index = _records(root / "plugins-index.json", "plugins", "id")
    consents = _records(consent_store_path(workspace), "consents", "id") if index else {}
    for directory in sorted(root.iterdir()):
        if not PLUGIN_ID_RE.fullmatch(directory.name) or not _candidate(directory, directory=True):
            continue
        path = directory / "plugin.json"
        if not _candidate(path):
            continue
        raw, digest = _read(path)
        obj = _json(raw)
        if "components" not in obj:
            manifest = sidecar(directory)
            if manifest is None or directory.name in index or manifest.kind == "package":
                raise DiscoveryError()
            yield Entry(manifest, source, str(path), digest)
            continue
        from .plugin_package import MANIFEST_KEYS

        name = directory.name
        record = index.get(name)
        if (not record or obj.get("name") != name or set(obj) - MANIFEST_KEYS
                or not isinstance(obj.get("engines"), dict) or set(obj["engines"]) != {"sqwidix"}):
            raise DiscoveryError()
        components = _parse_components(obj["components"])
        manifest = _external(PluginManifest(
            name, name, obj.get("version"), "package", obj["engines"]["sqwidix"],
            validate_capabilities(obj.get("capabilities", [])), exempt=obj.get("exempt", ()),
        ))
        digest = record.get("sha256")
        if (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                or record.get("scope") != source or record.get("version") != manifest.version
                or record.get("capabilities") != list(manifest.capabilities)
                or record.get("components") != components.to_dict()
                or any(not _candidate(directory / rel) or (directory / rel).resolve() != directory / rel
                       for rel in components.paths())):
            raise DiscoveryError()
        consent = ConsentRecord.from_dict(consents[name]) if name in consents else None
        authorized = bool(consent and consent.sha256 == digest and consent.capabilities == manifest.capabilities)
        yield Entry(manifest, source, str(path), digest, components=components.paths(), available=authorized)


def discover_plugins(workspace: Path, *, trusted_mcp_file: Path | None = None) -> Catalog:
    """Read a trusted workspace and known local cache roots. Do not load project/provider configuration."""
    from .skills_marketplace import default_cache_root

    root = workspace_root(workspace, trusted=True)
    patterns = load_patterns(root)
    marker = root / ".harness"
    try:
        entries = [Entry(m, "builtin", "", "") for m in builtin_manifests()]
        group = sidecar(marker)
        if group:
            entries.append(Entry(group, "project", str(marker / "plugin.json"), _read(marker / "plugin.json")[1]))
        entries.extend(_commands(marker / "commands"))
        entries.extend(_hooks(marker / "hooks.json"))
        entries.extend(_mcp(root, trusted_mcp_file))
        entries.extend(_skills(marker / "skills", "project"))
        entries.extend(_skills(default_cache_root().absolute(), "global"))
        entries.extend(_packages(marker / "plugins", "project", root))
        entries.extend(_packages(Path.home() / ".config/sqwidix/plugins", "global", root))
        PluginRegistry(item.manifest for item in entries)  # enforce P1 uniqueness, including builtins
        return Catalog(tuple(sorted(entries, key=lambda item: item.manifest.id)), patterns)
    except DiscoveryError:
        raise
    except PluginError as exc:
        raise DiscoveryError(exc.code if exc.code == "plugin_duplicate_id" else "plugin_discovery_error") from None
    except (OSError, RuntimeError, ValueError, TypeError):
        raise DiscoveryError() from None
