"""Облачный маркетплейс скиллов: поиск по удалённому реестру и установка в локальный кэш.

Работает только на stdlib (`urllib.request`, `hashlib`, `json`, `tarfile`) без внешних зависимостей.
По умолчанию грузит индекс по HTTPS, проверяет размер и опциональный SHA-256,
и сохраняет `SKILL.md` + запись в `skills-index.json`, совместимую с `skills_kb`.

S137-12: мультифайловые скиллы распространяются tar-архивом (поле `archive` в индексе);
архив проходит строгую проверку `skills_archive.validate_skill_archive` целиком в памяти,
до записи на диск; `sha256` в индексе обязателен и сверяется с байтами архива.

S137-13: установка имеет явный scope — `global` (кэш пользователя, прежнее поведение по
умолчанию) или `project` (каталог рабочей папки проекта, читаемый прогрессивным индексом).
Назначение вычисляется отдельным планом (`plan_marketplace_install`) и печатается ДО записи.

S138-04: модель записи индекса расширена до общего индекса расширений — `kind`
(`skill|mcp|hook|command|plugin`, отсутствие поля → `skill`), `version`, `engines`, `icon`.
Старые поля и разбор индекса сохранены: индексы без новых полей продолжают работать для
skill. `sha256` обязателен при установке любого kind (проверяется до скачивания компонента);
URL компонентов — относительные от реестра или тот же origin, `https` (явный localhost
допустим как тестовый путь); `icon` — только относительный безопасный путь и не скачивается.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from harness._env import getenv
from harness.atomic_write import atomic_write_bytes, atomic_write_text
from harness.network_gate import NetworkDeniedError, NetworkGate, fetch_pinned_public_bytes, resolve_and_validate_public_ip
from harness.skills_archive import (
    ARCHIVE_SUFFIXES,
    MAX_ARCHIVE_BYTES,
    SkillArchiveError,
    check_component,
    skill_meta,
    validate_skill_archive,
)

from .port import ToolError

DEFAULT_REGISTRY_URL = "https://raw.githubusercontent.com/drakezakuru/harness/refs/heads/main/skills/skills-index.json"
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_SKILL_BYTES = 512 * 1024
MAX_ICON_PATH_CHARS = 512
VALID_TARGETS: tuple[str, ...] = ("harness", "claude", "codex", "antigravity", "hermes", "all")
SCOPES: tuple[str, ...] = ("project", "global")
KINDS: tuple[str, ...] = ("skill", "mcp", "hook", "command", "plugin")
DEFAULT_KIND = "skill"
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TOKEN_RE = re.compile(r"[a-z0-9а-яё]+")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class MarketplaceError(RuntimeError):
    """Ошибка обращения к удалённому реестру скиллов или валидации пакета.

    `code` — машинный код (S138-04); текст сообщения остаётся человекочитаемым и не
    содержит credentials. Старые вызовы `MarketplaceError("…")` получают
    `marketplace_error`.
    """

    def __init__(self, message: str, code: str = "marketplace_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class MarketplaceSkill:
    name: str
    description: str
    tags: tuple[str, ...]
    path: str
    url: str | None = None
    sha256: str | None = None
    visibility: str = "public"
    archive: str | None = None
    kind: str = DEFAULT_KIND
    version: str | None = None
    engines: str = ""
    icon: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "path": self.path,
            "visibility": self.visibility,
            "kind": self.kind,
        }
        if self.url:
            out["url"] = self.url
        if self.sha256:
            out["sha256"] = self.sha256
        if self.archive:
            out["archive"] = self.archive
        if self.version:
            out["version"] = self.version
        if self.engines:
            out["engines"] = self.engines
        if self.icon:
            out["icon"] = self.icon
        return out


@dataclass(frozen=True)
class InstallDestination:
    """Одно место записи скилла: каталог скилла и индекс этого корня."""

    target: str
    root: Path
    skill_dir: Path
    index_file: Path


@dataclass(frozen=True)
class InstallPlan:
    """S137-13: назначение установки, вычисленное до сети и до записи."""

    name: str
    scope: str
    destinations: tuple[InstallDestination, ...]

    def lines(self) -> list[str]:
        scope_note = "project (рабочая папка проекта)" if self.scope == "project" else "global (кэш пользователя)"
        return [
            f"назначение [{d.target}] scope={self.scope} {scope_note}: {d.skill_dir}{os.sep}"
            f" (индекс: {d.index_file})"
            for d in self.destinations
        ]


@dataclass(frozen=True)
class InstalledSkill:
    name: str
    skill_dir: Path
    skill_file: Path
    index_file: Path
    sha256: str
    targets: tuple[str, ...] = ("harness",)
    installed_paths: tuple[Path, ...] = ()
    scope: str = "global"
    destinations: tuple[InstallDestination, ...] = ()


def resolve_target_roots(
    target: str = "harness",
    *,
    target_root: Path | None = None,
    home: Path | None = None,
    scope: str = "global",
    workspace: Path | None = None,
) -> list[tuple[str, Path]]:
    if target not in VALID_TARGETS:
        raise MarketplaceError(f"неизвестный target {target!r}; допустимо: {', '.join(VALID_TARGETS)}")
    if scope not in SCOPES:
        raise MarketplaceError(f"неизвестный scope {scope!r}; допустимо: {', '.join(SCOPES)}")
    if scope == "project":
        if workspace is None:
            raise MarketplaceError("для scope=project нужен workspace — корень рабочей папки проекта")
        base = Path(workspace).expanduser().resolve()
        marker = base / ".harness"
        if marker.is_symlink() or (marker / "skills").is_symlink():
            # Тот же пол, что и у загрузчика скиллов (workspace_capabilities): symlink-каталог не читается
            # как источник скиллов — и не должен становиться местом записи.
            raise MarketplaceError("scope=project: .harness/skills не должен быть symlink")
        mapping: dict[str, Path] = {
            "harness": (target_root or base / ".harness" / "skills").resolve(),
            "claude": (base / ".claude" / "skills").resolve(),
            "codex": (base / ".codex" / "skills").resolve(),
            "antigravity": (base / ".gemini" / "antigravity" / "skills").resolve(),
            "hermes": (base / ".hermes" / "skills").resolve(),
        }
    else:
        base_home = (home or Path.home()).resolve()
        mapping = {
            "harness": (target_root or default_cache_root()).resolve(),
            "claude": (base_home / ".claude" / "skills").resolve(),
            "codex": (base_home / ".codex" / "skills").resolve(),
            "antigravity": (base_home / ".gemini" / "antigravity" / "skills").resolve(),
            "hermes": (base_home / ".hermes" / "skills").resolve(),
        }
    if target == "all":
        return [(key, mapping[key]) for key in ("harness", "claude", "codex", "antigravity", "hermes")]
    return [(target, mapping[target])]


def plan_marketplace_install(
    slug: str,
    *,
    target_root: Path | None = None,
    target: str = "harness",
    home: Path | None = None,
    scope: str = "global",
    workspace: Path | None = None,
) -> InstallPlan:
    """S137-13: куда попадёт скилл. Без сети и без записи — печатается владельцу до установки."""
    _validate_slug(slug)
    pairs = resolve_target_roots(target, target_root=target_root, home=home, scope=scope, workspace=workspace)
    destinations = tuple(
        InstallDestination(name, root, root / slug, root / "skills-index.json") for name, root in pairs
    )
    return InstallPlan(slug, scope, destinations)


def default_cache_root() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    if base:
        return Path(base) / "harness" / "skills"
    return Path.home() / ".cache" / "sqwidix" / "skills"


def default_registry_url() -> str:
    return getenv("SKILLS_REGISTRY_URL") or DEFAULT_REGISTRY_URL


def _origin_of(url: str) -> tuple[str, str, int]:
    """Origin по RFC 6454: схема + хост (casefold) + эффективный порт.

    Сравнение `netloc` строкой ошибочно (`example.test` и `example.test:443` — один
    origin). Ошибка разбора/порта — `index_url_invalid`.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").casefold()
        port = parts.port
    except ValueError as exc:
        raise MarketplaceError("некорректный URL компонента", code="index_url_invalid") from exc
    scheme = parts.scheme.casefold()
    if not scheme or not host:
        raise MarketplaceError("URL компонента должен содержать схему и хост", code="index_url_invalid")
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else 0
    return scheme, host, port


def _same_origin(left: str, right: str) -> bool:
    return _origin_of(left) == _origin_of(right)


def _display_url(url: str) -> str:
    """URL без query и credentials — только для сообщения об ошибке (без токенов)."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "<url>"
    host = parts.hostname or ""
    return f"{parts.scheme}://{host}{parts.path}" if host else "<url>"


def _validate_url(url: str) -> str:
    """HTTPS-only; HTTP — только явному localhost для тестов. Credentials отвергаются."""
    if not isinstance(url, str):
        raise MarketplaceError("URL должен быть строкой", code="index_url_invalid")
    candidate = url.strip()
    if not candidate or len(candidate) > 2048:
        raise MarketplaceError("недопустимый URL реестра (разрешён только https)", code="index_url_invalid")
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in candidate):
        raise MarketplaceError("URL содержит пробелы или управляющие символы", code="index_url_invalid")
    try:
        parsed = urllib.parse.urlsplit(candidate)
        parsed.port  # noqa: B018 — проверка корректности порта
    except ValueError as exc:
        raise MarketplaceError("некорректный URL реестра", code="index_url_invalid") from exc
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise MarketplaceError("URL с учётными данными запрещён", code="index_url_invalid")
    host = (parsed.hostname or "").casefold()
    if parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        # Явный localhost — тестовый путь (как в skills_sources); публичные хосты только https.
        return candidate
    if parsed.scheme != "https" or not parsed.netloc:
        raise MarketplaceError("недопустимый URL реестра (разрешён только https)", code="index_url_invalid")
    try:
        resolve_and_validate_public_ip(candidate)
    except NetworkDeniedError as exc:
        raise MarketplaceError(str(exc), code="index_url_invalid") from exc
    return candidate


def _safe_relative_path(raw: Any, *, what: str) -> str:
    """Относительный путь компонента: без `..`, `.`, пустых сегментов, `\\`, `:` и NUL."""
    if not isinstance(raw, str):
        raise MarketplaceError(f"{what}: путь должен быть строкой", code="index_path_unsafe")
    text = raw.strip()
    if not text:
        raise MarketplaceError(f"{what}: пустой путь", code="index_path_unsafe")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text) or "\\" in text or ":" in text:
        raise MarketplaceError(f"{what}: недопустимые символы в пути", code="index_path_unsafe")
    parts = text.lstrip("/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MarketplaceError(f"{what}: абсолютный путь, `..` или пустой компонент", code="index_path_unsafe")
    return "/".join(parts)


def _resolve_icon(raw: Any) -> str | None:
    """`icon` — относительный безопасный путь; абсолютные URL и traversal запрещены."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise MarketplaceError("icon должен быть относительным путём", code="index_icon_invalid")
    text = raw.strip()
    if not text or len(text) > MAX_ICON_PATH_CHARS:
        raise MarketplaceError("icon пуст или превысил структурный предел длины", code="index_icon_invalid")
    if text.startswith(("/", "\\")) or "\\" in text or ":" in text or "://" in text:
        raise MarketplaceError("icon должен быть относительным безопасным путём", code="index_icon_invalid")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MarketplaceError("icon: абсолютный путь или traversal запрещены", code="index_icon_invalid")
    try:
        for part in parts:
            check_component(part)
    except SkillArchiveError as exc:
        raise MarketplaceError(f"небезопасный icon: {exc.code}", code="index_icon_invalid") from exc
    return text


def _resolve_kind(item: Mapping[str, Any]) -> str:
    raw = item.get("kind")
    if raw is None:
        return DEFAULT_KIND
    if not isinstance(raw, str) or raw not in KINDS:
        raise MarketplaceError(
            f"неизвестный kind записи индекса; допустимо: {', '.join(KINDS)}",
            code="index_kind_invalid",
        )
    return raw


def _resolve_version(item: Mapping[str, Any]) -> str | None:
    raw = item.get("version")
    if raw is None:
        return None
    if not isinstance(raw, str) or _VERSION_RE.fullmatch(raw) is None:
        raise MarketplaceError("version в индексе должна быть X.Y.Z", code="index_version_invalid")
    return raw


def _resolve_engines(item: Mapping[str, Any]) -> str:
    raw = item.get("engines")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise MarketplaceError("engines в индексе должен быть строкой-спецификатором", code="index_engines_invalid")
    text = raw.strip()
    if not text:
        return ""
    # Ленивый импорт: marketplace — продуктовая плоскость, plugins — ядро; цикл импортов не нужен.
    from .plugins import EnginesSpec, PluginEnginesError

    try:
        EnginesSpec.parse(text)
    except PluginEnginesError as exc:
        raise MarketplaceError(f"некорректный engines: {exc}", code="index_engines_invalid") from exc
    return text


def resolve_component_url(registry_url: str, reference: Any, *, what: str = "компонент") -> str:
    """Разрешить URL компонента: относительный от реестра или абсолютный тот же origin.

    Проверка origin выполняется ПОСЛЕ urljoin; абсолютный URL чужого origin и `http`
    отвергаются. Редиректы за пределы origin запрещены на уровне `_fetch_bytes`.
    """
    if not isinstance(reference, str):
        raise MarketplaceError(f"{what}: URL должен быть строкой", code="index_url_invalid")
    ref = reference.strip()
    if not ref or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in ref):
        raise MarketplaceError(f"{what}: пустой URL или управляющие символы", code="index_url_invalid")
    if "\\" in ref:
        raise MarketplaceError(f"{what}: обратные слэши в URL запрещены", code="index_url_invalid")
    try:
        parts = urllib.parse.urlsplit(ref)
    except ValueError as exc:
        raise MarketplaceError(f"{what}: некорректный URL", code="index_url_invalid") from exc
    if parts.scheme or parts.netloc or ref.startswith("//"):
        candidate = _validate_url(ref)
    else:
        relative = _safe_relative_path(ref, what=what)
        candidate = _validate_url(urllib.parse.urljoin(registry_url, relative))
    if not _same_origin(registry_url, candidate):
        raise MarketplaceError(f"cross-origin URL {what} запрещён", code="index_origin_forbidden")
    return candidate


def _validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not _SLUG_RE.match(slug) or ".." in slug:
        raise MarketplaceError(f"недопустимое имя скилла: {slug!r}", code="index_name_invalid")
    return slug


def require_sha256(entry: MarketplaceSkill) -> str:
    """Обязательный SHA-256 записи индекса: проверяется до скачивания и до записи."""
    raw = entry.sha256
    if not raw:
        raise MarketplaceError(
            f"для установки {entry.name} (kind={entry.kind}) обязателен sha256 в индексе",
            code="index_sha256_required",
        )
    digest = raw.strip().lower()
    if _SHA256_RE.fullmatch(digest) is None:
        raise MarketplaceError(
            f"sha256 для {entry.name} должен быть 64 hex-символа",
            code="index_sha256_invalid",
        )
    return digest


def _fetch_bytes(url: str, *, max_bytes: int, timeout: float = 10.0, gate: NetworkGate | None = None) -> bytes:
    _validate_url(url)
    host = (urllib.parse.urlsplit(url).hostname or "").casefold()
    if gate is None and host in _LOOPBACK_HOSTS:
        # Явный localhost — тестовый путь; для публичных хостов остаётся проверка публичного IP.
        gate = NetworkGate(enabled=True, allow_loopback=True, ask_fn=lambda *_args: "allow_once")
    try:
        data, _ = fetch_pinned_public_bytes(
            url,
            headers={"User-Agent": "sqwidix-skills-marketplace/1"},
            timeout=timeout,
            max_bytes=max_bytes,
            gate=gate,
            allow_cross_origin_redirect=False,
        )
    except Exception as exc:  # noqa: BLE001
        raise MarketplaceError(f"не удалось скачать {_display_url(url)}: {exc}") from exc
    return data


def fetch_verified_bytes(
    url: str,
    *,
    expected_sha256: str,
    name: str,
    max_bytes: int,
    timeout: float = 10.0,
) -> tuple[bytes, str]:
    """Скачать компонент и сверить обязательный SHA-256 из индекса (единый пол)."""
    expected = expected_sha256.strip().lower() if isinstance(expected_sha256, str) else ""
    if _SHA256_RE.fullmatch(expected) is None:
        raise MarketplaceError(f"sha256 для {name} должен быть 64 hex-символа", code="index_sha256_invalid")
    content = _fetch_bytes(url, max_bytes=max_bytes, timeout=timeout)
    digest = hashlib.sha256(content).hexdigest()
    if not hmac.compare_digest(digest, expected):
        raise MarketplaceError(
            f"не совпала SHA-256 для {name}: ожидалось {expected}, получено {digest}",
            code="index_sha256_mismatch",
        )
    return content, digest


def _resolve_skill_url(registry_url: str, entry: MarketplaceSkill) -> str:
    if entry.url:
        return resolve_component_url(registry_url, entry.url, what="скилла")
    rel = _safe_relative_path(entry.path, what="путь скилла")
    return resolve_component_url(registry_url, f"{rel}/SKILL.md", what="скилла")


def _resolve_archive_url(registry_url: str, entry: MarketplaceSkill) -> str:
    """S137-12: путь tar-архива в индексе — относительный, в том же origin, с явным суффиксом."""
    reference = _safe_relative_path(entry.archive, what="путь архива скилла")
    parts = reference.split("/")
    if any(_SLUG_RE.match(part) is None for part in parts):
        raise MarketplaceError(
            f"небезопасный путь архива скилла в индексе: {entry.archive!r}", code="index_path_unsafe",
        )
    if not any(reference.endswith(suffix) for suffix in ARCHIVE_SUFFIXES):
        raise MarketplaceError(
            f"архив скилла должен быть {', '.join(ARCHIVE_SUFFIXES)}: {reference!r}",
            code="index_path_unsafe",
        )
    return resolve_component_url(registry_url, reference, what="архива скилла")


def parse_marketplace_index(payload: Mapping[str, Any]) -> list[MarketplaceSkill]:
    """Разобрать уже декодированный sqwidix-индекс `{"skills": [...]}`.

    S137-11: общий разбор для одиночного реестра и нескольких источников; формат один и тот же.
    S138-04: `kind`/`version`/`engines`/`icon` валидируются строго, если присутствуют;
    отсутствие `kind` — legacy-запись skill. Неизвестные прочие поля, как и раньше, не мешают
    (старые индексы и сторонние поля остаются читаемыми). `sha256` при разборе может
    отсутствовать — обязательность проверяется на установке (`require_sha256`).
    """
    items = payload.get("skills") if isinstance(payload, Mapping) else None
    if not isinstance(items, list):
        raise MarketplaceError("в индексе отсутствует массив skills", code="index_invalid")
    out: list[MarketplaceSkill] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or not _SLUG_RE.match(name):
            continue
        tags_raw = item.get("tags") or []
        tags = tuple(str(t) for t in tags_raw if isinstance(t, str))
        out.append(
            MarketplaceSkill(
                name=name,
                description=str(item.get("description") or ""),
                tags=tags,
                path=str(item.get("path") or name),
                url=str(item["url"]) if isinstance(item.get("url"), str) else None,
                sha256=str(item["sha256"]) if isinstance(item.get("sha256"), str) else None,
                visibility=str(item.get("visibility") or "public"),
                archive=str(item["archive"]) if isinstance(item.get("archive"), str) else None,
                kind=_resolve_kind(item),
                version=_resolve_version(item),
                engines=_resolve_engines(item),
                icon=_resolve_icon(item.get("icon")),
            )
        )
    return out


def rank_marketplace_skills(
    query: str,
    entries: list[MarketplaceSkill],
    *,
    limit: int = 20,
) -> list[MarketplaceSkill]:
    """S137-11: единое ранжирование запроса для одиночного реестра и поиска по источникам."""
    q_tokens = set(_TOKEN_RE.findall(query.lower()))
    if not q_tokens:
        return entries[:limit]
    scored: list[tuple[int, MarketplaceSkill]] = []
    for entry in entries:
        name_t = set(_TOKEN_RE.findall(entry.name.lower()))
        tags_t = set(_TOKEN_RE.findall(" ".join(entry.tags).lower()))
        desc_t = set(_TOKEN_RE.findall(entry.description.lower()))
        score = 3 * len(q_tokens & name_t) + 2 * len(q_tokens & tags_t) + len(q_tokens & desc_t)
        if score > 0:
            scored.append((score, entry))
    scored.sort(key=lambda pair: (-pair[0], pair[1].name))
    return [entry for _, entry in scored[:limit]]


def fetch_marketplace_index(
    registry_url: str | None = None,
    *,
    timeout: float = 10.0,
) -> list[MarketplaceSkill]:
    url = _validate_url(registry_url or default_registry_url())
    raw = _fetch_bytes(url, max_bytes=MAX_INDEX_BYTES, timeout=timeout)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MarketplaceError(f"битый JSON индекса: {exc}", code="index_invalid") from exc
    if not isinstance(payload, Mapping):
        raise MarketplaceError("в индексе отсутствует массив skills", code="index_invalid")
    return parse_marketplace_index(payload)


def search_marketplace(
    query: str,
    *,
    registry_url: str | None = None,
    limit: int = 20,
    timeout: float = 10.0,
) -> list[MarketplaceSkill]:
    entries = fetch_marketplace_index(registry_url, timeout=timeout)
    return rank_marketplace_skills(query, entries, limit=limit)


def _load_index_entries(index_file: Path) -> list[dict[str, Any]]:
    if not index_file.exists():
        return []
    try:
        loaded = json.loads(index_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    skills = loaded.get("skills") if isinstance(loaded, dict) else None
    return [s for s in skills if isinstance(s, dict)] if isinstance(skills, list) else []


def _write_index_entry(destination: InstallDestination, match: MarketplaceSkill, digest: str, *,
                       archive: bool, output: Path, files: int | None = None) -> None:
    """Подготовить обновлённый skills-index.json; действующий индекс пока не меняем."""
    entries = [s for s in _load_index_entries(destination.index_file) if s.get("name") != match.name]
    entry: dict[str, Any] = {
        "name": match.name,
        "description": match.description,
        "tags": list(match.tags),
        "path": match.name,
        "sha256": digest,
        "visibility": match.visibility,
    }
    if archive:
        entry["format"] = "archive"
        entry["files"] = int(files or 0)
    entries.append(entry)
    atomic_write_text(
        output,
        json.dumps({"version": 1, "skills": entries}, ensure_ascii=False, indent=2) + "\n",
        mode=0o600,
        create_parents=True,
    )


def _managed_by_marketplace(destination: InstallDestination, slug: str) -> bool:
    return any(entry.get("name") == slug for entry in _load_index_entries(destination.index_file))


@dataclass
class _Publication:
    """Перенос одного подготовленного файла/каталога; резерв остаётся вне staging."""

    staged: Path
    target: Path
    previous: Path | None = None
    published: bool = False

    def publish(self) -> None:
        if self.target.exists():
            backup = self.target.with_name(f".{self.target.name}.old-{uuid.uuid4().hex}")
            os.rename(self.target, backup)
            self.previous = backup
        os.rename(self.staged, self.target)
        self.published = True

    def restore(self) -> None:
        if self.published:
            os.rename(self.target, self.staged)
        if self.previous is not None:
            os.rename(self.previous, self.target)

    def discard_previous(self) -> None:
        if self.previous is None:
            return
        if self.previous.is_dir():
            shutil.rmtree(self.previous, ignore_errors=True)
        else:
            self.previous.unlink(missing_ok=True)


def _make_dirs(path: Path, created: list[Path]) -> None:
    if path.is_dir():
        return
    if not path.parent.is_dir() and path.parent != path:
        _make_dirs(path.parent, created)
    path.mkdir()
    created.append(path)


def _check_output_file(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MarketplaceError("назначение — ссылка или не обычный файл", code="index_write_failed")


def _publish_skills(
    destinations: tuple[InstallDestination, ...],
    match: MarketplaceSkill,
    digest: str,
    files: Mapping[str, bytes],
    *,
    archive: bool,
) -> None:
    """Подготовить все назначения, затем опубликовать скиллы и индексы одной транзакцией."""
    created: list[Path] = []
    stages: list[Path] = []
    changes: list[_Publication] = []
    committed = False
    try:
        for dest in destinations:
            _check_output_file(dest.index_file)
            if dest.skill_dir.is_symlink() or (dest.skill_dir.exists() and not dest.skill_dir.is_dir()):
                raise MarketplaceError("назначение скилла — symlink или не каталог; установка отменена")
            if archive and dest.skill_dir.exists() and not _managed_by_marketplace(dest, match.name):
                raise MarketplaceError("каталог скилла уже существует и не записан маркетплейсом")
            _make_dirs(dest.root, created)
            stage = dest.root / f".{match.name}.stage-{uuid.uuid4().hex}"
            stage.mkdir(mode=0o700)
            stages.append(stage)
            payload = stage / "payload"
            if archive:
                payload.mkdir()
                for rel in sorted(files):
                    atomic_write_bytes(payload / rel, files[rel], workspace=payload, mode=0o600, create_parents=True)
                target = dest.skill_dir
            else:
                target = dest.skill_dir / "SKILL.md"
                _check_output_file(target)
                atomic_write_bytes(payload, files["SKILL.md"], mode=0o600)
            index = stage / "skills-index.json"
            _write_index_entry(dest, match, digest, archive=archive, files=len(files), output=index)
            changes.extend((_Publication(payload, target), _Publication(index, dest.index_file)))

        for change in changes:
            _make_dirs(change.target.parent, created)
            change.publish()
        committed = True
    except BaseException as exc:
        failures: list[str] = []
        for change in reversed(changes):
            try:
                change.restore()
            except OSError:
                # Не трогаем резерв, если вернуть его на место не удалось.
                failures.append((change.previous or change.target).name)
        if failures:
            message = "откат скилла не завершён; проверьте: " + ", ".join(failures)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                exc.add_note(message)
                raise
            raise MarketplaceError(message, code="index_recovery_required") from None
        if isinstance(exc, (OSError, ToolError)):
            raise MarketplaceError(
                f"не удалось записать скилл {match.name}: {type(exc).__name__}", code="index_write_failed",
            ) from None
        raise
    finally:
        for stage in stages:
            shutil.rmtree(stage, ignore_errors=True)
        if not committed:
            for directory in reversed(created):
                try:
                    directory.rmdir()
                except OSError:
                    pass
    # Удалять старые экземпляры можно только после публикации всех индексов.
    for change in changes:
        try:
            change.discard_previous()
        except OSError:
            pass


def install_marketplace_skill(
    slug: str,
    *,
    registry_url: str | None = None,
    target_root: Path | None = None,
    target: str = "harness",
    home: Path | None = None,
    scope: str = "global",
    workspace: Path | None = None,
    timeout: float = 10.0,
) -> InstalledSkill:
    """Скачать и установить скилл. Назначение вычисляется до сети; см. `plan_marketplace_install`.

    S138-04: индекс может быть смешанным; для `skills install` выбирается только запись
    `kind=skill` (у старых индексов kind отсутствует и трактуется как skill).
    """
    _validate_slug(slug)
    destinations = plan_marketplace_install(
        slug, target_root=target_root, target=target, home=home, scope=scope, workspace=workspace
    ).destinations
    reg_url = _validate_url(registry_url or default_registry_url())
    entries = fetch_marketplace_index(reg_url, timeout=timeout)
    match = next((e for e in entries if e.name == slug and e.kind == "skill"), None)
    if match is None:
        raise MarketplaceError(f"скилл {slug!r} не найден в реестре", code="index_not_found")
    return _install_entry(match, reg_url, scope, destinations, timeout=timeout)


def install_marketplace_entry(
    entry: MarketplaceSkill,
    *,
    registry_url: str | None = None,
    target_root: Path | None = None,
    target: str = "harness",
    home: Path | None = None,
    scope: str = "global",
    workspace: Path | None = None,
    timeout: float = 10.0,
) -> InstalledSkill:
    """Установить уже выбранную запись индекса (S138-04): без повторного поиска/скачивания индекса.

    Маршрут для `kind=skill` — тот же код, что и у `install_marketplace_skill`. Обязательный
    `sha256` проверяется до скачивания компонента и до любой записи.
    """
    if entry.kind != "skill":
        raise MarketplaceError(
            f"запись {entry.name!r} имеет kind={entry.kind!r}, а не skill",
            code="index_kind_invalid",
        )
    destinations = plan_marketplace_install(
        entry.name, target_root=target_root, target=target, home=home, scope=scope, workspace=workspace
    ).destinations
    reg_url = _validate_url(registry_url or default_registry_url())
    return _install_entry(entry, reg_url, scope, destinations, timeout=timeout)


def _install_entry(
    match: MarketplaceSkill,
    reg_url: str,
    scope: str,
    destinations: tuple[InstallDestination, ...],
    *,
    timeout: float,
) -> InstalledSkill:
    """Общий путь установки skill-записи: sha256 → URL same-origin → скачивание → запись."""
    expected = require_sha256(match)
    if match.archive:
        return _install_from_archive(match, reg_url, scope, destinations, expected=expected, timeout=timeout)
    return _install_single_file(match, reg_url, scope, destinations, expected=expected, timeout=timeout)


def _install_from_archive(
    match: MarketplaceSkill, reg_url: str, scope: str,
    destinations: tuple[InstallDestination, ...], *, expected: str, timeout: float,
) -> InstalledSkill:
    slug = match.name
    url = _resolve_archive_url(reg_url, match)
    content, digest = fetch_verified_bytes(
        url, expected_sha256=expected, name=slug, max_bytes=MAX_ARCHIVE_BYTES, timeout=timeout,
    )
    try:
        archive = validate_skill_archive(content, slug)
    except SkillArchiveError as exc:
        raise MarketplaceError(f"скилл {slug}: архив отклонён — {exc.code}: {exc.detail}", code=exc.code) from exc

    return _finish_install(destinations, match, digest, scope, archive.files, archive=True)


def _install_single_file(
    match: MarketplaceSkill, reg_url: str, scope: str,
    destinations: tuple[InstallDestination, ...], *, expected: str, timeout: float,
) -> InstalledSkill:
    slug = match.name
    skill_url = _resolve_skill_url(reg_url, match)
    content, digest = fetch_verified_bytes(
        skill_url, expected_sha256=expected, name=slug, max_bytes=MAX_SKILL_BYTES, timeout=timeout,
    )
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MarketplaceError(f"SKILL.md для {slug} не является валидным UTF-8", code="index_skill_invalid") from exc
    try:
        # S137-12 (тот же пол, дешевле): объявленный в frontmatter `name` обязан совпадать с id.
        skill_meta(text, slug, required=False)
    except SkillArchiveError as exc:
        raise MarketplaceError(
            f"скилл {slug}: SKILL.md отклонён — {exc.code}: {exc.detail}", code=exc.code,
        ) from exc

    return _finish_install(destinations, match, digest, scope, {"SKILL.md": content}, archive=False)


def _finish_install(
    destinations: tuple[InstallDestination, ...], match: MarketplaceSkill, digest: str,
    scope: str, files: Mapping[str, bytes], *, archive: bool,
) -> InstalledSkill:
    _publish_skills(destinations, match, digest, files, archive=archive)
    primary = destinations[0]
    return InstalledSkill(
        name=match.name,
        skill_dir=primary.skill_dir,
        skill_file=primary.skill_dir / "SKILL.md",
        index_file=primary.index_file,
        sha256=digest,
        targets=tuple(dest.target for dest in destinations),
        installed_paths=tuple(dest.skill_dir / rel for dest in destinations for rel in sorted(files)),
        scope=scope,
        destinations=destinations,
    )


def list_installed_skills(
    target_root: Path | None = None,
    *,
    scope: str = "global",
    workspace: Path | None = None,
) -> list[dict[str, Any]]:
    if target_root is None and scope == "project":
        if workspace is None:
            raise MarketplaceError("для scope=project нужен workspace — корень рабочей папки проекта")
        pairs = resolve_target_roots("harness", scope=scope, workspace=workspace)
        target_root = pairs[0][1]
    root = (target_root or default_cache_root()).resolve()
    return _load_index_entries(root / "skills-index.json")
