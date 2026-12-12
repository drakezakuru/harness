"""S138-04: общий индекс расширений — разбор, поиск, выбор и установка по kind.

Индекс — тот же `{"skills": [...]}` маркетплейса, но запись может объявлять
`kind` (`skill|mcp|hook|command|plugin`; отсутствие → `skill`), `version`,
`engines` и `icon`. Старые индексы без новых полей остаются валидными для skill.
`sha256` обязателен для установки любого kind и проверяется до скачивания
компонента и до любой записи; URL компонентов — относительные от реестра или
тот же origin, `http` и cross-origin отвергаются. `icon` не скачивается.

Маршрутизация установки: `skill` → существующий путь `skills_marketplace`;
`plugin` → `plugin_package.install_plugin_package` (zip/tar.gz с `plugin.json`);
`mcp`/`hook`/`command` → один файл, упакованный в детерминированный пакет
P3-формата (manifest + один компонент), поэтому consent, staging, atomic move
и индекс устанавливаются теми же механизмами P3-CAP. Внешний код не
исполняется: индекс и компоненты — данные и декларации.

Машинные коды ошибок: `ExtensionIndexError.code`; ошибки нижележащих слоёв
сохраняют свой код (`index_sha256_required`, `capability_consent_required`,
`plugin_engines_incompatible` и т.д.).

Импорт `skills_marketplace` ленивый: guard `test_phase_m_architecture`
относит модули с префиксом `skills` к продуктовой плоскости, а этот модуль —
ядро (парсинг/маршрутизация без сети).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import tarfile
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harness.plugin_capabilities import require_consent
from harness.plugin_package import (
    MAX_PACKAGE_BYTES,
    PLUGIN_MANIFEST_NAME,
    SCOPES as PACKAGE_SCOPES,
    InstalledPlugin,
    PluginPackage,
    install_plugin_package,
    parse_plugin_package,
)
from harness.plugins import PLUGIN_ID_RE, EnginesSpec, PluginEnginesError, PluginError, harness_version
from harness.port import ToolError

if TYPE_CHECKING:  # guard: продуктовый модуль импортируется только лениво, в функциях
    from harness.skills_marketplace import InstalledSkill, MarketplaceSkill

KINDS: tuple[str, ...] = ("skill", "mcp", "hook", "command", "plugin")
COMPONENT_KINDS: tuple[str, ...] = ("mcp", "hook", "command")
INSTALLABLE_KINDS = KINDS

# Риск одного файла по kind: MCP может ходить в сеть, hook регистрирует
# runtime-хуки, command становится доступной агенту записью в workspace.
COMPONENT_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "mcp": ("network.egress",),
    "hook": ("hooks.install",),
    "command": ("fs.write",),
}

MAX_COMPONENT_BYTES = 1024 * 1024
PACKAGE_SUFFIXES: tuple[str, ...] = (".zip", ".tar", ".tar.gz", ".tgz")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_COMMAND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")  # как _CMD_SLUG в commands.py
_INLINE_SHELL_RE = re.compile(r"!\s*`[^`]+`")  # то же правило, что в commands.py


class ExtensionIndexError(RuntimeError):
    """Ошибка индекса расширений или установки; `code` — машинный код."""

    def __init__(self, message: str, code: str = "extension_error") -> None:
        super().__init__(message)
        self.code = code


def _raise(code: str, message: str) -> None:
    raise ExtensionIndexError(message, code)


def _wrap(exc: BaseException, default_code: str) -> ExtensionIndexError:
    code = getattr(exc, "code", default_code)
    return ExtensionIndexError(str(exc), code if isinstance(code, str) and code else default_code)


def _marketplace_name(entry: Any) -> str:
    name = getattr(entry, "name", "")
    return name if isinstance(name, str) else ""


@dataclass(frozen=True)
class ExtensionIndex:
    """Разобранный смешанный индекс; записи не меняются после разбора."""

    entries: tuple["MarketplaceSkill", ...]
    registry_url: str | None = None

    def search(self, query: str, *, kind: str | None = None, limit: int = 20) -> list["MarketplaceSkill"]:
        from harness.skills_marketplace import rank_marketplace_skills

        if kind is not None and kind not in KINDS:
            _raise("index_kind_invalid", f"неизвестный kind {kind!r}; допустимо: {', '.join(KINDS)}")
        entries = [entry for entry in self.entries if kind is None or entry.kind == kind]
        return rank_marketplace_skills(query, entries, limit=limit)

    def select(self, name: str, *, kind: str | None = None) -> "MarketplaceSkill":
        """Выбрать одну запись по имени (и kind); неоднозначность — ошибка, не догадка."""
        if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
            _raise("extension_name_invalid", f"недопустимое имя расширения: {name!r}")
        if kind is not None and kind not in KINDS:
            _raise("index_kind_invalid", f"неизвестный kind {kind!r}; допустимо: {', '.join(KINDS)}")
        matches = [
            entry for entry in self.entries
            if entry.name == name and (kind is None or entry.kind == kind)
        ]
        if not matches:
            _raise("extension_not_found", f"расширение {name!r} не найдено в индексе")
        if len(matches) > 1:
            kinds = ", ".join(sorted(entry.kind for entry in matches))
            _raise("extension_ambiguous", f"имя {name!r} встречается у нескольких kind ({kinds}); укажите kind")
        return matches[0]

    def kinds(self) -> tuple[str, ...]:
        return tuple(sorted({entry.kind for entry in self.entries}))


def _build_index(entries: Iterable["MarketplaceSkill"], registry_url: str | None) -> ExtensionIndex:
    seen: dict[tuple[str, str], "MarketplaceSkill"] = {}
    ordered: list["MarketplaceSkill"] = []
    for entry in entries:
        key = (entry.name, entry.kind)
        if key in seen:
            _raise(
                "index_duplicate",
                f"запись {entry.name!r} (kind={entry.kind}) повторяется в индексе",
            )
        seen[key] = entry
        ordered.append(entry)
    return ExtensionIndex(tuple(ordered), registry_url)


def parse_extension_index(payload: Any) -> ExtensionIndex:
    """Разобрать смешанный индекс. Строгие новые поля — в `parse_marketplace_index`."""
    from harness.skills_marketplace import MarketplaceError, parse_marketplace_index

    try:
        entries = parse_marketplace_index(payload)
    except MarketplaceError as exc:
        raise _wrap(exc, "index_invalid") from exc
    return _build_index(entries, None)


def fetch_extension_index(registry_url: str | None = None, *, timeout: float = 10.0) -> ExtensionIndex:
    """Скачать индекс по HTTPS (localhost — тестовый путь) и разобрать его."""
    from harness.skills_marketplace import MarketplaceError, default_registry_url, fetch_marketplace_index

    url = registry_url or default_registry_url()
    try:
        entries = fetch_marketplace_index(url, timeout=timeout)
    except MarketplaceError as exc:
        raise _wrap(exc, "index_invalid") from exc
    return _build_index(entries, url)


def search_extensions(
    query: str,
    *,
    registry_url: str | None = None,
    kind: str | None = None,
    limit: int = 20,
    timeout: float = 10.0,
) -> list["MarketplaceSkill"]:
    return fetch_extension_index(registry_url, timeout=timeout).search(query, kind=kind, limit=limit)


def check_extension_engines(entry: "MarketplaceSkill", *, current_version: str | None = None) -> None:
    """Проверить объявленный в индексе `engines`; пустой — legacy/любая версия."""
    text = getattr(entry, "engines", "")
    if not text:
        return
    if not isinstance(text, str):
        _raise("index_engines_invalid", "engines в индексе должен быть строкой")
    current = current_version or harness_version()
    try:
        spec = EnginesSpec.parse(text)
        ok = spec.matches(current)
    except PluginEnginesError as exc:
        _raise("index_engines_invalid", f"некорректный engines или версия: {exc}")
        raise AssertionError("unreachable")  # pragma: no cover
    if not ok:
        _raise(
            "extension_engines_incompatible",
            f"расширению {_marketplace_name(entry)!r} нужен {text}, текущая версия {current}",
        )


def _require_expected_sha(entry: "MarketplaceSkill", expected_sha256: str | None) -> str:
    """SHA-256 записи: явный аргумент или обязательное поле индекса, до сети."""
    from harness.skills_marketplace import MarketplaceError, require_sha256

    if expected_sha256 is None:
        try:
            return require_sha256(entry)
        except MarketplaceError as exc:
            raise _wrap(exc, "index_sha256_required") from exc
    digest = expected_sha256.strip().lower() if isinstance(expected_sha256, str) else ""
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        _raise("index_sha256_invalid", f"sha256 для {_marketplace_name(entry)} должен быть 64 hex-символа")
    index_digest = getattr(entry, "sha256", None)
    if isinstance(index_digest, str) and index_digest.strip().lower() not in ("", digest):
        _raise(
            "index_sha256_mismatch",
            f"sha256 записи {_marketplace_name(entry)} не совпадает с ожидаемым",
        )
    return digest


def _resolve_package_url(registry_url: str, entry: "MarketplaceSkill") -> str:
    from harness.skills_marketplace import MarketplaceError, resolve_component_url

    reference = entry.archive or entry.url
    if not reference:
        _raise(
            "extension_archive_required",
            f"для kind=plugin нужен archive или url с zip/tar.gz: {entry.name!r}",
        )
    try:
        url = resolve_component_url(registry_url, reference, what="архива пакета")
    except MarketplaceError as exc:
        raise _wrap(exc, "index_url_invalid") from exc
    path = urllib.parse.urlsplit(url).path.casefold()
    if not any(path.endswith(suffix) for suffix in PACKAGE_SUFFIXES):
        _raise(
            "extension_archive_required",
            f"пакет {entry.name!r} должен быть {', '.join(PACKAGE_SUFFIXES)}",
        )
    return url


def _resolve_component_url(registry_url: str, entry: "MarketplaceSkill") -> str:
    from harness.skills_marketplace import MarketplaceError, resolve_component_url

    reference = entry.url or entry.path
    if not reference:
        _raise("index_path_unsafe", f"для kind={entry.kind} нужен url или path файла: {entry.name!r}")
    try:
        return resolve_component_url(registry_url, reference, what=f"файла {entry.kind}")
    except MarketplaceError as exc:
        raise _wrap(exc, "index_url_invalid") from exc


def _command_has_shell_directive(text: str) -> bool:
    if _INLINE_SHELL_RE.search(text):
        return True
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        block = text[4:end] if end >= 0 else text[4:]
        for line in block.splitlines():
            if line.split(":", 1)[0].strip().casefold() == "shell":
                return True
    return False


def _validate_component_content(kind: str, data: bytes, name: str) -> str:
    """Один компонент — текстовый файл; JSON-виды обязаны быть непустым объектом."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ExtensionIndexError(
            f"компонент {name!r} не является валидным UTF-8", "extension_component_invalid",
        ) from exc
    if not text.strip() or "\x00" in text:
        _raise("extension_component_invalid", f"компонент {name!r} пуст или содержит NUL")
    if kind in ("mcp", "hook"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ExtensionIndexError(
                f"компонент {name!r} — битый JSON: {exc.msg}", "extension_component_invalid",
            ) from exc
        if not isinstance(payload, dict) or not payload:
            _raise("extension_component_invalid", f"компонент {name!r} должен быть непустым JSON-объектом")
        if kind == "mcp":
            servers = payload.get("servers", payload.get("mcpServers"))
            if servers is not None and not isinstance(servers, dict):
                _raise("extension_component_invalid", f"mcp {name!r}: servers должен быть объектом")
    elif kind == "command":
        if _command_has_shell_directive(text):
            _raise("extension_component_invalid", f"command {name!r}: inline shell/shell в frontmatter запрещены")
    else:  # pragma: no cover — KINDS закрыт, сюда не попадает
        _raise("index_kind_invalid", f"неизвестный kind {kind!r}")
    return text


def _component_relpath(entry: "MarketplaceSkill") -> tuple[str, dict[str, Any]]:
    if entry.kind == "command":
        rel = f"commands/{entry.name}.md"
        return rel, {"commands": [rel]}
    if entry.kind == "mcp":
        rel = "mcp.json"
        return rel, {"mcp": rel}
    rel = "hooks.json"
    return rel, {"hooks": rel}


def _build_component_archive(entry: "MarketplaceSkill", text: str) -> bytes:
    """Детерминированный tar.gz (mtime=0) с `plugin.json` и одним компонентом."""
    rel, components = _component_relpath(entry)
    manifest = {
        "name": entry.name,
        "version": entry.version or "0.0.0",
        "description": entry.description or f"{entry.kind} extension {entry.name}",
        "engines": {"sqwidix": entry.engines or "*"},
        "capabilities": list(COMPONENT_CAPABILITIES[entry.kind]),
        "components": components,
    }
    entries = {
        PLUGIN_MANIFEST_NAME: json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8") + b"\n",
        rel: text.encode("utf-8"),
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in sorted(entries):
            payload = entries[name]
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            info.mode = 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            archive.addfile(info, io.BytesIO(payload) if payload else None)
    return gzip.compress(buffer.getvalue(), mtime=0)


@dataclass(frozen=True)
class ExtensionInstall:
    """Результат установки записи индекса; без содержимого файлов и секретов."""

    kind: str
    name: str
    version: str
    scope: str
    sha256: str
    path: Path
    index_file: Path
    skill: "InstalledSkill | None" = None
    package: "InstalledPlugin | None" = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": self.kind,
            "name": self.name,
            "version": self.version,
            "scope": self.scope,
            "sha256": self.sha256,
            "path": str(self.path),
            "index_file": str(self.index_file),
        }
        if self.skill is not None:
            out["skill_file"] = str(self.skill.skill_file)
            out["targets"] = list(self.skill.targets)
            out["installed_paths"] = [str(item) for item in self.skill.installed_paths]
        if self.package is not None:
            out["package"] = self.package.to_dict()
        return out


def install_extension(
    name: str,
    *,
    kind: str | None = None,
    registry_url: str | None = None,
    workspace: Path | str | None = None,
    scope: str = "project",
    consent: str | Iterable[str] = (),
    home: Path | None = None,
    timeout: float = 10.0,
    target_root: Path | None = None,
    target: str = "harness",
    expected_sha256: str | None = None,
) -> ExtensionInstall:
    """Найти запись в индексе и установить её по kind (S138-04)."""
    index = fetch_extension_index(registry_url, timeout=timeout)
    entry = index.select(name, kind=kind)
    return install_extension_entry(
        entry,
        registry_url=index.registry_url or registry_url,
        workspace=workspace,
        scope=scope,
        consent=consent,
        home=home,
        timeout=timeout,
        target_root=target_root,
        target=target,
        expected_sha256=expected_sha256,
    )


def install_extension_entry(
    entry: "MarketplaceSkill",
    *,
    registry_url: str | None = None,
    workspace: Path | str | None = None,
    scope: str = "project",
    consent: str | Iterable[str] = (),
    home: Path | None = None,
    timeout: float = 10.0,
    target_root: Path | None = None,
    target: str = "harness",
    expected_sha256: str | None = None,
) -> ExtensionInstall:
    """Установить выбранную запись: sha256 → engines → routing по kind.

    `sha256` проверяется до скачивания и до записи (аргумент `expected_sha256` —
    для интегратора, который уже сверил запись); при ошибке частичных файлов нет.
    """
    from harness.skills_marketplace import MarketplaceError

    kind = getattr(entry, "kind", "")
    if kind not in KINDS:
        _raise("index_kind_invalid", f"неизвестный kind {kind!r}; допустимо: {', '.join(KINDS)}")
    if scope not in PACKAGE_SCOPES:
        _raise("extension_scope_invalid", f"неизвестный scope {scope!r}; допустимо: {', '.join(PACKAGE_SCOPES)}")
    workspace_path = Path(workspace).expanduser() if workspace is not None else None
    if kind == "skill" and scope == "project" and workspace_path is None:
        _raise("extension_workspace_required", "для scope=project нужен workspace — корень рабочей папки проекта")
    expected = _require_expected_sha(entry, expected_sha256)
    check_extension_engines(entry)
    if registry_url is None:
        from harness.skills_marketplace import default_registry_url

        registry_url = default_registry_url()
    try:
        if kind == "skill":
            return _install_skill_entry(
                entry, registry_url, workspace_path, scope, timeout, target_root, target, home,
            )
        if kind == "plugin":
            return _install_plugin_entry(entry, registry_url, workspace_path, scope, consent, home, timeout, expected)
        return _install_component_entry(
            entry, registry_url, workspace_path, scope, consent, home, timeout, expected,
        )
    except ExtensionIndexError:
        raise
    except MarketplaceError as exc:
        raise _wrap(exc, "extension_install_failed") from exc
    except PluginError as exc:
        # Покрывает PluginPackageError и CapabilityError: их машинные коды сохраняются.
        raise _wrap(exc, "extension_install_failed") from exc
    except (OSError, ToolError) as exc:
        raise ExtensionIndexError(
            f"не удалось установить {entry.name!r}: {type(exc).__name__}",
            "extension_install_failed",
        ) from exc


def _install_skill_entry(
    entry: "MarketplaceSkill",
    registry_url: str,
    workspace: Path | None,
    scope: str,
    timeout: float,
    target_root: Path | None,
    target: str,
    home: Path | None,
) -> ExtensionInstall:
    from harness.skills_marketplace import install_marketplace_entry

    installed = install_marketplace_entry(
        entry,
        registry_url=registry_url,
        target_root=target_root,
        target=target,
        home=home,
        scope=scope,
        workspace=workspace,
        timeout=timeout,
    )
    return ExtensionInstall(
        kind="skill",
        name=entry.name,
        version=entry.version or "",
        scope=scope,
        sha256=installed.sha256,
        path=installed.skill_dir,
        index_file=installed.index_file,
        skill=installed,
    )


def _install_plugin_entry(
    entry: "MarketplaceSkill",
    registry_url: str,
    workspace: Path | None,
    scope: str,
    consent: str | Iterable[str],
    home: Path | None,
    timeout: float,
    expected: str,
) -> ExtensionInstall:
    from harness.skills_marketplace import fetch_verified_bytes

    if workspace is None:
        _raise("extension_workspace_required", "для установки kind=plugin нужен workspace проекта")
    url = _resolve_package_url(registry_url, entry)
    data, digest = fetch_verified_bytes(
        url, expected_sha256=expected, name=entry.name, max_bytes=MAX_PACKAGE_BYTES, timeout=timeout,
    )
    # Разбор до записи: id/version/consent сверяются с индексом, ничего не пишется при ошибке.
    package = parse_plugin_package(data, expected_sha256=expected)
    _check_package_identity(entry, package)
    require_consent(package.capabilities, consent, plugin_id=package.id)
    installed = install_plugin_package(
        data,
        expected_sha256=expected,
        workspace=workspace,
        scope=scope,
        consent=consent,
        home=home,
    )
    return ExtensionInstall(
        kind="plugin",
        name=installed.id,
        version=installed.version,
        scope=scope,
        sha256=digest,
        path=installed.plugin_dir,
        index_file=installed.index_file,
        package=installed,
    )


def _check_package_identity(entry: "MarketplaceSkill", package: PluginPackage) -> None:
    if package.id != entry.name:
        _raise(
            "extension_name_mismatch",
            f"индекс объявляет {entry.name!r}, а пакет — {package.id!r}",
        )
    if entry.version and package.version != entry.version:
        _raise(
            "extension_version_mismatch",
            f"индекс объявляет версию {entry.version}, а пакет — {package.version}",
        )


def _install_component_entry(
    entry: "MarketplaceSkill",
    registry_url: str,
    workspace: Path | None,
    scope: str,
    consent: str | Iterable[str],
    home: Path | None,
    timeout: float,
    expected: str,
) -> ExtensionInstall:
    from harness.skills_marketplace import fetch_verified_bytes

    if workspace is None:
        _raise("extension_workspace_required", f"для установки kind={entry.kind} нужен workspace проекта")
    if entry.archive:
        _raise(
            "extension_archive_required",
            f"kind={entry.kind} устанавливается одним файлом; archive не поддерживается",
        )
    if PLUGIN_ID_RE.fullmatch(entry.name) is None:
        _raise(
            "extension_name_invalid",
            f"id {entry.name!r} должен быть lower-case слагом [a-z0-9._-] для kind={entry.kind}",
        )
    if entry.kind == "command" and _COMMAND_NAME_RE.fullmatch(entry.name) is None:
        _raise(
            "extension_name_invalid",
            f"имя команды {entry.name!r} должно быть [a-z0-9][a-z0-9-]{{0,47}}",
        )
    capabilities = COMPONENT_CAPABILITIES[entry.kind]
    require_consent(capabilities, consent, plugin_id=entry.name)
    url = _resolve_component_url(registry_url, entry)
    data, digest = fetch_verified_bytes(
        url, expected_sha256=expected, name=entry.name, max_bytes=MAX_COMPONENT_BYTES, timeout=timeout,
    )
    text = _validate_component_content(entry.kind, data, entry.name)
    archive = _build_component_archive(entry, text)
    archive_digest = hashlib.sha256(archive).hexdigest()
    installed = install_plugin_package(
        archive,
        expected_sha256=archive_digest,
        workspace=workspace,
        scope=scope,
        consent=consent,
        home=home,
    )
    return ExtensionInstall(
        kind=entry.kind,
        name=installed.id,
        version=installed.version,
        scope=scope,
        sha256=digest,
        path=installed.plugin_dir,
        index_file=installed.index_file,
        package=installed,
    )


__all__ = [
    "COMPONENT_CAPABILITIES",
    "COMPONENT_KINDS",
    "INSTALLABLE_KINDS",
    "KINDS",
    "MAX_COMPONENT_BYTES",
    "PACKAGE_SUFFIXES",
    "ExtensionIndex",
    "ExtensionIndexError",
    "ExtensionInstall",
    "check_extension_engines",
    "fetch_extension_index",
    "install_extension",
    "install_extension_entry",
    "parse_extension_index",
    "search_extensions",
]
