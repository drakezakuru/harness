"""Open-core граница: публичное ядро харнесса и приватные расширения через один манифест.

Публичный OSS-репо содержит только ядро и оркестрацию: lifecycle, scheduler/placer,
субагенты, session+resume, skills, memory, prompt/mode, node-orchestration и
generic roles. Приватные фичи (keyscan, account-reg, freebie hunters) живут ВНЕ
публичного дерева и подключаются тем же интерфейсом манифеста.

Фиксированные точки контракта:

* ``MANIFEST_FORMAT`` — ``harness-extension-v1``; один формат для публичного ядра
  и для внешних приватных плагинов.
* ``origin`` — ``public`` или ``external``. Публичный манифест не может называть
  приватный вид扩展ения; внешний манифест не может называться публичным.
* ``PUBLIC_CORE`` — полный перечень оркестрационных возможностей публичного ядра;
  ``GENERIC_SKILLS`` — ровно шесть generic-навыков; ``GENERIC_ROLES`` — роли ядра.
* Секреты представлены только ``SecretRef`` (имя, env, путь к файлу 600). Поля
  со значением секрета в манифесте отсутствуют; значения отклоняются валидатором.
* ``SecretProvider`` — чистый интерфейс резолва. Реализация живёт вне публичного
  репо; публичный код не содержит ключей и не логирует значения.
* Канонические байты: UTF-8, ``ensure_ascii=False``, ``sort_keys=True``,
  ``separators=(",", ":")``; ``manifest_id`` — hex SHA-256 этих байт.
* ``scan_public_tree`` проверяет, что в публичном дереве нет приватных модулей,
  приватных импортов и значений секретов.

Модуль использует только стандартную библиотеку и не импортирует backend/dontdo.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import __version__

MANIFEST_FORMAT = "harness-extension-v1"
BOUNDARY_MARKER = "H-OSS-BOUNDARY"

ORIGIN_PUBLIC = "public"
ORIGIN_EXTERNAL = "external"
ORIGINS = frozenset({ORIGIN_PUBLIC, ORIGIN_EXTERNAL})

KIND_CORE = "core"
KIND_SKILL = "skill"
PRIVATE_KINDS = frozenset({"keyscan", "account-reg", "freebie-hunter"})
KINDS = frozenset({KIND_CORE, KIND_SKILL}) | PRIVATE_KINDS

PUBLIC_CORE = frozenset(
    {
        "lifecycle",
        "scheduler",
        "placer",
        "subagents",
        "session",
        "resume",
        "skills",
        "memory",
        "prompt",
        "mode",
        "node-orchestration",
        "roles",
    }
)
GENERIC_SKILLS = frozenset(
    {"navigation", "research-citations", "implementation", "tests", "review", "report"}
)
GENERIC_ROLES = frozenset({"researcher", "browser", "coder", "lead"})

MAX_ITEMS = 64
MAX_TEXT = 128
KEYS = frozenset(
    {"format", "name", "origin", "kind", "capabilities", "skills", "entrypoint", "secret_refs", "version"}
)
REF_KEYS = frozenset({"name", "env", "path"})

_IDENT = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
_REF_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_MODULE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*\Z")
_VERSION = re.compile(r"[0-9]+(\.[0-9]+){0,3}\Z")
_SCAN_SUFFIXES = frozenset({".py", ".json", ".toml", ".yaml", ".yml", ".md", ".txt"})
_SKIP_DIRS = frozenset({".git", "__pycache__", ".venv", "node_modules", ".mypy_cache", ".pytest_cache"})

SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_key", re.compile(r"sk-[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("telegram_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
)


class BoundaryError(ValueError):
    """Fail-closed отказ. Сообщение — короткий код, не пользовательский ввод и не значение секрета."""


def find_secret_value(text: object) -> str | None:
    """Код шаблона значения секрета в тексте или ``None``. Само значение не возвращается."""
    if not isinstance(text, str):
        return None
    for code, pattern in SECRET_VALUE_PATTERNS:
        if pattern.search(text) is not None:
            return code
    return None


def _text(value: object, code: str, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT:
        raise BoundaryError(code)
    if pattern is not None and pattern.fullmatch(value) is None:
        raise BoundaryError(code)
    if find_secret_value(value) is not None:
        raise BoundaryError("secret_value")
    return value


def _name(value: object) -> str:
    return _text(value, "name", _IDENT)


def _ref_name(value: object) -> str:
    return _text(value, "secret_ref_name", _REF_NAME)


def _module(value: object) -> str:
    if value == "":
        return value
    return _text(value, "entrypoint", _MODULE)


def _version(value: object) -> str:
    return _text(value, "version", _VERSION)


def _items(value: object, code: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, Mapping)):
        raise BoundaryError(code)
    try:
        raw = tuple(value)
    except TypeError:
        raise BoundaryError(code) from None
    if len(raw) > MAX_ITEMS:
        raise BoundaryError("too_many_items")
    ordered = tuple(sorted(_name(item) for item in raw))
    if len(set(ordered)) != len(ordered):
        raise BoundaryError("duplicate_item")
    return ordered


def _private_name(value: str) -> bool:
    normalized = value.lower().replace("_", "-").replace(".", "-")
    parts = {part for part in normalized.split("-") if part}
    return any(kind in normalized or kind in parts for kind in PRIVATE_KINDS)


def _secret_path(value: object) -> str:
    if value == "":
        return value
    path = _text(value, "secret_ref_path")
    if not path.startswith("/") or "\x00" in path or any(ord(char) < 32 for char in path):
        raise BoundaryError("secret_ref_path")
    return path


@dataclass(frozen=True)
class SecretRef:
    """Описание МЕСТА секрета. Ни одного поля со значением ключа."""

    name: str
    env: str = ""
    path: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "env": self.env, "path": self.path}


def make_secret_ref(name: object, env: object = "", path: object = "") -> SecretRef:
    return SecretRef(
        _ref_name(name),
        _text(env, "secret_ref_env", _REF_NAME) if env != "" else "",
        _secret_path(path),
    )


def _coerce_ref(item: object) -> SecretRef:
    if isinstance(item, SecretRef):
        return make_secret_ref(item.name, item.env, item.path)
    if isinstance(item, Mapping) and set(item) == REF_KEYS:
        return make_secret_ref(item["name"], item["env"], item["path"])
    raise BoundaryError("secret_ref_shape")


def parse_secret_refs(items: Iterable[object]) -> tuple[SecretRef, ...]:
    if isinstance(items, (str, bytes, Mapping)):
        raise BoundaryError("secret_refs_shape")
    ordered = tuple(sorted((_coerce_ref(item) for item in items), key=lambda ref: ref.name))
    if len(ordered) > MAX_ITEMS:
        raise BoundaryError("too_many_secret_refs")
    if len({ref.name for ref in ordered}) != len(ordered):
        raise BoundaryError("duplicate_secret_ref")
    return ordered


@dataclass(frozen=True)
class ExtensionManifest:
    """Один формат для публичного ядра и внешних приватных плагинов."""

    name: str
    origin: str
    kind: str
    capabilities: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    entrypoint: str = ""
    secret_refs: tuple[SecretRef, ...] = ()
    version: str = "1"

    def as_dict(self) -> dict[str, Any]:
        return {
            "format": MANIFEST_FORMAT,
            "name": self.name,
            "origin": self.origin,
            "kind": self.kind,
            "capabilities": list(self.capabilities),
            "skills": list(self.skills),
            "entrypoint": self.entrypoint,
            "secret_refs": [ref.as_dict() for ref in self.secret_refs],
            "version": self.version,
        }


def make_manifest(
    name: object,
    origin: object,
    kind: object,
    capabilities: Iterable[object] = (),
    skills: Iterable[object] = (),
    entrypoint: object = "",
    secret_refs: Iterable[object] = (),
    version: object = "1",
) -> ExtensionManifest:
    if origin not in ORIGINS:
        raise BoundaryError("origin")
    if not isinstance(kind, str) or kind not in KINDS:
        raise BoundaryError("kind")
    return ExtensionManifest(
        _name(name),
        origin,
        kind,
        _items(capabilities, "capabilities"),
        _items(skills, "skills"),
        _module(entrypoint),
        parse_secret_refs(secret_refs),
        _version(version),
    )


def parse_manifest(item: object) -> ExtensionManifest:
    if not isinstance(item, Mapping) or set(item) != KEYS:
        raise BoundaryError("manifest_shape")
    if item["format"] != MANIFEST_FORMAT:
        raise BoundaryError("manifest_format")
    return make_manifest(
        item["name"],
        item["origin"],
        item["kind"],
        item["capabilities"],
        item["skills"],
        item["entrypoint"],
        item["secret_refs"],
        item["version"],
    )


def canonical_bytes(manifest: ExtensionManifest) -> bytes:
    return json.dumps(
        manifest.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def manifest_id(manifest: ExtensionManifest) -> str:
    return hashlib.sha256(canonical_bytes(manifest)).hexdigest()


def parse_canonical_bytes(data: bytes) -> ExtensionManifest:
    try:
        item = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise BoundaryError("manifest_json") from None
    manifest = parse_manifest(item)
    if canonical_bytes(manifest) != data:
        raise BoundaryError("manifest_not_canonical")
    return manifest


def assert_public_boundary(manifest: ExtensionManifest) -> None:
    if manifest.origin != ORIGIN_PUBLIC:
        raise BoundaryError("not_public")
    if manifest.kind not in {KIND_CORE, KIND_SKILL}:
        raise BoundaryError("public_kind")
    if _private_name(manifest.name):
        raise BoundaryError("public_name")
    if any(capability not in PUBLIC_CORE for capability in manifest.capabilities):
        raise BoundaryError("public_capability")
    if any(skill not in GENERIC_SKILLS for skill in manifest.skills):
        raise BoundaryError("public_skill")
    if any(ref.path and not ref.path.startswith("/") for ref in manifest.secret_refs):
        raise BoundaryError("public_secret_path")
    if any(_private_name(part) for part in manifest.entrypoint.split(".")):
        raise BoundaryError("public_entrypoint")
    _assert_no_values(manifest)


def assert_private_boundary(manifest: ExtensionManifest) -> None:
    if manifest.origin != ORIGIN_EXTERNAL:
        raise BoundaryError("not_external")
    if manifest.kind not in KINDS:
        raise BoundaryError("private_kind")
    _assert_no_values(manifest)


def _assert_no_values(manifest: ExtensionManifest) -> None:
    for value in (
        manifest.name, manifest.origin, manifest.kind, manifest.entrypoint, manifest.version,
        *manifest.capabilities, *manifest.skills,
        *(part for ref in manifest.secret_refs for part in (ref.name, ref.env, ref.path)),
    ):
        if find_secret_value(value) is not None:
            raise BoundaryError("secret_value")


def is_public(manifest: ExtensionManifest) -> bool:
    return manifest.origin == ORIGIN_PUBLIC and manifest.kind in {KIND_CORE, KIND_SKILL}


def is_private(manifest: ExtensionManifest) -> bool:
    return manifest.origin == ORIGIN_EXTERNAL and manifest.kind in KINDS


class SecretProvider(Protocol):
    """Резолв секретов по ссылке. Реализация — вне публичного репо; публичный код не видит значений."""

    def resolve(self, ref: SecretRef) -> str:
        ...


def assert_external_location(directory: Path, public_root: Path | None = None) -> Path:
    root = (public_root or Path(__file__).resolve().parent).resolve()
    target = directory.resolve()
    if target == root or root in target.parents:
        raise BoundaryError("external_inside_public")
    return target


def load_external_manifests(directory: Path, *, public_root: Path | None = None) -> tuple[ExtensionManifest, ...]:
    """Прочитать приватные манифесты из каталога ВНЕ публичного дерева."""
    target = assert_external_location(directory, public_root)
    if not target.is_dir():
        raise BoundaryError("external_not_dir")
    manifests: list[ExtensionManifest] = []
    for path in sorted(target.glob("*.json")):
        if path.is_symlink():
            raise BoundaryError("external_manifest_symlink")
        if not path.is_file():
            continue
        try:
            item = json.loads(path.read_bytes().decode("utf-8"))
        except (UnicodeError, ValueError):
            raise BoundaryError("external_manifest_json") from None
        manifest = parse_manifest(item)
        assert_private_boundary(manifest)
        manifests.append(manifest)
    if len({manifest.name for manifest in manifests}) != len(manifests):
        raise BoundaryError("external_duplicate_name")
    return tuple(manifests)


@dataclass(frozen=True)
class BoundaryReport:
    private_modules: tuple[str, ...]
    secret_values: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.private_modules and not self.secret_values


def _private_imports(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots = [node.module.split(".")[0]]
        else:
            continue
        if any(_private_name(root) for root in roots):
            return True
    return False


def scan_public_tree(root: Path) -> BoundaryReport:
    """Найти приватные модули/импорты и значения секретов в публичном дереве."""
    base = root.resolve()
    if not base.is_dir():
        raise BoundaryError("public_root_not_dir")
    private: list[str] = []
    secrets: list[str] = []
    for path in sorted(base.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(base)
        parts = relative.parts
        if any(part in _SKIP_DIRS for part in parts[:-1]):
            continue
        rel = relative.as_posix()
        if any(_private_name(Path(part).stem) for part in parts):
            private.append(rel)
        if path.suffix.lower() not in _SCAN_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".py":
            try:
                tree = ast.parse(text)
            except SyntaxError:
                tree = None
            if tree is not None and _private_imports(tree):
                private.append(rel)
        for code, pattern in SECRET_VALUE_PATTERNS:
            if pattern.search(text) is not None:
                secrets.append(f"{rel}:{code}")
    return BoundaryReport(tuple(dict.fromkeys(private)), tuple(dict.fromkeys(secrets)))


def assert_public_tree_clean(root: Path) -> BoundaryReport:
    report = scan_public_tree(root)
    if report.private_modules:
        raise BoundaryError("public_tree_private_modules")
    if report.secret_values:
        raise BoundaryError("public_tree_secret_values")
    return report


PUBLIC_CORE_MANIFEST = ExtensionManifest(
    name="harness-core",
    origin=ORIGIN_PUBLIC,
    kind=KIND_CORE,
    capabilities=tuple(sorted(PUBLIC_CORE)),
    skills=tuple(sorted(GENERIC_SKILLS)),
    entrypoint="harness",
    version=__version__,
)

__all__ = [
    "BOUNDARY_MARKER",
    "GENERIC_ROLES",
    "GENERIC_SKILLS",
    "KEYS",
    "KINDS",
    "KIND_CORE",
    "KIND_SKILL",
    "MANIFEST_FORMAT",
    "ORIGINS",
    "ORIGIN_EXTERNAL",
    "ORIGIN_PUBLIC",
    "PRIVATE_KINDS",
    "PUBLIC_CORE",
    "PUBLIC_CORE_MANIFEST",
    "SECRET_VALUE_PATTERNS",
    "BoundaryError",
    "BoundaryReport",
    "SecretProvider",
    "SecretRef",
    "assert_external_location",
    "assert_private_boundary",
    "assert_public_boundary",
    "assert_public_tree_clean",
    "canonical_bytes",
    "find_secret_value",
    "is_private",
    "is_public",
    "load_external_manifests",
    "make_manifest",
    "make_secret_ref",
    "manifest_id",
    "parse_canonical_bytes",
    "parse_manifest",
    "parse_secret_refs",
    "scan_public_tree",
]
