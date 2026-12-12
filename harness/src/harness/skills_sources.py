"""Несколько источников реестра скиллов (S137-11).

Хранилище — `~/.config/sqwidix/skills-sources.json` (0600, атомарная запись), схема
`{schema, sources: [{name, url, format: "sqwidix"|"claude", enabled}]}`.

Источники двух форматов:
- `sqwidix` — существующий индекс `{"skills": [...]}` (тот же разбор, что у маркетплейса);
- `claude` — индекс `{"skills": [...]}` (или `{"plugins": [...]}`) с полями
  `name` / `description` / `path`; неизвестные поля игнорируются и попадают в отчёт.

Поиск идёт по включённым источникам в порядке `name`; при совпадении имён побеждает первый
источник, конфликт попадает в отчёт. Ошибка одного источника не отменяет остальные.
Код скиллов при поиске не исполняется: скачивается и разбирается только JSON-индекс.
"""

from __future__ import annotations

import json
import os
import re
import stat
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from harness.atomic_write import atomic_write_text
from harness.network_gate import NetworkGate, fetch_pinned_public_bytes
from harness.skills_marketplace import (
    MAX_INDEX_BYTES,
    MarketplaceError,
    MarketplaceSkill,
    parse_marketplace_index,
    rank_marketplace_skills,
)

SOURCES_SCHEMA = 1
MAX_SOURCES = 64
MAX_SOURCES_FILE_BYTES = 1024 * 1024
MAX_URL_CHARS = 2048
FORMATS: tuple[str, ...] = ("sqwidix", "claude")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_CLAUDE_ROOT_KEYS = frozenset({
    "name", "owner", "description", "version", "metadata", "skills", "plugins",
})
_CLAUDE_SKILL_KEYS = frozenset({
    "name", "description", "path", "source", "tags", "sha256", "archive", "visibility",
    "version", "license", "author", "homepage", "keywords", "category",
})
_SENSITIVE_QUERY_PARTS = frozenset({
    "token", "key", "secret", "password", "passwd", "sig", "signature", "auth",
})


class SkillsSourcesError(MarketplaceError):
    """Ошибка хранилища источников, URL, индекса или операции CLI."""


@dataclass(frozen=True)
class SkillsSource:
    name: str
    url: str
    format: str = "sqwidix"
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "url": self.url,
            "format": self.format,
            "enabled": self.enabled,
        }

    def public_dict(self) -> dict[str, Any]:
        """Для вывода/отчётов: query-токены маскируются, store остаётся с полным URL."""
        data = self.to_dict()
        data["url"] = redact_url(self.url)
        return data


@dataclass(frozen=True)
class SourceIndex:
    """Разобранный индекс одного источника и замечания адаптера."""

    source: SkillsSource
    skills: tuple[MarketplaceSkill, ...]
    ignored_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceMatch:
    """Найденный скилл вместе с источником, из которого он пришёл."""

    skill: MarketplaceSkill
    source: str
    format: str

    def to_dict(self) -> dict[str, Any]:
        data = self.skill.to_dict()
        data["source"] = self.source
        data["format"] = self.format
        return data


@dataclass(frozen=True)
class SourcesSearchResult:
    skills: tuple[SourceMatch, ...]
    conflicts: tuple[dict[str, str], ...] = ()
    errors: tuple[dict[str, str], ...] = ()
    ignored_fields: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "skills": [match.to_dict() for match in self.skills],
            "conflicts": [dict(item) for item in self.conflicts],
            "errors": [dict(item) for item in self.errors],
            "ignored_fields": [dict(item) for item in self.ignored_fields],
        }


def default_sources_path(*, environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """`$XDG_CONFIG_HOME/sqwidix/skills-sources.json` или `~/.config/sqwidix/...`."""
    env = os.environ if environ is None else environ
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg:
        base = Path(xdg).expanduser()
    elif home is not None:
        base = Path(home).expanduser() / ".config"
    else:
        base = Path.home() / ".config"
    return base / "sqwidix" / "skills-sources.json"


def redact_url(url: str) -> str:
    """Замаскировать значения query-параметров, похожих на токены/ключи (для логов и вывода)."""
    try:
        parts = urllib.parse.urlsplit(url)
        if not parts.query:
            return url
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return "<url>"
    changed = False
    redacted: list[tuple[str, str]] = []
    for key, value in pairs:
        pieces = re.split(r"[-_.]", key.casefold())
        if _SENSITIVE_QUERY_PARTS.intersection(pieces):
            redacted.append((key, "***"))
            changed = True
        else:
            redacted.append((key, value))
    if not changed:
        return url
    query = urllib.parse.urlencode(redacted, doseq=True, safe="*")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def load_sources(
    path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[SkillsSource]:
    """Прочитать store. Отсутствие файла — пустой список; битый store — fail-closed."""
    target = Path(path).expanduser() if path is not None else default_sources_path(environ=environ, home=home)
    if target.is_symlink():
        raise SkillsSourcesError("файл источников не должен быть symlink")
    if not target.exists():
        return []
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise SkillsSourcesError("файл источников должен быть обычным файлом")
    if info.st_size > MAX_SOURCES_FILE_BYTES:
        raise SkillsSourcesError("файл источников превысил структурный предел размера")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SkillsSourcesError(f"битый файл источников: {type(exc).__name__}") from exc
    if not isinstance(payload, Mapping):
        raise SkillsSourcesError("файл источников должен быть JSON-объектом")
    if payload.get("schema") != SOURCES_SCHEMA:
        raise SkillsSourcesError(f"неизвестная схема файла источников: {payload.get('schema')!r}")
    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, list):
        raise SkillsSourcesError("в файле источников отсутствует массив sources")
    if len(raw_sources) > MAX_SOURCES:
        raise SkillsSourcesError(f"слишком много источников: предел {MAX_SOURCES}")

    out: list[SkillsSource] = []
    seen: set[str] = set()
    for item in raw_sources:
        if not isinstance(item, Mapping):
            raise SkillsSourcesError("элемент sources должен быть JSON-объектом")
        name = _validate_name(str(item.get("name") or ""))
        key = name.casefold()
        if key in seen:
            raise SkillsSourcesError(f"повторяющееся имя источника в store: {name}")
        seen.add(key)
        url = _validate_source_url(str(item.get("url") or ""))
        fmt = str(item.get("format") or "sqwidix").strip().lower()
        if fmt not in FORMATS:
            raise SkillsSourcesError(f"неизвестный формат источника {name}: {fmt!r}; допустимо: {', '.join(FORMATS)}")
        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            raise SkillsSourcesError(f"у источника {name} поле enabled должно быть true/false")
        out.append(SkillsSource(name=name, url=url, format=fmt, enabled=enabled))
    return out


def save_sources(sources: Iterable[SkillsSource], path: Path | None = None) -> Path:
    """Атомарно записать store с режимом 0600 и создать каталог при необходимости."""
    items = list(sources)
    if len(items) > MAX_SOURCES:
        raise SkillsSourcesError(f"слишком много источников: предел {MAX_SOURCES}")
    seen: set[str] = set()
    for source in items:
        _validate_name(source.name)
        key = source.name.casefold()
        if key in seen:
            raise SkillsSourcesError(f"повторяющееся имя источника: {source.name}")
        seen.add(key)
        _validate_source_url(source.url)
        if source.format not in FORMATS:
            raise SkillsSourcesError(f"неизвестный формат источника {source.name}: {source.format!r}")
    target = Path(path).expanduser() if path is not None else default_sources_path()
    payload = {
        "schema": SOURCES_SCHEMA,
        "sources": [source.to_dict() for source in items],
    }
    try:
        atomic_write_text(
            target,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
            create_parents=True,
        )
    except OSError as exc:
        raise SkillsSourcesError(f"не удалось записать файл источников: {exc}") from exc
    except MarketplaceError:
        raise
    except Exception as exc:  # ToolError/иные ошибки атомарной записи
        raise SkillsSourcesError(f"не удалось записать файл источников: {exc}") from exc
    return target


def add_source(
    url: str,
    *,
    name: str,
    format: str = "sqwidix",
    enabled: bool = True,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> SkillsSource:
    """Добавить источник. Без сети: проверяются только схема URL, имя и формат."""
    clean_url = _validate_source_url(url)
    clean_name = _validate_name(name)
    fmt = (format or "sqwidix").strip().lower()
    if fmt not in FORMATS:
        raise SkillsSourcesError(f"неизвестный формат {format!r}; допустимо: {', '.join(FORMATS)}")
    target = Path(path).expanduser() if path is not None else default_sources_path(environ=environ, home=home)
    sources = load_sources(target, environ=environ, home=home)
    if any(item.name.casefold() == clean_name.casefold() for item in sources):
        raise SkillsSourcesError(f"источник с именем {clean_name!r} уже добавлен")
    source = SkillsSource(name=clean_name, url=clean_url, format=fmt, enabled=bool(enabled))
    sources.append(source)
    save_sources(sources, target)
    return source


def remove_source(
    name: str,
    *,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> SkillsSource:
    """Удалить источник по имени; установленные скиллы и их индексы не трогаются."""
    clean_name = _validate_name(name)
    target = Path(path).expanduser() if path is not None else default_sources_path(environ=environ, home=home)
    sources = load_sources(target, environ=environ, home=home)
    kept: list[SkillsSource] = []
    removed: SkillsSource | None = None
    for item in sources:
        if item.name.casefold() == clean_name.casefold():
            removed = item
        else:
            kept.append(item)
    if removed is None:
        raise SkillsSourcesError(f"источник {clean_name!r} не найден")
    save_sources(kept, target)
    return removed


def fetch_source_index(
    source: SkillsSource,
    *,
    timeout: float = 10.0,
    gate: NetworkGate | None = None,
) -> SourceIndex:
    """Скачать и разобрать индекс источника; код скиллов не исполняется."""
    raw = _fetch_source_bytes(source.url, max_bytes=MAX_INDEX_BYTES, timeout=timeout, gate=gate)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SkillsSourcesError(f"источник {source.name}: битый JSON индекса") from exc
    if not isinstance(payload, Mapping):
        raise SkillsSourcesError(f"источник {source.name}: индекс должен быть JSON-объектом")
    if source.format == "claude":
        skills, ignored = adapt_claude_index(payload, source_name=source.name)
        return SourceIndex(source, tuple(skills), ignored)
    try:
        skills = parse_marketplace_index(payload)
    except MarketplaceError as exc:
        raise SkillsSourcesError(f"источник {source.name}: {exc}") from exc
    return SourceIndex(source, tuple(skills))


def adapt_claude_index(
    payload: Mapping[str, Any],
    *,
    source_name: str = "",
) -> tuple[list[MarketplaceSkill], tuple[str, ...]]:
    """Адаптировать Claude-индекс в `MarketplaceSkill`; неизвестные поля — в отчёт."""
    items = payload.get("skills")
    if items is None:
        items = payload.get("plugins")
    if not isinstance(items, list):
        raise SkillsSourcesError(
            f"источник {source_name}: в индексе Claude отсутствует массив skills"
        )
    ignored: set[str] = {str(key) for key in payload if key not in _CLAUDE_ROOT_KEYS}
    out: list[MarketplaceSkill] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        ignored.update(str(key) for key in item if key not in _CLAUDE_SKILL_KEYS)
        name = str(item.get("name") or "").strip()
        if not name or not _NAME_RE.match(name):
            continue
        reference = item.get("path")
        if not isinstance(reference, str) or not reference.strip():
            reference = item.get("source")
        if not isinstance(reference, str) or not reference.strip():
            reference = name
        path = reference.strip()
        while path.startswith("./"):
            path = path[2:]
        tags_raw = item.get("tags")
        if not isinstance(tags_raw, list):
            tags_raw = item.get("keywords") if isinstance(item.get("keywords"), list) else []
        tags = tuple(str(tag) for tag in tags_raw if isinstance(tag, str))
        sha256 = item.get("sha256")
        archive = item.get("archive")
        out.append(
            MarketplaceSkill(
                name=name,
                description=str(item.get("description") or ""),
                tags=tags,
                path=path or name,
                sha256=str(sha256) if isinstance(sha256, str) else None,
                visibility=str(item.get("visibility") or "public"),
                archive=str(archive) if isinstance(archive, str) else None,
            )
        )
    return out, tuple(sorted(ignored))


def search_sources(
    query: str,
    *,
    sources: Iterable[SkillsSource] | None = None,
    path: Path | None = None,
    limit: int = 20,
    timeout: float = 10.0,
    gate: NetworkGate | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> SourcesSearchResult:
    """Поиск по включённым источникам в порядке `name`; первый источник выигрывает дубликаты."""
    configured = list(sources) if sources is not None else load_sources(path, environ=environ, home=home)
    active = sorted(
        (item for item in configured if item.enabled),
        key=lambda item: (item.name.casefold(), item.name),
    )
    winners: dict[str, SourceMatch] = {}
    order: list[str] = []
    conflicts: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    ignored_report: list[dict[str, Any]] = []
    for source in active:
        try:
            index = fetch_source_index(source, timeout=timeout, gate=gate)
        except Exception as exc:  # noqa: BLE001 — один источник не отменяет остальные
            errors.append({"source": source.name, "error": _short_error(exc)})
            continue
        if index.ignored_fields:
            ignored_report.append({"source": source.name, "fields": list(index.ignored_fields)})
        for skill in index.skills:
            key = skill.name.casefold()
            if key in winners:
                conflicts.append({
                    "name": skill.name,
                    "winner": winners[key].source,
                    "ignored": source.name,
                })
                continue
            winners[key] = SourceMatch(skill=skill, source=source.name, format=source.format)
            order.append(key)

    ranked = rank_marketplace_skills(
        query,
        [winners[key].skill for key in order],
        limit=limit,
    )
    matches = tuple(winners[skill.name.casefold()] for skill in ranked)
    return SourcesSearchResult(
        skills=matches,
        conflicts=tuple(conflicts),
        errors=tuple(errors),
        ignored_fields=tuple(ignored_report),
    )


def _validate_name(name: str) -> str:
    if not _NAME_RE.match(name) or name in (".", ".."):
        raise SkillsSourcesError(
            f"недопустимое имя источника: {name!r}; нужен slug из латиницы, цифр, '.', '_', '-'"
        )
    return name


def _validate_source_url(url: str) -> str:
    """Только HTTPS; HTTP разрешён лишь явному localhost для тестов. Credentials отвергаются."""
    if not isinstance(url, str):
        raise SkillsSourcesError("URL источника должен быть строкой")
    candidate = url.strip()
    if not candidate or len(candidate) > MAX_URL_CHARS:
        raise SkillsSourcesError("URL источника пуст или превысил структурный предел длины")
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in candidate):
        raise SkillsSourcesError("URL источника содержит пробелы или управляющие символы")
    try:
        parts = urllib.parse.urlsplit(candidate)
        parts.port  # noqa: B018 — проверка корректности порта
    except ValueError as exc:
        raise SkillsSourcesError("некорректный URL источника") from exc
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        # Не повторяем URL в ошибке: в нём могут быть credentials.
        raise SkillsSourcesError("URL источника с учётными данными запрещён")
    if parts.fragment:
        raise SkillsSourcesError("URL источника не должен содержать fragment")
    host = (parts.hostname or "").casefold()
    if not host:
        raise SkillsSourcesError("URL источника должен содержать хост")
    if parts.scheme == "https":
        return candidate
    if parts.scheme == "http" and host in _LOOPBACK_HOSTS:
        return candidate
    raise SkillsSourcesError(
        "недопустимый URL источника: разрешён только https "
        "(http — только явный localhost/127.0.0.1 для тестов)"
    )


def _fetch_source_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout: float = 10.0,
    gate: NetworkGate | None = None,
) -> bytes:
    """Скачать индекс через network gate; loopback допустим только для явного localhost."""
    _validate_source_url(url)
    host = (urllib.parse.urlsplit(url).hostname or "").casefold()
    if gate is None and host in _LOOPBACK_HOSTS:
        # Явный localhost — тестовый путь; для публичных хостов остаётся проверка публичного IP.
        gate = NetworkGate(enabled=True, allow_loopback=True, ask_fn=lambda *_args: "allow_once")
    try:
        data, _ = fetch_pinned_public_bytes(
            url,
            headers={"User-Agent": "sqwidix-skills-sources/1"},
            timeout=timeout,
            max_bytes=max_bytes,
            gate=gate,
            allow_cross_origin_redirect=False,
        )
    except Exception as exc:  # noqa: BLE001 — единый тип ошибки источника
        raise SkillsSourcesError(f"не удалось скачать индекс: {_short_error(exc)}") from exc
    return data


def _scrub_urls(text: str) -> str:
    """Убрать query и credentials из URL в тексте ошибки, чтобы они не попали в отчёт/лог."""
    def _replace(match: re.Match[str]) -> str:
        try:
            parts = urllib.parse.urlsplit(match.group(0))
        except ValueError:
            return "<url>"
        host = parts.hostname or ""
        return f"{parts.scheme}://{host}{parts.path}" if host else "<url>"

    return _URL_RE.sub(_replace, text)


def _short_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {_scrub_urls(str(exc))[:300]}"
