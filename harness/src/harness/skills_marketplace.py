"""Облачный маркетплейс скиллов: поиск по удалённому реестру и установка в локальный кэш.

Работает только на stdlib (`urllib.request`, `hashlib`, `json`) без внешних зависимостей.
По умолчанию грузит индекс по HTTPS, проверяет размер и опциональный SHA-256,
и сохраняет `SKILL.md` + запись в `skills-index.json`, совместимую с `skills_kb`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness._env import getenv
from harness.atomic_write import atomic_write_text
from harness.network_gate import NetworkDeniedError, NetworkGate, fetch_pinned_public_bytes, resolve_and_validate_public_ip

DEFAULT_REGISTRY_URL = "https://raw.githubusercontent.com/drakezakuru/harness/refs/heads/main/skills/skills-index.json"
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_SKILL_BYTES = 512 * 1024
VALID_TARGETS: tuple[str, ...] = ("harness", "claude", "codex", "antigravity", "hermes", "all")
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
        return out


@dataclass(frozen=True)
class InstalledSkill:
    name: str
    skill_dir: Path
    skill_file: Path
    index_file: Path
    sha256: str
    targets: tuple[str, ...] = ("harness",)
    installed_paths: tuple[Path, ...] = ()


def resolve_target_roots(
    target: str = "harness",
    *,
    target_root: Path | None = None,
    home: Path | None = None,
) -> list[tuple[str, Path]]:
    if target not in VALID_TARGETS:
        raise MarketplaceError(f"неизвестный target {target!r}; допустимо: {', '.join(VALID_TARGETS)}")
    base_home = (home or Path.home()).resolve()
    mapping: dict[str, Path] = {
        "harness": (target_root or default_cache_root()).resolve(),
        "claude": (base_home / ".claude" / "skills").resolve(),
        "codex": (base_home / ".codex" / "skills").resolve(),
        "antigravity": (base_home / ".gemini" / "antigravity" / "skills").resolve(),
        "hermes": (base_home / ".hermes" / "skills").resolve(),
    }
    if target == "all":
        return [(k, mapping[k]) for k in ("harness", "claude", "codex", "antigravity", "hermes")]
    return [(target, mapping[target])]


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
    items = payload.get("skills") if isinstance(payload, dict) else None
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
            )
        )
    return out


def search_marketplace(
    query: str,
    *,
    registry_url: str | None = None,
    limit: int = 20,
    timeout: float = 10.0,
) -> list[MarketplaceSkill]:
    entries = fetch_marketplace_index(registry_url, timeout=timeout)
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


def install_marketplace_skill(
    slug: str,
    *,
    registry_url: str | None = None,
    target_root: Path | None = None,
    target: str = "harness",
    home: Path | None = None,
    timeout: float = 10.0,
) -> InstalledSkill:
    _validate_slug(slug)
    targets = resolve_target_roots(target, target_root=target_root, home=home)
    reg_url = _validate_url(registry_url or default_registry_url())
    entries = fetch_marketplace_index(reg_url, timeout=timeout)
    match = next((e for e in entries if e.name == slug), None)
    if match is None:
        raise MarketplaceError(f"скилл {slug!r} не найден в реестре")

    skill_url = _resolve_skill_url(reg_url, match)
    content = _fetch_bytes(skill_url, max_bytes=MAX_SKILL_BYTES, timeout=timeout)
    digest = hashlib.sha256(content).hexdigest()
    if not match.sha256:
        raise MarketplaceError(f"для скилла {slug} обязателен sha256 в индексе")
    if digest != match.sha256.lower():
        raise MarketplaceError(
            f"не совпала SHA-256 для {slug}: ожидалось {match.sha256}, получено {digest}"
        )
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MarketplaceError(f"SKILL.md для {slug} не является валидным UTF-8") from exc

    installed_paths: list[Path] = []
    target_names: list[str] = []
    primary_skill_dir: Path | None = None
    primary_skill_file: Path | None = None
    primary_index_file: Path | None = None

    for tgt_name, root in targets:
        skill_dir = root / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_file = skill_dir / "SKILL.md"
        atomic_write_text(skill_file, text, mode=0o600, create_parents=True)
        installed_paths.append(skill_file)
        target_names.append(tgt_name)

        index_file = root / "skills-index.json"
        if tgt_name == "harness" or target == "all" or len(targets) == 1:
            existing: list[dict[str, Any]] = []
            if index_file.exists():
                try:
                    loaded = json.loads(index_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("skills"), list):
                        existing = [s for s in loaded["skills"] if isinstance(s, dict) and s.get("name") != slug]
                except (OSError, json.JSONDecodeError):
                    existing = []
            existing.append({
                "name": match.name,
                "description": match.description,
                "tags": list(match.tags),
                "path": slug,
                "sha256": digest,
                "visibility": "public",
            })
            atomic_write_text(
                index_file,
                json.dumps({"version": 1, "skills": existing}, ensure_ascii=False, indent=2) + "\n",
                mode=0o600,
                create_parents=True,
            )
        if primary_skill_dir is None:
            primary_skill_dir = skill_dir
            primary_skill_file = skill_file
            primary_index_file = index_file

    assert primary_skill_dir is not None and primary_skill_file is not None and primary_index_file is not None
    return InstalledSkill(
        name=slug,
        skill_dir=primary_skill_dir,
        skill_file=primary_skill_file,
        index_file=primary_index_file,
        sha256=digest,
        targets=tuple(target_names),
        installed_paths=tuple(installed_paths),
    )


def list_installed_skills(target_root: Path | None = None) -> list[dict[str, Any]]:
    root = (target_root or default_cache_root()).resolve()
    index_file = root / "skills-index.json"
    if not index_file.exists():
        return []
    try:
        loaded = json.loads(index_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    skills = loaded.get("skills") if isinstance(loaded, dict) else None
    return [s for s in skills if isinstance(s, dict)] if isinstance(skills, list) else []
