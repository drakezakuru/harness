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

import hashlib
import hmac
import io
import json
import os
import re
import shutil
import stat
import tarfile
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
    ConsentRecord,
    consent_store_path,
    grant_consent,
    load_consents,
    require_consent,
    utc_now_iso,
    validate_capabilities,
)
from .plugins import PluginError, PluginManifest, check_engines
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


def parse_plugin_package(
    data: bytes | bytearray,
    *,
    expected_sha256: str,
    current_version: str | None = None,
    emit: Callable[[dict[str, Any]], None] | None = None,
) -> PluginPackage:
    """Проверить zip/tar.gz целиком в памяти. Никакой записи на диск не делает."""
    if not isinstance(data, (bytes, bytearray)):
        raise PluginPackageError("plugin_package_invalid", "ожидались байты архива")
    payload = bytes(data)
    if len(payload) > MAX_PACKAGE_BYTES:
        raise PluginPackageError("plugin_archive_size", f"архив больше {MAX_PACKAGE_BYTES} байт")
    digest = _verify_sha256(payload, expected_sha256)
    files, dirs = _read_archive(payload)
    if PLUGIN_MANIFEST_NAME in dirs:
        raise PluginPackageError("plugin_manifest_missing", f"{PLUGIN_MANIFEST_NAME} в корне — каталог")
    manifest_raw = files.get(PLUGIN_MANIFEST_NAME)
    if manifest_raw is None:
        raise PluginPackageError("plugin_manifest_missing", f"в корне архива нет {PLUGIN_MANIFEST_NAME}")
    parsed = _decode_manifest(manifest_raw)
    manifest, description, components, event = _parse_manifest(parsed, current_version, emit)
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
) -> InstalledPlugin:
    """Установить пакет: staging → atomic rename, consent-гейт и откат при любой ошибке."""
    if scope not in SCOPES:
        raise PluginPackageError("plugin_scope_invalid", f"неизвестный scope {_clean(scope, 40)!r}; допустимо: {', '.join(SCOPES)}")
    workspace_path = Path(workspace)
    if not workspace_path.is_dir():
        raise PluginPackageError("plugin_install_failed", "workspace должен быть существующим каталогом")
    harness_dir = workspace_path / ".harness"
    if harness_dir.is_symlink():
        raise PluginPackageError("plugin_install_failed", ".harness — symlink; установка отменена")

    package = parse_plugin_package(_read_source(source), expected_sha256=expected_sha256, emit=emit)
    granted = require_consent(package.capabilities, consent, plugin_id=package.id)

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


__all__ = [
    "COMPONENT_KEYS",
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
    "install_plugin_package",
    "parse_plugin_package",
]
