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
"""

from __future__ import annotations

import hashlib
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
from harness.skills_archive import ARCHIVE_SUFFIXES, MAX_ARCHIVE_BYTES, SkillArchiveError, skill_meta, validate_skill_archive

DEFAULT_REGISTRY_URL = "https://raw.githubusercontent.com/drakezakuru/harness/refs/heads/main/skills/skills-index.json"
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_SKILL_BYTES = 512 * 1024
VALID_TARGETS: tuple[str, ...] = ("harness", "claude", "codex", "antigravity", "hermes", "all")
SCOPES: tuple[str, ...] = ("project", "global")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TOKEN_RE = re.compile(r"[a-z0-9а-яё]+")


class MarketplaceError(RuntimeError):
    """Ошибка обращения к удалённому реестру скиллов или валидации пакета."""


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

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "path": self.path,
            "visibility": self.visibility,
        }
        if self.url:
            out["url"] = self.url
        if self.sha256:
            out["sha256"] = self.sha256
        if self.archive:
            out["archive"] = self.archive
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


def _validate_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise MarketplaceError(f"недопустимый URL реестра (разрешён только https): {url}")
    try:
        resolve_and_validate_public_ip(url)
    except NetworkDeniedError as exc:
        raise MarketplaceError(str(exc)) from exc
    return url


def _validate_slug(slug: str) -> str:
    if not _SLUG_RE.match(slug) or ".." in slug:
        raise MarketplaceError(f"недопустимое имя скилла: {slug!r}")
    return slug


def _fetch_bytes(url: str, *, max_bytes: int, timeout: float = 10.0, gate: NetworkGate | None = None) -> bytes:
    _validate_url(url)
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
        raise MarketplaceError(f"не удалось скачать {url}: {exc}") from exc
    return data


def _resolve_skill_url(registry_url: str, entry: MarketplaceSkill) -> str:
    reg_parts = urllib.parse.urlsplit(registry_url)
    if entry.url:
        url = _validate_url(entry.url)
        ent_parts = urllib.parse.urlsplit(url)
        if (ent_parts.scheme, ent_parts.netloc) != (reg_parts.scheme, reg_parts.netloc):
            raise MarketplaceError(f"cross-origin URL скилла запрещён: {entry.url}")
        return url
    rel = entry.path.strip("/")
    if not rel or ".." in rel.split("/"):
        raise MarketplaceError(f"небезопасный путь скилла в индексе: {entry.path!r}")
    base = registry_url.rsplit("/", 1)[0]
    return _validate_url(f"{base}/{rel}/SKILL.md")


def _resolve_archive_url(registry_url: str, entry: MarketplaceSkill) -> str:
    """S137-12: путь tar-архива в индексе — относительный, в том же origin, с явным суффиксом."""
    reference = entry.archive.strip("/") if entry.archive else ""
    parts = reference.split("/")
    if (not reference or any(part in ("", ".", "..") for part in parts)
            or any(not _SLUG_RE.match(part) for part in parts)):
        raise MarketplaceError(f"небезопасный путь архива скилла в индексе: {entry.archive!r}")
    if not any(reference.endswith(suffix) for suffix in ARCHIVE_SUFFIXES):
        raise MarketplaceError(f"архив скилла должен быть {', '.join(ARCHIVE_SUFFIXES)}: {reference!r}")
    base = registry_url.rsplit("/", 1)[0]
    return _validate_url(f"{base}/{reference}")


def parse_marketplace_index(payload: Mapping[str, Any]) -> list[MarketplaceSkill]:
    """Разобрать уже декодированный sqwidix-индекс `{"skills": [...]}`.

    S137-11: общий разбор для одиночного реестра и нескольких источников; формат один и тот же.
    """
    items = payload.get("skills") if isinstance(payload, Mapping) else None
    if not isinstance(items, list):
        raise MarketplaceError("в индексе отсутствует массив skills")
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
        raise MarketplaceError(f"битый JSON индекса: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise MarketplaceError("в индексе отсутствует массив skills")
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
                       archive: bool, files: int | None = None) -> None:
    """Записать/обновить запись скилла в skills-index.json корня (атомарно)."""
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
        destination.index_file,
        json.dumps({"version": 1, "skills": entries}, ensure_ascii=False, indent=2) + "\n",
        mode=0o600,
        create_parents=True,
    )


def _managed_by_marketplace(destination: InstallDestination, slug: str) -> bool:
    return any(entry.get("name") == slug for entry in _load_index_entries(destination.index_file))


def _publish_archive(destination: InstallDestination, slug: str, files: Mapping[str, bytes]) -> None:
    """S137-12: распаковать проверенный архив в staging и атомарно опубликовать каталог скилла.

    Существующий каталог скилла заменяется только если он записан маркетплейсом
    (есть в skills-index.json корня); чужой каталог и symlink не трогаются.
    """
    root = destination.root
    root.mkdir(parents=True, exist_ok=True)
    if destination.skill_dir.exists() or destination.skill_dir.is_symlink():
        info = destination.skill_dir.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise MarketplaceError(f"назначение {destination.skill_dir} — symlink или не каталог; установка отменена")
        if not _managed_by_marketplace(destination, slug):
            raise MarketplaceError(
                f"каталог {destination.skill_dir} уже существует и не записан маркетплейсом; "
                "удалите или переименуйте его, прежде чем ставить скилл"
            )
    staging = root / f".{slug}.stage-{uuid.uuid4().hex[:8]}"
    retired: Path | None = None
    try:
        staging.mkdir(parents=True, exist_ok=False)
        for rel in sorted(files):
            atomic_write_bytes(staging / rel, files[rel], workspace=staging, mode=0o600, create_parents=True)
        if destination.skill_dir.exists():
            retired = root / f".{slug}.old-{uuid.uuid4().hex[:8]}"
            os.rename(destination.skill_dir, retired)
        try:
            os.rename(staging, destination.skill_dir)
        except OSError:
            if retired is not None and not destination.skill_dir.exists():
                os.rename(retired, destination.skill_dir)  # вернуть прежний каталог на место
                retired = None
            raise
    except MarketplaceError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise MarketplaceError(f"не удалось записать скилл в {destination.skill_dir}: {exc}") from exc
    finally:
        if retired is not None:
            shutil.rmtree(retired, ignore_errors=True)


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
    """Скачать и установить скилл. Назначение вычисляется до сети; см. `plan_marketplace_install`."""
    _validate_slug(slug)
    destinations = plan_marketplace_install(
        slug, target_root=target_root, target=target, home=home, scope=scope, workspace=workspace
    ).destinations
    reg_url = _validate_url(registry_url or default_registry_url())
    entries = fetch_marketplace_index(reg_url, timeout=timeout)
    match = next((e for e in entries if e.name == slug), None)
    if match is None:
        raise MarketplaceError(f"скилл {slug!r} не найден в реестре")

    if match.archive:
        return _install_from_archive(slug, match, reg_url, scope, destinations, timeout=timeout)
    return _install_single_file(slug, match, reg_url, scope, destinations, timeout=timeout)


def _verified_payload(url: str, expected: str | None, slug: str, *, max_bytes: int, timeout: float) -> tuple[bytes, str]:
    """Скачать байты и сверить обязательный SHA-256 из индекса (единый пол для файла и архива)."""
    content = _fetch_bytes(url, max_bytes=max_bytes, timeout=timeout)
    digest = hashlib.sha256(content).hexdigest()
    if not expected:
        raise MarketplaceError(f"для скилла {slug} обязателен sha256 в индексе")
    if digest != expected.lower():
        raise MarketplaceError(f"не совпала SHA-256 для {slug}: ожидалось {expected}, получено {digest}")
    return content, digest


def _install_from_archive(
    slug: str, match: MarketplaceSkill, reg_url: str, scope: str,
    destinations: tuple[InstallDestination, ...], *, timeout: float,
) -> InstalledSkill:
    url = _resolve_archive_url(reg_url, match)
    content, digest = _verified_payload(url, match.sha256, slug, max_bytes=MAX_ARCHIVE_BYTES, timeout=timeout)
    try:
        archive = validate_skill_archive(content, slug)
    except SkillArchiveError as exc:
        raise MarketplaceError(f"скилл {slug}: архив отклонён — {exc.code}: {exc.detail}") from exc

    installed_paths: list[Path] = []
    target_names: list[str] = []
    primary: InstallDestination | None = None
    try:
        for destination in destinations:
            _publish_archive(destination, slug, archive.files)
            installed_paths.extend(destination.skill_dir / rel for rel in sorted(archive.files))
            target_names.append(destination.target)
            _write_index_entry(destination, match, digest, archive=True, files=len(archive.files))
            if primary is None:
                primary = destination
    except MarketplaceError:
        raise
    except OSError as exc:
        raise MarketplaceError(f"не удалось записать скилл {slug}: {exc}") from exc
    assert primary is not None
    return InstalledSkill(
        name=slug,
        skill_dir=primary.skill_dir,
        skill_file=primary.skill_dir / "SKILL.md",
        index_file=primary.index_file,
        sha256=digest,
        targets=tuple(target_names),
        installed_paths=tuple(installed_paths),
        scope=scope,
        destinations=destinations,
    )


def _install_single_file(
    slug: str, match: MarketplaceSkill, reg_url: str, scope: str,
    destinations: tuple[InstallDestination, ...], *, timeout: float,
) -> InstalledSkill:
    skill_url = _resolve_skill_url(reg_url, match)
    content, digest = _verified_payload(skill_url, match.sha256, slug, max_bytes=MAX_SKILL_BYTES, timeout=timeout)
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MarketplaceError(f"SKILL.md для {slug} не является валидным UTF-8") from exc
    try:
        # S137-12 (тот же пол, дешевле): объявленный в frontmatter `name` обязан совпадать с id.
        skill_meta(text, slug, required=False)
    except SkillArchiveError as exc:
        raise MarketplaceError(f"скилл {slug}: SKILL.md отклонён — {exc.code}: {exc.detail}") from exc

    installed_paths: list[Path] = []
    target_names: list[str] = []
    primary: InstallDestination | None = None
    for destination in destinations:
        destination.root.mkdir(parents=True, exist_ok=True)
        skill_file = destination.skill_dir / "SKILL.md"
        atomic_write_text(skill_file, text, mode=0o600, create_parents=True)
        installed_paths.append(skill_file)
        target_names.append(destination.target)
        _write_index_entry(destination, match, digest, archive=False)
        if primary is None:
            primary = destination
    assert primary is not None
    return InstalledSkill(
        name=slug,
        skill_dir=primary.skill_dir,
        skill_file=primary.skill_dir / "SKILL.md",
        index_file=primary.index_file,
        sha256=digest,
        targets=tuple(target_names),
        installed_paths=tuple(installed_paths),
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
