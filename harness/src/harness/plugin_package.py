"""S139-07: формат плагин-пакета и установка с проверкой SHA-256.

Пакет — zip или tar.gz, в корне которого лежит ровно ``plugin.json``. Манифест
объявляет name/version/description, обязательный ``engines.sqwidix``,
capabilities и компоненты (skills/commands/mcp/hooks). Архив — недоверенные
данные: он проверяется целиком в памяти до первой записи на диск.

Проверки: только обычные файлы и каталоги (никаких symlink/hardlink/device),
safe-path (без ``..``, абсолютных путей, NUL, обратных слэшей и коллизий),
структурные лимиты размера/числа файлов, обязательный sha256 архива,
capabilities и consent — до записи, ``engines`` — через P1 ``check_engines``.

Установка: staging → атомарный rename в ``<workspace>/.harness/plugins/<id>/``
(scope=project) или ``~/.config/sqwidix/plugins/<id>/`` (scope=global); запись
в ``plugins-index.json``. При любой ошибке выполняется откат: каталог, индекс
и store согласий возвращаются к прежнему состоянию. Внешний код не
исполняется: пакет — данные и декларации.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unicodedata
import uuid
import zipfile
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_bytes, atomic_write_text
from .plugin_capabilities import (
    MAX_CONSENT_STORE_BYTES,
    CapabilityCeiling,
    CapabilityError,
    ConsentRecord,
    UpdateConsentDiff,
    compute_update_consent_diff,
    consent_store_path,
    find_consent,
    grant_consent,
    load_consents,
    require_consent,
    utc_now_iso,
    validate_capabilities,
)
from .plugin_scanner import ScanFinding, scan_plugin_files
from .plugins import (
    PluginAuditEntry,
    PluginError,
    PluginManifest,
    build_audit_entry,
    check_engines,
    validate_plugin_argv,
)
from .port import ToolError

PLUGIN_MANIFEST_NAME = "plugin.json"
INDEX_NAME = "plugins-index.json"
SCOPES: tuple[str, ...] = ("project", "global")

MAX_PACKAGE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_MEMBER_BYTES = 8 * 1024 * 1024
MAX_MEMBERS = 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_PATH_CHARS = 1024
MAX_COMPONENT_ITEMS = 256
MAX_DESCRIPTION_CHARS = 4000

MANIFEST_KEYS = frozenset({"name", "version", "description", "engines", "exempt", "capabilities", "components"})
COMPONENT_KEYS = frozenset({"skills", "commands", "mcp", "hooks"})

_GZIP_MAGIC = b"\x1f\x8b"
_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GIT_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


def canonical_package_inventory(files: Mapping[str, bytes]) -> str:
    """H08-S02-02: canonical SHA-256 inventory `<json.dumps(path)>\\t<sha256>\\n` in UTF-16 code unit order."""
    lines: list[str] = []
    for rel_path in sorted(files, key=lambda s: s.encode("utf-16-be")):
        digest = hashlib.sha256(bytes(files[rel_path])).hexdigest()
        lines.append(f"{json.dumps(rel_path)}\t{digest}\n")
    return "".join(lines)


def compute_package_digest(files: Mapping[str, bytes]) -> str:
    """H08-S02-02: SHA-256 of the canonical UTF-16-ordered package inventory (`package-digest`)."""
    inventory = canonical_package_inventory(files)
    return hashlib.sha256(inventory.encode("utf-8")).hexdigest()


canonical_tree_hash = compute_package_digest


def _read_directory_tree(root: Path, *, ignore_git_dir: bool = False) -> dict[str, bytes]:
    """Read all regular files under `root` safely, rejecting symlinks and special files."""
    if root.is_symlink() or not root.is_dir():
        raise PluginPackageError("plugin_path_invalid", "каталог плагина должен быть реальным каталогом")
    files: dict[str, bytes] = {}
    total = 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        if ignore_git_dir and ".git" in dirnames:
            dirnames.remove(".git")
        for dname in sorted(dirnames):
            dpath = current / dname
            if dpath.is_symlink():
                raise PluginPackageError("plugin_member_type", f"{_clean(dpath.relative_to(root).as_posix())}: symlink запрещён")
        for fname in sorted(filenames):
            fpath = current / fname
            rel = fpath.relative_to(root).as_posix()
            info = fpath.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise PluginPackageError("plugin_member_type", f"{_clean(rel)}: symlink/спец-файл запрещён")
            count += 1
            if count > MAX_MEMBERS:
                raise PluginPackageError("plugin_too_many_members", f"больше {MAX_MEMBERS} файлов")
            if info.st_size > MAX_MEMBER_BYTES:
                raise PluginPackageError("plugin_member_size", f"{_clean(rel)}: файл больше {MAX_MEMBER_BYTES} байт")
            total += info.st_size
            if total > MAX_TOTAL_BYTES:
                raise PluginPackageError("plugin_total_size", f"суммарный размер больше {MAX_TOTAL_BYTES} байт")
            files[rel] = fpath.read_bytes()
    return files


def compute_directory_package_digest(root: Path | str, *, ignore_git_dir: bool = False) -> tuple[str, str]:
    """Compute `(package_digest, canonical_inventory)` for a plugin directory without following symlinks."""
    files = _read_directory_tree(Path(root), ignore_git_dir=ignore_git_dir)
    inventory = canonical_package_inventory(files)
    return hashlib.sha256(inventory.encode("utf-8")).hexdigest(), inventory


def pin_git_sha(sha: str) -> str:
    """Validate and normalize a full 40-character git commit SHA for pinning."""
    if not isinstance(sha, str) or GIT_SHA40_RE.fullmatch(sha.strip().lower()) is None:
        raise PluginPackageError("plugin_git_sha_invalid", "требуется полный 40-символьный git SHA")
    return sha.strip().lower()


class PluginPackageError(PluginError):
    """Пакет отклонён. `code` — машинный код; `detail` уже очищен от управляющих символов."""

    def __init__(self, code: str, detail: str = "") -> None:
        cleaned = _clean(detail)
        super().__init__(f"{code}: {cleaned}" if cleaned else code, code)
        self.detail = cleaned


def _clean(text: Any, limit: int = 160) -> str:
    squashed = "".join(
        ch if ch.isprintable() and not unicodedata.category(ch).startswith("C") else "?" for ch in str(text)
    )
    return squashed if len(squashed) <= limit else squashed[: limit - 1] + "…"


@dataclass(frozen=True)
class PackageComponents:
    """Компоненты пакета: пути внутри архива (skills/commands — списки, mcp/hooks — одиночные)."""

    skills: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    mcp: str | None = None
    hooks: str | None = None

    def paths(self) -> tuple[str, ...]:
        items = [*self.skills, *self.commands]
        if self.mcp is not None:
            items.append(self.mcp)
        if self.hooks is not None:
            items.append(self.hooks)
        return tuple(items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skills": list(self.skills),
            "commands": list(self.commands),
            "mcp": self.mcp,
            "hooks": self.hooks,
        }


@dataclass(frozen=True)
class PluginPackage:
    """Проверенный пакет в памяти. `files` не включает сам ``plugin.json``."""

    id: str
    version: str
    description: str
    engines: str
    capabilities: tuple[str, ...]
    components: PackageComponents
    files: Mapping[str, bytes]
    sha256: str
    exempt: tuple[str, ...] = ()
    engines_event: str | None = None

    def file_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.files))

    def canonical_files(self) -> dict[str, bytes]:
        """All files as written to disk, including canonical `plugin.json`."""
        manifest = json.dumps(self.manifest_dict(), ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        entries = dict(self.files)
        entries[PLUGIN_MANIFEST_NAME] = manifest
        return entries

    def package_digest(self) -> str:
        """Canonical UTF-16-ordered SHA-256 `package-digest` of the installed tree."""
        return compute_package_digest(self.canonical_files())

    def manifest_dict(self) -> dict[str, Any]:
        """Канонический ``plugin.json``: только известные поля, стабильный порядок."""
        return {
            "name": self.id,
            "version": self.version,
            "description": self.description,
            "engines": {"sqwidix": self.engines},
            **({"exempt": list(self.exempt)} if self.exempt else {}),
            "capabilities": list(self.capabilities),
            "components": self.components.to_dict(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "description": self.description,
            "engines": self.engines,
            **({"exempt": list(self.exempt)} if self.exempt else {}),
            **({"engines_event": self.engines_event} if self.engines_event else {}),
            "capabilities": list(self.capabilities),
            "components": self.components.to_dict(),
            "files": list(self.file_names()),
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class InstalledPlugin:
    """Результат установки: без содержимого файлов и без секретов."""

    id: str
    version: str
    scope: str
    plugin_dir: Path
    index_file: Path
    sha256: str
    capabilities: tuple[str, ...]
    components: PackageComponents
    files: tuple[str, ...]
    consent: ConsentRecord
    engines_event: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "scope": self.scope,
            "plugin_dir": str(self.plugin_dir),
            "index_file": str(self.index_file),
            "sha256": self.sha256,
            "capabilities": list(self.capabilities),
            "components": self.components.to_dict(),
            "files": list(self.files),
            "consent": self.consent.to_dict(),
            **({"engines_event": self.engines_event} if self.engines_event else {}),
        }


# --- пути внутри архива ---

def _safe_path(raw: Any, *, code: str = "plugin_path_invalid") -> tuple[str, str]:
    """Относительный путь архива: без `..`, абсолютных, NUL, `\\` и опасных компонентов.

    Валидатор компонентов переиспользуется из ``skills_archive`` точечным импортом:
    guard продукта трактует префикс ``harness.skills*`` как плоскость skills, а
    ``skills_archive`` — чистый core-модуль на stdlib.
    """
    from .skills_archive import SkillArchiveError, check_component

    if not isinstance(raw, str) or not raw:
        raise PluginPackageError(code, "путь должен быть непустой строкой")
    if len(raw) > MAX_PATH_CHARS:
        raise PluginPackageError(code, f"путь длиннее {MAX_PATH_CHARS} символов")
    if "\x00" in raw:
        raise PluginPackageError(code, f"{_clean(raw)}: NUL в пути")
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise PluginPackageError(code, f"{_clean(raw)}: абсолютный путь, `..` или пустой компонент")
    folded: list[str] = []
    for part in parts:
        try:
            folded.append(check_component(part))
        except SkillArchiveError as exc:
            raise PluginPackageError(code, f"{_clean(raw)}: {exc.code}") from exc
    return raw, "/".join(folded)


def _claim_path(
    raw: Any,
    files: Mapping[str, bytes],
    dirs: set[str],
    keys: dict[str, str],
    *,
    code: str = "plugin_path_invalid",
) -> str:
    rel, folded = _safe_path(raw, code=code)
    if rel in files or rel in dirs:
        raise PluginPackageError("plugin_duplicate_path", _clean(rel))
    if folded in keys and keys[folded] != rel:
        raise PluginPackageError("plugin_duplicate_path", f"коллизия имён: {_clean(rel)} и {_clean(keys[folded])}")
    keys[folded] = rel
    return rel


def _check_ancestors(files: Mapping[str, bytes], keys: Mapping[str, str]) -> None:
    """Проверяем после чтения: файл и его потомок могут идти в любом порядке."""
    for folded, rel in keys.items():
        while "/" in folded:
            folded = folded.rpartition("/")[0]
            rel = rel.rpartition("/")[0]
            parent = keys.get(folded)
            if parent is not None and (parent in files or parent != rel):
                raise PluginPackageError("plugin_duplicate_path", f"конфликт родителя: {_clean(rel)}")


# --- чтение архива ---

def _read_tar(data: bytes) -> tuple[dict[str, bytes], set[str]]:
    files: dict[str, bytes] = {}
    dirs: set[str] = set()
    keys: dict[str, str] = {}
    total = 0
    try:
        with tarfile.open(
            fileobj=io.BytesIO(data), mode="r:gz", encoding="utf-8", errors="strict",
        ) as archive:
            count = 0
            for member in archive:
                count += 1
                if count > MAX_MEMBERS:
                    raise PluginPackageError("plugin_too_many_members", f"в архиве больше {MAX_MEMBERS} членов")
                if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
                    raise PluginPackageError(
                        "plugin_member_type", f"{_clean(member.name)}: symlink/hardlink/спец-файл запрещён",
                    )
                if member.sparse is not None or (not member.isdir() and member.linkname):
                    raise PluginPackageError("plugin_member_type", f"{_clean(member.name)}: sparse/linkname запрещены")
                if any(header.startswith("GNU.sparse") for header in member.pax_headers):
                    raise PluginPackageError("plugin_member_type", f"{_clean(member.name)}: GNU.sparse запрещён")
                if member.isdir():
                    rel = _claim_path(member.name, files, dirs, keys)
                    dirs.add(rel)
                    continue
                if member.size < 0 or member.size > MAX_MEMBER_BYTES:
                    raise PluginPackageError(
                        "plugin_member_size", f"{_clean(member.name)}: файл больше {MAX_MEMBER_BYTES} байт",
                    )
                total += member.size
                if total > MAX_TOTAL_BYTES:
                    raise PluginPackageError("plugin_total_size", f"суммарный размер больше {MAX_TOTAL_BYTES} байт")
                rel = _claim_path(member.name, files, dirs, keys)
                stream = archive.extractfile(member)
                if stream is None:
                    raise PluginPackageError("plugin_package_format", f"{_clean(member.name)}: нет данных файла")
                with stream:
                    payload = stream.read(member.size + 1)
                if len(payload) != member.size:
                    raise PluginPackageError("plugin_package_format", f"{_clean(member.name)}: файл обрезан")
                files[rel] = payload
    except PluginPackageError:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError, zlib.error) as exc:
        raise PluginPackageError("plugin_package_format", f"tar.gz не прочитался ({type(exc).__name__})") from exc
    _check_ancestors(files, keys)
    return files, dirs


def _read_zip(data: bytes) -> tuple[dict[str, bytes], set[str]]:
    files: dict[str, bytes] = {}
    dirs: set[str] = set()
    keys: dict[str, str] = {}
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            count = 0
            for info in archive.infolist():
                count += 1
                if count > MAX_MEMBERS:
                    raise PluginPackageError("plugin_too_many_members", f"в архиве больше {MAX_MEMBERS} членов")
                raw = info.filename
                if info.flag_bits & 0x1:
                    raise PluginPackageError("plugin_package_format", f"{_clean(raw)}: зашифрованный zip запрещён")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise PluginPackageError("plugin_package_format", f"{_clean(raw)}: сжатие zip не поддерживается")
                if raw.endswith("/"):
                    rel = _claim_path(raw.rstrip("/"), files, dirs, keys)
                    dirs.add(rel)
                    continue
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise PluginPackageError("plugin_member_type", f"{_clean(raw)}: symlink в zip запрещён")
                if mode not in (0, stat.S_IFREG):
                    raise PluginPackageError("plugin_member_type", f"{_clean(raw)}: спец-файл в zip запрещён")
                if info.file_size < 0 or info.file_size > MAX_MEMBER_BYTES:
                    raise PluginPackageError(
                        "plugin_member_size", f"{_clean(raw)}: файл больше {MAX_MEMBER_BYTES} байт",
                    )
                total += info.file_size
                if total > MAX_TOTAL_BYTES:
                    raise PluginPackageError("plugin_total_size", f"суммарный размер больше {MAX_TOTAL_BYTES} байт")
                rel = _claim_path(raw, files, dirs, keys)
                try:
                    with archive.open(info) as stream:
                        payload = stream.read(MAX_MEMBER_BYTES + 1)
                except (zipfile.BadZipFile, OSError, RuntimeError, zlib.error) as exc:
                    raise PluginPackageError(
                        "plugin_package_format", f"{_clean(raw)}: не прочитать файл ({type(exc).__name__})",
                    ) from exc
                if len(payload) != info.file_size:
                    raise PluginPackageError("plugin_package_format", f"{_clean(raw)}: файл обрезан")
                files[rel] = payload
    except PluginPackageError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError, zlib.error, ValueError) as exc:
        raise PluginPackageError("plugin_package_format", f"zip не прочитался ({type(exc).__name__})") from exc
    _check_ancestors(files, keys)
    return files, dirs


def _read_archive(data: bytes) -> tuple[dict[str, bytes], set[str]]:
    if len(data) > MAX_PACKAGE_BYTES:
        raise PluginPackageError("plugin_archive_size", f"архив больше {MAX_PACKAGE_BYTES} байт")
    if data.startswith(_GZIP_MAGIC):
        return _read_tar(data)
    if data.startswith(_ZIP_MAGICS):
        return _read_zip(data)
    raise PluginPackageError("plugin_package_format", "ожидался zip или tar.gz")


# --- манифест ---

def _pairs_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PluginPackageError("plugin_manifest_invalid", f"повтор ключа {_clean(key, 80)}")
        result[key] = value
    return result


def _decode_manifest(raw: bytes) -> Mapping[str, Any]:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise PluginPackageError("plugin_manifest_size", f"plugin.json больше {MAX_MANIFEST_BYTES} байт")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PluginPackageError("plugin_manifest_invalid", "plugin.json не является валидным UTF-8") from exc
    try:
        payload = json.loads(text, object_pairs_hook=_pairs_without_duplicates)
    except PluginPackageError:
        raise
    except json.JSONDecodeError as exc:
        raise PluginPackageError("plugin_manifest_invalid", f"plugin.json — битый JSON ({exc.msg})") from exc
    if not isinstance(payload, Mapping):
        raise PluginPackageError("plugin_manifest_invalid", "plugin.json должен быть объектом")
    return payload


def _path_list(value: Any, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise PluginPackageError("plugin_component_invalid", f"components.{field} должен быть списком путей")
    if len(value) > MAX_COMPONENT_ITEMS:
        raise PluginPackageError("plugin_component_invalid", f"components.{field}: больше {MAX_COMPONENT_ITEMS} путей")
    return tuple(_safe_path(item, code="plugin_component_invalid")[0] for item in value)


def _single_path(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _safe_path(value, code="plugin_component_invalid")[0]


def _parse_components(value: Any) -> PackageComponents:
    if not isinstance(value, Mapping):
        raise PluginPackageError("plugin_manifest_invalid", "components должен быть объектом")
    unknown = sorted(set(value) - COMPONENT_KEYS)
    if unknown:
        raise PluginPackageError("plugin_component_invalid", f"неизвестные компоненты: {', '.join(unknown)}")
    components = PackageComponents(
        skills=_path_list(value.get("skills"), "skills"),
        commands=_path_list(value.get("commands"), "commands"),
        mcp=_single_path(value.get("mcp"), "mcp"),
        hooks=_single_path(value.get("hooks"), "hooks"),
    )
    declared = components.paths()
    if not declared:
        raise PluginPackageError("plugin_package_invalid", "пакет не объявляет компонентов")
    seen: dict[str, str] = {}
    for field, paths in (
        ("skills", components.skills),
        ("commands", components.commands),
        ("mcp", (components.mcp,) if components.mcp else ()),
        ("hooks", (components.hooks,) if components.hooks else ()),
    ):
        for rel in paths:
            if rel in seen:
                raise PluginPackageError(
                    "plugin_component_invalid", f"путь {_clean(rel)} объявлен дважды ({seen[rel]} и {field})",
                )
            seen[rel] = field
    return components


def _parse_manifest(
    payload: Mapping[str, Any], current_version: str | None,
    emit: Callable[[dict[str, Any]], None] | None,
) -> tuple[PluginManifest, str, PackageComponents, str | None]:
    unknown = sorted(set(payload) - MANIFEST_KEYS)
    if unknown:
        raise PluginPackageError("plugin_manifest_invalid", f"неизвестные ключи манифеста: {', '.join(unknown)}")
    for key in ("name", "version"):
        if key not in payload:
            raise PluginPackageError("plugin_manifest_invalid", f"в манифесте нет обязательного поля {key}")
        if not isinstance(payload[key], str):
            raise PluginPackageError("plugin_manifest_invalid", f"{key} должен быть строкой")
    if "engines" not in payload:
        raise PluginPackageError("plugin_engines_invalid", "engines обязателен для пакета")
    if "components" not in payload:
        raise PluginPackageError("plugin_manifest_invalid", "в манифесте нет обязательного поля components")

    description = payload.get("description", "")
    if not isinstance(description, str) or "\x00" in description or len(description) > MAX_DESCRIPTION_CHARS:
        raise PluginPackageError(
            "plugin_manifest_invalid", f"description должен быть строкой до {MAX_DESCRIPTION_CHARS} символов",
        )

    engines_raw = payload["engines"]
    if not isinstance(engines_raw, Mapping):
        raise PluginPackageError("plugin_engines_invalid", "engines должен быть объектом {sqwidix: спецификатор}")
    unknown_engines = sorted(set(engines_raw) - {"sqwidix"})
    if unknown_engines:
        raise PluginPackageError(
            "plugin_engines_invalid", f"неизвестные движки: {', '.join(unknown_engines)}",
        )
    engines = engines_raw.get("sqwidix")
    if not isinstance(engines, str) or not engines.strip():
        raise PluginPackageError("plugin_engines_invalid", "engines.sqwidix обязателен и не может быть пустым")
    engines = engines.strip()

    capabilities = validate_capabilities(payload.get("capabilities", ()))
    components = _parse_components(payload["components"])

    manifest = PluginManifest(
        id=payload["name"],
        name=payload["name"],
        version=payload["version"],
        kind="package",
        engines=engines,
        capabilities=capabilities,
        exempt=payload.get("exempt", ()),
    )
    check = check_engines(manifest, current=current_version, emit=emit)
    if not check.ok:
        raise PluginPackageError(check.event or "plugin_engines_invalid", check.detail)
    return manifest, description, components, check.event


def _verify_sha256(data: bytes, expected: Any) -> str:
    if not isinstance(expected, str) or _SHA256_RE.fullmatch(expected.strip().lower()) is None:
        raise PluginPackageError("plugin_sha256_required", "sha256 архива обязателен (64 hex-символа)")
    want = expected.strip().lower()
    digest = hashlib.sha256(data).hexdigest()
    if not hmac.compare_digest(digest, want):
        raise PluginPackageError("plugin_sha256_mismatch", f"ожидалось {want}, получено {digest}")
    return digest


SignatureVerifier = Callable[[bytes, bytes, bytes], bool]


@dataclass(frozen=True)
class SignatureVerificationResult:
    """Result of Ed25519 package signature verification."""

    ok: bool
    backend: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "backend": self.backend,
            "reason": self.reason,
        }


def _decode_sig_or_key(value: bytes | bytearray | str, *, allow_base64: bool = False) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if not isinstance(value, str):
        raise PluginPackageError("plugin_signature_invalid", "подпись/ключ должны быть bytes или str")
    text = value.strip()
    if not text:
        return b""
    if allow_base64 and not text.startswith("-----BEGIN "):
        try:
            decoded = base64.b64decode(text, validate=True)
            if decoded:
                return decoded
        except (ValueError, TypeError):
            pass
    return text.encode("utf-8")


def verify_ed25519_signature(
    payload: bytes,
    signature: bytes | bytearray | str,
    public_key: bytes | bytearray | str,
    *,
    verifier: SignatureVerifier | None = None,
    namespace: str = "sqwidix-plugin",
    principal: str = "sqwidix",
    timeout: float = 10.0,
) -> SignatureVerificationResult:
    """H08-S07-08: verify an Ed25519 package signature (fail-closed).

    Uses a caller-supplied pure-stdlib `verifier(payload, signature_bytes, public_key_bytes) -> bool`
    if provided; otherwise falls back to stdlib-subprocess `ssh-keygen -Y verify` (for SSHSIG /
    `ssh-ed25519` keys) or `openssl pkeyutl -verify -rawin` (for PEM public keys).
    """
    if not isinstance(payload, (bytes, bytearray)):
        return SignatureVerificationResult(False, "invalid", "payload_not_bytes")
    data = bytes(payload)
    try:
        sig_bytes = _decode_sig_or_key(signature, allow_base64=True)
        pk_bytes = _decode_sig_or_key(public_key, allow_base64=False)
    except PluginPackageError as exc:
        return SignatureVerificationResult(False, "invalid", exc.code)
    if not sig_bytes or not pk_bytes:
        return SignatureVerificationResult(False, "invalid", "empty_signature_or_key")

    if verifier is not None:
        try:
            verified = bool(verifier(data, sig_bytes, pk_bytes))
        except Exception as exc:  # noqa: BLE001 — fail-closed
            return SignatureVerificationResult(False, "custom", f"verifier_error:{type(exc).__name__}")
        return SignatureVerificationResult(verified, "custom", "" if verified else "signature_invalid")

    is_ssh = (
        b"-----BEGIN SSH SIGNATURE-----" in sig_bytes
        or pk_bytes.lstrip().startswith(b"ssh-ed25519")
    )
    if is_ssh:
        ssh_keygen = shutil.which("ssh-keygen")
        if not ssh_keygen:
            return SignatureVerificationResult(False, "ssh-keygen", "ssh_keygen_unavailable")
        with tempfile.TemporaryDirectory(prefix="sqwidix-sig-ssh-") as tmp_dir:
            tmp = Path(tmp_dir)
            allowed = tmp / "allowed_signers"
            sig_file = tmp / "payload.sig"
            pk_line = pk_bytes.decode("utf-8", errors="replace").strip()
            if not pk_line.startswith(f"{principal} "):
                pk_line = f"{principal} {pk_line}"
            allowed.write_text(pk_line + "\n", encoding="utf-8")
            sig_file.write_bytes(sig_bytes)
            try:
                proc = subprocess.run(
                    [
                        ssh_keygen,
                        "-Y",
                        "verify",
                        "-f",
                        str(allowed),
                        "-I",
                        principal,
                        "-n",
                        namespace,
                        "-s",
                        str(sig_file),
                    ],
                    input=data,
                    shell=False,
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return SignatureVerificationResult(False, "ssh-keygen", f"ssh_keygen_error:{type(exc).__name__}")
            if proc.returncode == 0:
                return SignatureVerificationResult(True, "ssh-keygen", "")
            return SignatureVerificationResult(False, "ssh-keygen", "signature_invalid")

    openssl = shutil.which("openssl")
    if not openssl:
        return SignatureVerificationResult(False, "openssl", "openssl_unavailable")
    with tempfile.TemporaryDirectory(prefix="sqwidix-sig-ssl-") as tmp_dir:
        tmp = Path(tmp_dir)
        pub_file = tmp / "pub.pem"
        sig_file = tmp / "payload.sig"
        msg_file = tmp / "payload.bin"
        pub_file.write_bytes(pk_bytes)
        sig_file.write_bytes(sig_bytes)
        msg_file.write_bytes(data)
        try:
            proc = subprocess.run(
                [
                    openssl,
                    "pkeyutl",
                    "-verify",
                    "-pubin",
                    "-inkey",
                    str(pub_file),
                    "-rawin",
                    "-in",
                    str(msg_file),
                    "-sigfile",
                    str(sig_file),
                ],
                shell=False,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return SignatureVerificationResult(False, "openssl", f"openssl_error:{type(exc).__name__}")
        if proc.returncode == 0:
            return SignatureVerificationResult(True, "openssl", "")
        return SignatureVerificationResult(False, "openssl", "signature_invalid")


def _enforce_signature(
    payload: bytes,
    *,
    signature: bytes | bytearray | str | None,
    public_key: bytes | bytearray | str | None,
    require_signature: bool,
    signature_verifier: SignatureVerifier | None,
) -> None:
    if not require_signature and signature is None:
        return
    if signature is None or public_key is None:
        raise PluginPackageError(
            "plugin_signature_required",
            "требуется Ed25519 подпись и публичный ключ пакета",
        )
    result = verify_ed25519_signature(
        payload,
        signature,
        public_key,
        verifier=signature_verifier,
    )
    if not result.ok:
        raise PluginPackageError(
            "plugin_signature_invalid",
            f"проверка подписи не прошла ({result.backend}: {result.reason})",
        )


def _normalize_ceiling(
    ceiling: CapabilityCeiling | Iterable[str] | None,
    *,
    plugin_id: str = "",
) -> CapabilityCeiling | None:
    if ceiling is None:
        return None
    if isinstance(ceiling, CapabilityCeiling):
        return ceiling
    return CapabilityCeiling(allowed=tuple(ceiling), plugin_id=plugin_id)


def parse_plugin_package(
    data: bytes | bytearray,
    *,
    expected_sha256: str,
    current_version: str | None = None,
    emit: Callable[[dict[str, Any]], None] | None = None,
    signature: bytes | bytearray | str | None = None,
    public_key: bytes | bytearray | str | None = None,
    require_signature: bool = False,
    signature_verifier: SignatureVerifier | None = None,
    capability_ceiling: CapabilityCeiling | Iterable[str] | None = None,
) -> PluginPackage:
    """Проверить zip/tar.gz целиком в памяти. Никакой записи на диск не делает."""
    if not isinstance(data, (bytes, bytearray)):
        raise PluginPackageError("plugin_package_invalid", "ожидались байты архива")
    payload = bytes(data)
    if len(payload) > MAX_PACKAGE_BYTES:
        raise PluginPackageError("plugin_archive_size", f"архив больше {MAX_PACKAGE_BYTES} байт")
    digest = _verify_sha256(payload, expected_sha256)
    _enforce_signature(
        payload,
        signature=signature,
        public_key=public_key,
        require_signature=require_signature,
        signature_verifier=signature_verifier,
    )
    files, dirs = _read_archive(payload)
    if PLUGIN_MANIFEST_NAME in dirs:
        raise PluginPackageError("plugin_manifest_missing", f"{PLUGIN_MANIFEST_NAME} в корне — каталог")
    manifest_raw = files.get(PLUGIN_MANIFEST_NAME)
    if manifest_raw is None:
        raise PluginPackageError("plugin_manifest_missing", f"в корне архива нет {PLUGIN_MANIFEST_NAME}")
    parsed = _decode_manifest(manifest_raw)
    manifest, description, components, event = _parse_manifest(parsed, current_version, emit)
    ceiling = _normalize_ceiling(capability_ceiling, plugin_id=manifest.id)
    if ceiling is not None:
        ceiling.check(manifest.capabilities, plugin_id=manifest.id)
    for rel in components.paths():
        if rel in dirs or rel not in files:
            raise PluginPackageError("plugin_component_invalid", f"компонент {_clean(rel)} отсутствует в архиве")
    body = {rel: content for rel, content in files.items() if rel != PLUGIN_MANIFEST_NAME}
    return PluginPackage(
        id=manifest.id,
        version=manifest.version,
        description=description,
        engines=manifest.engines,
        exempt=manifest.exempt,
        engines_event=event,
        capabilities=manifest.capabilities,
        components=components,
        files=body,
        sha256=digest,
    )


# --- установка ---

def _read_source(source: bytes | bytearray | Path | str) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    if not isinstance(source, (str, Path)):
        raise PluginPackageError("plugin_package_invalid", "источник — байты архива или путь к файлу")
    path = Path(source)
    try:
        info = path.stat()
    except OSError as exc:
        raise PluginPackageError("plugin_package_invalid", f"архив недоступен ({type(exc).__name__})") from exc
    if not stat.S_ISREG(info.st_mode):
        raise PluginPackageError("plugin_package_invalid", "источник не является обычным файлом")
    if info.st_size > MAX_PACKAGE_BYTES:
        raise PluginPackageError("plugin_archive_size", f"архив больше {MAX_PACKAGE_BYTES} байт")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise PluginPackageError("plugin_package_invalid", f"не прочитать архив ({type(exc).__name__})") from exc


def _plugin_root(workspace: Path, scope: str, home: Path | None) -> Path:
    if scope == "project":
        return workspace / ".harness" / "plugins"
    base = Path(home).expanduser() if home is not None else Path.home()
    return base / ".config" / "sqwidix" / "plugins"


def _read_preimage(path: Path, *, max_bytes: int, code: str, what: str) -> bytes | None:
    if path.is_symlink():
        raise PluginPackageError(code, f"{what} — symlink; чтение и запись запрещены")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PluginPackageError(code, f"не проверить {what} ({type(exc).__name__})") from exc
    if not stat.S_ISREG(info.st_mode):
        raise PluginPackageError(code, f"{what} — не обычный файл")
    if info.st_size > max_bytes:
        raise PluginPackageError(code, f"{what} больше {max_bytes} байт")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise PluginPackageError(code, f"не прочитать {what} ({type(exc).__name__})") from exc


def _parse_index(preimage: bytes | None) -> dict[str, dict[str, Any]]:
    if preimage is None:
        return {}
    try:
        payload = json.loads(preimage.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginPackageError("plugin_index_invalid", f"plugins-index.json — битый JSON ({type(exc).__name__})") from exc
    if not isinstance(payload, dict) or payload.get("version", 1) != 1:
        raise PluginPackageError("plugin_index_invalid", "plugins-index.json должен быть объектом версии 1")
    items = payload.get("plugins", [])
    if not isinstance(items, list):
        raise PluginPackageError("plugin_index_invalid", "в plugins-index.json отсутствует массив plugins")
    records: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise PluginPackageError("plugin_index_invalid", "запись plugins-index.json без id")
        if item["id"] in records:
            raise PluginPackageError("plugin_duplicate_id", f"id {_clean(item['id'])} повторяется в индексе")
        records[item["id"]] = item
    return records


def _mkdir_chain(path: Path) -> list[Path]:
    missing: list[Path] = []
    current = path
    while True:
        if current.is_symlink():
            raise PluginPackageError("plugin_install_failed", f"{current} — symlink; установка отменена")
        if current.exists():
            if not current.is_dir():
                raise PluginPackageError("plugin_install_failed", f"{current} — не каталог")
            break
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    created: list[Path] = []
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except OSError as exc:
            for made in reversed(created):
                try:
                    made.rmdir()
                except OSError:
                    pass
            raise PluginPackageError(
                "plugin_install_failed", f"не создать {directory} ({type(exc).__name__})",
            ) from exc
        created.append(directory)
    return created


def _write_staging(staging: Path, package: PluginPackage) -> None:
    manifest = json.dumps(package.manifest_dict(), ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    entries = dict(package.files)
    entries[PLUGIN_MANIFEST_NAME] = manifest
    try:
        for rel in sorted(entries):
            atomic_write_bytes(staging / rel, entries[rel], workspace=staging, mode=0o600, create_parents=True)
    except ToolError as exc:
        raise PluginPackageError("plugin_install_failed", f"не записать staging: {exc}") from exc
    except OSError as exc:
        raise PluginPackageError("plugin_install_failed", f"не записать staging ({type(exc).__name__})") from exc


def _write_index(index_file: Path, records: Mapping[str, Mapping[str, Any]]) -> None:
    body = {"version": 1, "plugins": [records[key] for key in sorted(records)]}
    text = json.dumps(body, ensure_ascii=False, indent=2) + "\n"
    try:
        atomic_write_text(index_file, text, encoding="utf-8", mode=0o600, create_parents=True)
    except ToolError as exc:
        raise PluginPackageError("plugin_index_invalid", f"не записать plugins-index.json: {exc}") from exc
    except OSError as exc:
        raise PluginPackageError(
            "plugin_index_invalid", f"не записать plugins-index.json ({type(exc).__name__})",
        ) from exc


def _validate_destination(root: Path, target: Path, records: Mapping[str, Any], plugin_id: str) -> None:
    if root.is_symlink():
        raise PluginPackageError("plugin_install_failed", f"{root} — symlink; установка отменена")
    if root.exists() and not root.is_dir():
        raise PluginPackageError("plugin_install_failed", f"{root} — не каталог")
    try:
        info = target.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PluginPackageError("plugin_install_failed", f"не проверить {target} ({type(exc).__name__})") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PluginPackageError("plugin_duplicate_id", f"id {plugin_id} уже занят: {target}")
    if plugin_id not in records:
        raise PluginPackageError(
            "plugin_duplicate_id",
            f"каталог {target} уже существует и не записан plugins-index.json; установка отменена",
        )


def _inspect_installed_for_diff(
    target: Path,
    existing_record: Mapping[str, Any],
    package: PluginPackage,
) -> UpdateConsentDiff | None:
    """Compute security-surface diff against an existing installed plugin directory."""
    try:
        installed_files = _read_directory_tree(target)
    except (PluginPackageError, OSError):
        return None
    manifest_raw = installed_files.get(PLUGIN_MANIFEST_NAME)
    if manifest_raw is None:
        return None
    try:
        parsed = _decode_manifest(manifest_raw)
        old_caps = validate_capabilities(parsed.get("capabilities", ()))
        old_components = _parse_components(parsed.get("components"))
    except (PluginError, ValueError):
        return None
    old_body = {rel: content for rel, content in installed_files.items() if rel != PLUGIN_MANIFEST_NAME}
    return compute_update_consent_diff(
        old_capabilities=old_caps,
        old_hooks_path=old_components.hooks,
        old_mcp_path=old_components.mcp,
        old_files=old_body,
        new_capabilities=package.capabilities,
        new_hooks_path=package.components.hooks,
        new_mcp_path=package.components.mcp,
        new_files=package.files,
    )


def install_plugin_package(
    source: bytes | bytearray | Path | str,
    *,
    expected_sha256: str,
    workspace: Path | str,
    scope: str = "project",
    consent: str | Iterable[str] = (),
    home: Path | None = None,
    now: datetime | None = None,
    emit: Callable[[dict[str, Any]], None] | None = None,
    security_scan: bool = True,
    update_diff_consent: bool = False,
    reconsent_approved: bool = False,
    signature: bytes | bytearray | str | None = None,
    public_key: bytes | bytearray | str | None = None,
    require_signature: bool = False,
    signature_verifier: SignatureVerifier | None = None,
    capability_ceiling: CapabilityCeiling | Iterable[str] | None = None,
) -> InstalledPlugin:
    """Установить пакет: staging → atomic rename, security scan, consent-гейт и откат при любой ошибке."""
    if scope not in SCOPES:
        raise PluginPackageError("plugin_scope_invalid", f"неизвестный scope {_clean(scope, 40)!r}; допустимо: {', '.join(SCOPES)}")
    workspace_path = Path(workspace)
    if not workspace_path.is_dir():
        raise PluginPackageError("plugin_install_failed", "workspace должен быть существующим каталогом")
    harness_dir = workspace_path / ".harness"
    if harness_dir.is_symlink():
        raise PluginPackageError("plugin_install_failed", ".harness — symlink; установка отменена")

    package = parse_plugin_package(
        _read_source(source),
        expected_sha256=expected_sha256,
        emit=emit,
        signature=signature,
        public_key=public_key,
        require_signature=require_signature,
        signature_verifier=signature_verifier,
        capability_ceiling=capability_ceiling,
    )
    if security_scan:
        scan_report = scan_plugin_files(package.files)
        if not scan_report.ok:
            first = scan_report.findings[0]
            raise PluginPackageError(
                "plugin_security_scan_failed",
                f"{len(scan_report.findings)} finding(s), first: {first.category}/{first.rule} in {_clean(first.file, 80)}",
            )

    root = _plugin_root(workspace_path, scope, home)
    index_file = root / INDEX_NAME
    index_preimage = _read_preimage(
        index_file, max_bytes=MAX_INDEX_BYTES, code="plugin_index_invalid", what="plugins-index.json",
    )
    records = _parse_index(index_preimage)
    target = root / package.id
    _validate_destination(root, target, records, package.id)

    store_path = consent_store_path(workspace_path)
    load_consents(store_path)  # Проверка формата до изменения файлов пакета.
    consent_preimage = _read_preimage(
        store_path, max_bytes=MAX_CONSENT_STORE_BYTES, code="capability_store_invalid", what="store согласий",
    )

    granted: tuple[str, ...]
    skip_reconsent = False
    update_diff: UpdateConsentDiff | None = None
    if update_diff_consent and target.exists() and package.id in records:
        existing_rec = records[package.id]
        existing_sha = existing_rec.get("sha256")
        existing_consent = (
            find_consent(store_path, package.id, existing_sha)
            if isinstance(existing_sha, str) and _SHA256_RE.fullmatch(existing_sha) is not None
            else None
        )
        update_diff = _inspect_installed_for_diff(target, existing_rec, package)
        if (
            update_diff is not None
            and not update_diff.requires_reconsent
            and existing_consent is not None
            and set(package.capabilities).issubset(set(existing_consent.capabilities))
        ):
            skip_reconsent = True
            granted = package.capabilities

    if not skip_reconsent:
        if update_diff is not None and update_diff.requires_reconsent and not package.capabilities and not reconsent_approved:
            raise CapabilityError(
                f"для обновления плагина {_clean(package.id, 80)} требуется повторное согласие ({', '.join(update_diff.reasons)})",
                "capability_consent_required",
            )
        granted = require_consent(package.capabilities, consent, plugin_id=package.id)

    staging: Path | None = None
    retired: Path | None = None
    published = False
    consent_touched = index_touched = False
    created_dirs: list[Path] = []
    try:
        created_dirs = _mkdir_chain(root)
        candidate = root / f".{package.id}.stage-{uuid.uuid4().hex[:8]}"
        candidate.mkdir()
        staging = candidate
        _write_staging(staging, package)
        if target.exists():
            backup = root / f".{package.id}.old-{uuid.uuid4().hex[:8]}"
            os.rename(target, backup)
            retired = backup
        os.rename(staging, target)
        staging = None
        published = True

        consent_touched = True
        consent_record = grant_consent(
            store_path, package.id, package.sha256, granted, now=now,
        )
        installed_at = utc_now_iso(now)
        record = {
            "id": package.id,
            "version": package.version,
            "sha256": package.sha256,
            "capabilities": list(package.capabilities),
            "components": package.components.to_dict(),
            "installed_at": installed_at,
            "scope": scope,
        }
        updated = dict(records)
        updated[package.id] = record
        index_touched = True
        _write_index(index_file, updated)
    except BaseException as exc:
        failures: list[str] = []
        for transient in (staging, target if published else None):
            if transient is not None:
                try:
                    shutil.rmtree(transient)
                except FileNotFoundError:
                    pass
                except OSError:
                    failures.append("cleanup")
        if retired is not None:
            try:
                os.rename(retired, target)
            except OSError:
                # Это единственная исходная копия. Не удалять её даже при двойном сбое.
                failures.insert(0, f"исходный каталог: {retired.name}")
        for touched, path, preimage, label in (
            (index_touched, index_file, index_preimage, "index"),
            (consent_touched, store_path, consent_preimage, "consent"),
        ):
            if not touched:
                continue
            try:
                if preimage is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(path, preimage, mode=0o600)
            except (OSError, ToolError):
                failures.append(label)
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        if failures:
            error = PluginPackageError("plugin_recovery_required", "откат не завершён: " + ", ".join(failures))
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                exc.add_note(str(error))
                raise
            raise error from None
        if isinstance(exc, (KeyboardInterrupt, SystemExit, PluginError)):
            raise
        raise PluginPackageError("plugin_install_failed", f"установка не удалась ({type(exc).__name__})") from exc
    if retired is not None:
        shutil.rmtree(retired, ignore_errors=True)

    # H08-S10-12 / H08-S10-15: automatically reset stale external grants when version/digest changes.
    grants_file = workspace_path / ".harness" / "plugin-grants.json"
    if grants_file.exists():
        from .plugins_store import get_active_plugin_grant

        get_active_plugin_grant(
            workspace_path,
            package.id,
            version=package.version,
            package_digest=package.package_digest(),
            auto_reset=True,
        )

    installed_files = tuple(sorted((*package.file_names(), PLUGIN_MANIFEST_NAME)))
    return InstalledPlugin(
        id=package.id,
        version=package.version,
        scope=scope,
        plugin_dir=target,
        index_file=index_file,
        sha256=package.sha256,
        capabilities=package.capabilities,
        components=package.components,
        files=installed_files,
        consent=consent_record,
        engines_event=package.engines_event,
    )


def update_plugin_package(
    source: bytes | bytearray | Path | str,
    *,
    expected_sha256: str,
    workspace: Path | str,
    scope: str = "project",
    consent: str | Iterable[str] = (),
    reconsent_approved: bool = False,
    home: Path | None = None,
    now: datetime | None = None,
    emit: Callable[[dict[str, Any]], None] | None = None,
    security_scan: bool = True,
    signature: bytes | bytearray | str | None = None,
    public_key: bytes | bytearray | str | None = None,
    require_signature: bool = False,
    signature_verifier: SignatureVerifier | None = None,
    capability_ceiling: CapabilityCeiling | Iterable[str] | None = None,
) -> InstalledPlugin:
    """H08-S01-05: update an installed plugin using update-diff consent."""
    return install_plugin_package(
        source,
        expected_sha256=expected_sha256,
        workspace=workspace,
        scope=scope,
        consent=consent,
        home=home,
        now=now,
        emit=emit,
        security_scan=security_scan,
        update_diff_consent=True,
        reconsent_approved=reconsent_approved,
        signature=signature,
        public_key=public_key,
        require_signature=require_signature,
        signature_verifier=signature_verifier,
        capability_ceiling=capability_ceiling,
    )


# --- H08-S10-12 / H08-S10-15: Throwaway preflight check with 40-char git SHA pinning ---

@dataclass(frozen=True)
class PreflightResult:
    """Result of throwaway preflight verification of a git plugin source."""

    pinned_sha: str
    package_digest: str
    inventory: str
    files: tuple[str, ...]
    manifest: Mapping[str, Any] | None
    scan_findings: tuple[ScanFinding, ...]
    audit_entries: tuple[PluginAuditEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "pinned_sha": self.pinned_sha,
            "package_digest": self.package_digest,
            "files": list(self.files),
            "manifest": dict(self.manifest) if self.manifest is not None else None,
            "scan_findings": [finding.to_dict() for finding in self.scan_findings],
            "audit_entries": [entry.to_dict() for entry in self.audit_entries],
        }


def preflight_git_plugin_source(
    repo_source: str | Path,
    *,
    expected_sha: str | None = None,
    plugin_id: str = "preflight",
    security_scan: bool = True,
    timeout: float = 30.0,
) -> PreflightResult:
    """Run a throwaway preflight check in a temporary directory and pin the full 40-char git SHA.

    The temporary directory is always cleaned up before returning. All git invocations use
    argv-only `subprocess.run(..., shell=False)` and produce `PluginAuditEntry` records
    (`argv` + `sha256(stdout/stderr)`).
    """
    pinned_expected = pin_git_sha(expected_sha) if expected_sha is not None else None
    source_str = str(repo_source)
    if not source_str or "\x00" in source_str or source_str.startswith("-"):
        raise PluginPackageError("plugin_preflight_failed", "некорректный источник репозитория")

    from .shadow_git import sanitize_git_env

    if not source_str.startswith("https://"):
        if "::" in source_str or not Path(source_str).is_dir():
            raise PluginPackageError("plugin_preflight_failed", "разрешены только HTTPS и локальные каталоги")
        source_str = str(Path(source_str).resolve())
    git_env = sanitize_git_env(git_dir=".")
    git_env.pop("GIT_DIR")
    git_env["GIT_ALLOW_PROTOCOL"] = "https:file"
    hardened = [
        "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never",
        "-c", "core.symlinks=false", "-c", "submodule.recurse=false",
    ]

    audit_entries: list[PluginAuditEntry] = []

    def _run_git(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
        validated = validate_plugin_argv([argv[0], *hardened, *argv[1:]])
        proc = subprocess.run(
            list(validated),
            env=git_env,
            shell=False,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        audit_entries.append(
            build_audit_entry(
                plugin_id,
                validated,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                status="ok" if proc.returncode == 0 else "error",
            )
        )
        if proc.returncode != 0:
            raise PluginPackageError("plugin_preflight_failed", f"git команда завершилась с кодом {proc.returncode}")
        return proc

    with tempfile.TemporaryDirectory(prefix="sqwidix-plugin-preflight-") as tmp_dir:
        checkout_dir = Path(tmp_dir) / "repo"
        _run_git(["git", "clone", "--no-checkout", "--no-local", "--", source_str, str(checkout_dir)])
        target_ref = pinned_expected if pinned_expected is not None else "HEAD"
        _run_git(["git", "-C", str(checkout_dir), "checkout", "--detach", target_ref])
        rev_proc = _run_git(["git", "-C", str(checkout_dir), "rev-parse", "--verify", "HEAD^{commit}"])
        resolved_sha = pin_git_sha(rev_proc.stdout.decode("ascii", errors="strict").strip())
        if pinned_expected is not None and not hmac.compare_digest(resolved_sha, pinned_expected):
            raise PluginPackageError(
                "plugin_git_sha_mismatch",
                f"ожидался {pinned_expected}, получено {resolved_sha}",
            )

        files = _read_directory_tree(checkout_dir, ignore_git_dir=True)
        inventory = canonical_package_inventory(files)
        digest = hashlib.sha256(inventory.encode("utf-8")).hexdigest()

        manifest: Mapping[str, Any] | None = None
        if PLUGIN_MANIFEST_NAME in files:
            manifest = _decode_manifest(files[PLUGIN_MANIFEST_NAME])

        scan_findings: tuple[ScanFinding, ...] = ()
        if security_scan:
            report = scan_plugin_files(files)
            scan_findings = report.findings
            if not report.ok:
                first = report.findings[0]
                raise PluginPackageError(
                    "plugin_security_scan_failed",
                    f"preflight: {first.category}/{first.rule} in {_clean(first.file, 80)}",
                )

    return PreflightResult(
        pinned_sha=resolved_sha,
        package_digest=digest,
        inventory=inventory,
        files=tuple(sorted(files)),
        manifest=manifest,
        scan_findings=scan_findings,
        audit_entries=tuple(audit_entries),
    )


__all__ = [
    "COMPONENT_KEYS",
    "GIT_SHA40_RE",
    "INDEX_NAME",
    "MANIFEST_KEYS",
    "MAX_INDEX_BYTES",
    "MAX_MANIFEST_BYTES",
    "MAX_MEMBERS",
    "MAX_MEMBER_BYTES",
    "MAX_PACKAGE_BYTES",
    "MAX_TOTAL_BYTES",
    "PLUGIN_MANIFEST_NAME",
    "SCOPES",
    "InstalledPlugin",
    "PackageComponents",
    "PluginPackage",
    "PluginPackageError",
    "PreflightResult",
    "SignatureVerificationResult",
    "SignatureVerifier",
    "canonical_package_inventory",
    "canonical_tree_hash",
    "compute_directory_package_digest",
    "compute_package_digest",
    "install_plugin_package",
    "parse_plugin_package",
    "pin_git_sha",
    "preflight_git_plugin_source",
    "update_plugin_package",
    "verify_ed25519_signature",
]
