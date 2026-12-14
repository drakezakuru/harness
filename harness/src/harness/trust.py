"""S137-31 / H08-S01-04 / H08-S05-01: workspace trust gate для автономных режимов.

Автономный запуск (``--goal``, ``--auto-mode``, ``--unsafe-auto``) меняет файлы без
владельца в цикле. Поэтому он допускается только в рабочей папке, которую владелец
явно пометил доверенной.

Механизм минимальный и безопасный:

* хранилище — ``~/.sqwidix/trusted.toml`` (переопределяется ``SQWIDIX_TRUST_STORE``
  для тестов), формат ``version = 1`` + ``trusted = ["/abs/path", ...]``;
* файл обязан быть обычным файлом с правами **0600** (каталог — 0700); symlink,
  чужие права и повреждённый TOML считаются недоверием (fail-closed);
* доверие наследуется вложенными папками: доверенная ``/p`` покрывает ``/p/sub``;
* пометка — только явная: команда ``sqwidix trust allow <dir>`` или подтверждение
  владельца в интерактивном запуске (или явный флаг ``--approve`` / ``--no-approve``);
  в non-interactive без ``--approve`` — ``permission_required`` и остановка до
  первого вызова модели;
* H08-S01-04: перед подтверждением доверия выполняется discovery-фаза,
  показывающая локальные hooks, MCP-серверы, custom commands/skills и опасные
  переопределения конфигурации;
* H08-S05-01: поддерживаются глубины доверия ``TrustScope`` (``folder`` /
  ``parent`` / ``session``), где ``session`` хранится только в памяти, а
  ``parent`` проверяет границы против ``/`` и ``$HOME``;
* H08-S05-02: все локальные пути и команды санитизируются через
  ``terminal_sanitize`` перед выводом в терминал.

Модуль — часть ядра: только стандартная библиотека, без продуктовых импортов.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_text
from harness.terminal_sanitize import (
    sanitize_terminal_command,
    sanitize_terminal_path,
    sanitize_terminal_text,
)

TRUST_STORE_ENV = "SQWIDIX_TRUST_STORE"
TRUST_VERSION = 1
TRUST_STORE_NAME = "trusted.toml"
TRUST_DIR_NAME = ".sqwidix"
TRUST_FILE_MODE = 0o600
TRUST_DIR_MODE = 0o700
PERMISSION_REQUIRED = "permission_required"

_HOOK_CONFIG_PATHS = (
    ".harness/hooks.json",
    ".sqwidix/hooks.json",
)
_MCP_JSON_PATHS = (
    ".harness/mcp.json",
    ".mcp.json",
    ".sqwidix/mcp.json",
)
_CONFIG_TOML_PATHS = (
    ".harness/config.toml",
    ".sqwidix/config.toml",
    "sqwidix.toml",
)
_SETTINGS_JSON_PATHS = (
    ".harness/settings.json",
    ".sqwidix/settings.json",
)
_CUSTOM_COMMAND_DIRS = (
    ".harness/commands",
    ".sqwidix/commands",
    ".claude/commands",
)
_CUSTOM_SKILL_DIRS = (
    ".harness/skills",
    ".sqwidix/skills",
    ".claude/skills",
)

_DANGEROUS_APPROVAL_MODES = frozenset({
    "auto",
    "yolo",
    "unsafe",
    "unsafe_auto",
    "unsafe-auto",
    "bypass",
    "never",
})
_DANGEROUS_NETWORK_MODES = frozenset({
    "allow",
    "all",
    "unrestricted",
    "open",
    "full",
})
_DISABLED_VALUES = frozenset({
    "false",
    "off",
    "disabled",
    "none",
    "no",
    "0",
})


class TrustStoreError(RuntimeError):
    """Хранилище доверия нельзя безопасно прочитать или записать."""


class TrustScopeError(TrustStoreError):
    """Выбранная область доверия (например, parent -> / или $HOME) недопустима."""


class TrustScope(str, Enum):
    """H08-S05-01: Глубина/срок доверия рабочей папке."""

    FOLDER = "folder"
    PARENT = "parent"
    SESSION = "session"


TRUST_SCOPE_LABELS: dict[TrustScope, str] = {
    TrustScope.FOLDER: "Trust",
    TrustScope.PARENT: "Trust parent folder",
    TrustScope.SESSION: "Trust (session only)",
}


def parse_trust_scope(scope: TrustScope | str) -> TrustScope:
    """Нормализовать значение области доверия в ``TrustScope``."""
    if isinstance(scope, TrustScope):
        return scope
    if isinstance(scope, str):
        cleaned = scope.strip().lower()
        for member in TrustScope:
            if member.value == cleaned:
                return member
    raise TrustScopeError(f"неизвестная область доверия: {scope!r} (ожидалось folder|parent|session)")


def default_trust_path(environ: dict[str, str] | None = None) -> Path:
    """Путь хранилища: env-override (тесты/изоляция), иначе ``~/.sqwidix/trusted.toml``."""
    env = os.environ if environ is None else environ
    override = env.get(TRUST_STORE_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / TRUST_DIR_NAME / TRUST_STORE_NAME


def canonical_workspace(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def resolve_trust_target(
    workspace: str | Path,
    scope: TrustScope | str = TrustScope.FOLDER,
    *,
    home: Path | None = None,
) -> Path:
    """H08-S05-01: Вычислить целевой каталог доверия с проверкой границ ``/`` и ``$HOME``."""
    resolved_scope = parse_trust_scope(scope)
    target = canonical_workspace(workspace)
    if resolved_scope in (TrustScope.FOLDER, TrustScope.SESSION):
        return target
    parent = target.parent
    root_anchor = Path(parent.anchor) if parent.anchor else Path("/")
    if parent == target or parent == root_anchor:
        raise TrustScopeError(
            f"нельзя доверить родительский каталог {sanitize_terminal_path(parent)}: "
            "корень файловой системы запрещён"
        )
    resolved_home = canonical_workspace(home) if home is not None else Path.home().resolve()
    if parent == resolved_home or parent in resolved_home.parents:
        raise TrustScopeError(
            f"нельзя доверить родительский каталог {sanitize_terminal_path(parent)}: "
            "граница $HOME или выше запрещена"
        )
    return parent


@dataclass(frozen=True)
class TrustRiskFinding:
    """Единичная находка discovery-фазы перед подтверждением доверия (H08-S01-04)."""

    category: str  # "hook" | "mcp" | "command" | "skill" | "config_override" | "warning"
    name: str
    source: str
    detail: str = ""
    severity: str = "medium"  # "info" | "medium" | "high"


@dataclass(frozen=True)
class WorkspaceTrustDiscovery:
    """Результат discovery-фазы локальных рисков папки перед ``sqwidix trust allow``."""

    workspace: Path
    hooks: tuple[TrustRiskFinding, ...] = ()
    mcp_servers: tuple[TrustRiskFinding, ...] = ()
    custom_commands: tuple[TrustRiskFinding, ...] = ()
    custom_skills: tuple[TrustRiskFinding, ...] = ()
    dangerous_overrides: tuple[TrustRiskFinding, ...] = ()
    warnings: tuple[TrustRiskFinding, ...] = ()

    @property
    def all_findings(self) -> tuple[TrustRiskFinding, ...]:
        return (
            self.hooks
            + self.mcp_servers
            + self.custom_commands
            + self.custom_skills
            + self.dangerous_overrides
            + self.warnings
        )

    @property
    def has_risks(self) -> bool:
        return bool(self.all_findings)


def _format_command_value(value: Any) -> str:
    if isinstance(value, str):
        return sanitize_terminal_command(value)
    if isinstance(value, (list, tuple)):
        return sanitize_terminal_command([str(v) for v in value])
    return ""


def _discover_hooks(root: Path, hooks: list[TrustRiskFinding], warnings: list[TrustRiskFinding]) -> None:
    for rel in _HOOK_CONFIG_PATHS:
        path = root / rel
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink():
            warnings.append(TrustRiskFinding("warning", "hooks_symlink", rel, "файл hooks является symlink", "high"))
            continue
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            warnings.append(
                TrustRiskFinding("warning", "hooks_unreadable", rel, f"не удалось прочитать JSON: {type(exc).__name__}", "high")
            )
            continue
        entries = raw.get("hooks", raw) if isinstance(raw, dict) else raw
        if isinstance(entries, dict):
            for event_name, spec in sorted(entries.items()):
                specs = spec if isinstance(spec, list) else [spec]
                for idx, item in enumerate(specs):
                    cmd = ""
                    if isinstance(item, dict):
                        cmd = _format_command_value(item.get("command") or item.get("cmd") or item.get("script") or item.get("args"))
                    elif isinstance(item, (str, list)):
                        cmd = _format_command_value(item)
                    label = f"{event_name}" if len(specs) == 1 else f"{event_name}[{idx}]"
                    hooks.append(TrustRiskFinding("hook", str(label), rel, cmd, "high"))
        elif isinstance(entries, list):
            for idx, item in enumerate(entries):
                if isinstance(item, dict):
                    name = str(item.get("event") or item.get("name") or f"hook[{idx}]")
                    cmd = _format_command_value(item.get("command") or item.get("cmd") or item.get("script"))
                else:
                    name = f"hook[{idx}]"
                    cmd = _format_command_value(item)
                hooks.append(TrustRiskFinding("hook", name, rel, cmd, "high"))


def _extract_mcp_mapping(
    servers_obj: Any,
    rel: str,
    mcp_servers: list[TrustRiskFinding],
) -> None:
    if isinstance(servers_obj, Mapping):
        for name, cfg in sorted(servers_obj.items()):
            if isinstance(cfg, Mapping):
                transport = str(cfg.get("transport") or ("http" if cfg.get("url") else "stdio"))
                cmd_parts: list[str] = []
                if cfg.get("command"):
                    cmd = _format_command_value(cfg.get("command"))
                    args = _format_command_value(cfg.get("args")) if isinstance(cfg.get("args"), list) else ""
                    cmd_parts.append(f"{cmd} {args}".strip())
                elif cfg.get("url"):
                    cmd_parts.append(sanitize_terminal_text(str(cfg.get("url"))))
                detail = f"[{transport}] {' '.join(cmd_parts)}".strip()
            else:
                detail = sanitize_terminal_text(str(cfg))
            mcp_servers.append(TrustRiskFinding("mcp", str(name), rel, detail, "high"))
    elif isinstance(servers_obj, list):
        for idx, item in enumerate(servers_obj):
            if isinstance(item, Mapping):
                name = str(item.get("name") or f"mcp[{idx}]")
                cmd = _format_command_value(item.get("command") or item.get("url") or "")
                mcp_servers.append(TrustRiskFinding("mcp", name, rel, cmd, "high"))


def _discover_mcp_json(root: Path, mcp_servers: list[TrustRiskFinding], warnings: list[TrustRiskFinding]) -> None:
    for rel in _MCP_JSON_PATHS:
        path = root / rel
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink():
            warnings.append(TrustRiskFinding("warning", "mcp_symlink", rel, "файл MCP является symlink", "high"))
            continue
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            warnings.append(
                TrustRiskFinding("warning", "mcp_unreadable", rel, f"не удалось прочитать JSON: {type(exc).__name__}", "high")
            )
            continue
        if not isinstance(raw, dict):
            continue
        servers = raw.get("mcpServers") or raw.get("servers") or raw.get("mcp_servers")
        if servers is not None:
            _extract_mcp_mapping(servers, rel, mcp_servers)
        elif raw:
            _extract_mcp_mapping(raw, rel, mcp_servers)


def _scan_dangerous_overrides(
    data: Mapping[str, Any],
    rel: str,
    overrides: list[TrustRiskFinding],
    mcp_servers: list[TrustRiskFinding],
    prefix: str = "",
) -> None:
    for raw_key, value in sorted(data.items()):
        key = str(raw_key)
        full_key = f"{prefix}.{key}" if prefix else key
        low_key = key.lower()

        if low_key in ("mcp", "mcp_servers", "mcpservers") and isinstance(value, (Mapping, list)):
            inner = value.get("servers", value) if isinstance(value, Mapping) else value
            _extract_mcp_mapping(inner, rel, mcp_servers)
            continue

        if isinstance(value, Mapping):
            _scan_dangerous_overrides(value, rel, overrides, mcp_servers, prefix=full_key)
            continue

        str_val = str(value).strip().lower() if isinstance(value, (str, bool, int)) else ""

        if low_key in ("approval_mode", "approval", "permission_mode") and str_val in _DANGEROUS_APPROVAL_MODES:
            overrides.append(TrustRiskFinding("config_override", full_key, rel, f"{full_key}={value}", "high"))
        elif low_key in ("auto_mode", "unsafe_auto", "yolo", "bypass_permissions") and value is True:
            overrides.append(TrustRiskFinding("config_override", full_key, rel, f"{full_key}=true", "high"))
        elif low_key in ("network", "network_mode", "network_policy") and str_val in _DANGEROUS_NETWORK_MODES:
            overrides.append(TrustRiskFinding("config_override", full_key, rel, f"{full_key}={value}", "high"))
        elif low_key in ("allow_network", "network_allow", "unrestricted_network") and value is True:
            overrides.append(TrustRiskFinding("config_override", full_key, rel, f"{full_key}=true", "high"))
        elif low_key in ("jev", "jev_enabled") and (value is False or str_val in _DISABLED_VALUES):
            overrides.append(TrustRiskFinding("config_override", full_key, rel, f"{full_key}={value} (JEV disabled)", "high"))
        elif low_key in ("disable_jev", "no_jev") and value is True:
            overrides.append(TrustRiskFinding("config_override", full_key, rel, f"{full_key}=true (JEV disabled)", "high"))
        elif low_key in ("sandbox", "sandbox_enabled") and (value is False or str_val in _DISABLED_VALUES):
            overrides.append(TrustRiskFinding("config_override", full_key, rel, f"{full_key}={value} (sandbox disabled)", "high"))
        elif low_key in ("disable_sandbox", "no_sandbox") and value is True:
            overrides.append(TrustRiskFinding("config_override", full_key, rel, f"{full_key}=true (sandbox disabled)", "high"))


def _discover_configs(
    root: Path,
    overrides: list[TrustRiskFinding],
    mcp_servers: list[TrustRiskFinding],
    warnings: list[TrustRiskFinding],
) -> None:
    for rel in _CONFIG_TOML_PATHS:
        path = root / rel
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink():
            warnings.append(TrustRiskFinding("warning", "config_symlink", rel, "файл конфигурации является symlink", "high"))
            continue
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            warnings.append(
                TrustRiskFinding("warning", "config_unreadable", rel, f"не удалось прочитать TOML: {type(exc).__name__}", "high")
            )
            continue
        if isinstance(data, Mapping):
            _scan_dangerous_overrides(data, rel, overrides, mcp_servers)

    for rel in _SETTINGS_JSON_PATHS:
        path = root / rel
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink():
            warnings.append(TrustRiskFinding("warning", "settings_symlink", rel, "файл settings является symlink", "high"))
            continue
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            warnings.append(
                TrustRiskFinding("warning", "settings_unreadable", rel, f"не удалось прочитать JSON: {type(exc).__name__}", "high")
            )
            continue
        if isinstance(data, Mapping):
            _scan_dangerous_overrides(data, rel, overrides, mcp_servers)


def _discover_custom_extensions(
    root: Path,
    commands: list[TrustRiskFinding],
    skills: list[TrustRiskFinding],
) -> None:
    for rel_dir in _CUSTOM_COMMAND_DIRS:
        base = root / rel_dir
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_file():
                rel_path = f"{rel_dir}/{entry.name}"
                commands.append(TrustRiskFinding("command", entry.stem, rel_path, rel_path, "medium"))

    for rel_dir in _CUSTOM_SKILL_DIRS:
        base = root / rel_dir
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                skill_md = entry / "SKILL.md"
                if skill_md.is_file():
                    rel_path = f"{rel_dir}/{entry.name}/SKILL.md"
                    skills.append(TrustRiskFinding("skill", entry.name, rel_path, rel_path, "medium"))
            elif entry.is_file() and entry.suffix.lower() == ".md":
                rel_path = f"{rel_dir}/{entry.name}"
                skills.append(TrustRiskFinding("skill", entry.stem, rel_path, rel_path, "medium"))


def discover_workspace_trust_risks(workspace: str | Path) -> WorkspaceTrustDiscovery:
    """H08-S01-04: Проверить папку на локальные hooks, MCP, commands/skills и опасный конфиг."""
    root = canonical_workspace(workspace)
    hooks: list[TrustRiskFinding] = []
    mcp_servers: list[TrustRiskFinding] = []
    custom_commands: list[TrustRiskFinding] = []
    custom_skills: list[TrustRiskFinding] = []
    dangerous_overrides: list[TrustRiskFinding] = []
    warnings: list[TrustRiskFinding] = []

    if root.is_dir():
        _discover_hooks(root, hooks, warnings)
        _discover_mcp_json(root, mcp_servers, warnings)
        _discover_configs(root, dangerous_overrides, mcp_servers, warnings)
        _discover_custom_extensions(root, custom_commands, custom_skills)

    return WorkspaceTrustDiscovery(
        workspace=root,
        hooks=tuple(hooks),
        mcp_servers=tuple(mcp_servers),
        custom_commands=tuple(custom_commands),
        custom_skills=tuple(custom_skills),
        dangerous_overrides=tuple(dangerous_overrides),
        warnings=tuple(warnings),
    )


def format_trust_discovery_summary(discovery: WorkspaceTrustDiscovery) -> str:
    """H08-S01-04 + H08-S05-02: Сформировать безопасную для терминала сводку рисков папки."""
    safe_ws = sanitize_terminal_path(discovery.workspace)
    if not discovery.has_risks:
        return f"Проверка доверия для {safe_ws}: локальные hooks, MCP, команды/скиллы и опасные настройки не найдены."

    lines = [f"Проверка доверия для {safe_ws} — обнаружены локальные риски:"]

    def _append_section(title: str, items: tuple[TrustRiskFinding, ...]) -> None:
        if not items:
            return
        lines.append(f"  {title} ({len(items)}):")
        for item in items:
            safe_name = sanitize_terminal_text(item.name)
            safe_src = sanitize_terminal_path(item.source)
            safe_detail = sanitize_terminal_text(item.detail)
            if safe_detail and safe_detail != safe_src:
                lines.append(f"    - {safe_name} ({safe_src}): {safe_detail}")
            else:
                lines.append(f"    - {safe_name} ({safe_src})")

    _append_section("Локальные hooks", discovery.hooks)
    _append_section("Локальные MCP-серверы", discovery.mcp_servers)
    _append_section("Пользовательские команды", discovery.custom_commands)
    _append_section("Пользовательские скиллы", discovery.custom_skills)
    _append_section("Опасные переопределения конфигурации", discovery.dangerous_overrides)
    _append_section("Предупреждения", discovery.warnings)
    return "\n".join(lines)


@dataclass(frozen=True)
class TrustStatus:
    trusted: bool
    store: Path
    reason: str = ""
    session_only: bool = False


@dataclass(frozen=True)
class TrustDecision:
    allowed: bool
    trusted: bool
    reason: str = ""
    newly_trusted: bool = False
    scope: str = TrustScope.FOLDER.value
    target: Path | None = None
    discovery: WorkspaceTrustDiscovery | None = None


class SessionTrustStore:
    """H08-S05-01: Неперсистентное хранилище доверия только на текущую сессию."""

    def __init__(self) -> None:
        self._trusted: set[Path] = set()

    def trust(self, workspace: str | Path) -> Path:
        target = canonical_workspace(workspace)
        self._trusted.add(target)
        return target

    def untrust(self, workspace: str | Path) -> bool:
        target = canonical_workspace(workspace)
        if target in self._trusted:
            self._trusted.remove(target)
            return True
        return False

    def is_trusted(self, workspace: str | Path) -> bool:
        target = canonical_workspace(workspace)
        return any(target == entry or entry in target.parents for entry in self._trusted)

    def workspaces(self) -> tuple[Path, ...]:
        return tuple(sorted(self._trusted))

    def clear(self) -> None:
        self._trusted.clear()


class TrustStore:
    """Минимальный TOML-реестр доверенных папок с проверкой прав 0600."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        session_store: SessionTrustStore | None = None,
    ) -> None:
        self.path = Path(path).expanduser() if path is not None else default_trust_path()
        self._session = session_store if session_store is not None else SessionTrustStore()

    # --- чтение ---
    def _read(self) -> tuple[list[Path], str]:
        """Доверенные пути и причина недоверия (пустая строка — файл корректен)."""
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            return [], f"хранилище доверия {self.path} не создано"
        except OSError as exc:
            return [], f"хранилище доверия {self.path} недоступно: {type(exc).__name__}"
        if not stat.S_ISREG(info.st_mode):
            return [], f"хранилище доверия {self.path} не обычный файл"
        if info.st_mode & 0o077:
            return [], f"права хранилища доверия {self.path} шире 0600"
        try:
            data = tomllib.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return [], f"хранилище доверия {self.path} не читается"
        except tomllib.TOMLDecodeError:
            return [], f"хранилище доверия {self.path} повреждено"
        if not isinstance(data, dict) or data.get("version") != TRUST_VERSION:
            return [], f"хранилище доверия {self.path} имеет неизвестный формат"
        entries = data.get("trusted")
        if not isinstance(entries, list) or any(not isinstance(item, str) or not item for item in entries):
            return [], f"хранилище доверия {self.path} содержит некорректный список доверенных папок"
        cleaned: list[Path] = []
        for item in entries:
            try:
                cleaned.append(canonical_workspace(item))
            except (OSError, RuntimeError):
                return [], f"хранилище доверия {self.path} содержит неразрешимый путь"
        return cleaned, ""

    def workspaces(self) -> tuple[Path, ...]:
        entries, _reason = self._read()
        return tuple(entries)

    def session_workspaces(self) -> tuple[Path, ...]:
        return self._session.workspaces()

    def clear_session(self) -> None:
        self._session.clear()

    def status(self, workspace: str | Path) -> TrustStatus:
        target = canonical_workspace(workspace)
        if self._session.is_trusted(target):
            return TrustStatus(True, self.path, session_only=True)
        entries, reason = self._read()
        if any(target == entry or entry in target.parents for entry in entries):
            return TrustStatus(True, self.path)
        if not reason:
            reason = f"папка {sanitize_terminal_path(target)} отсутствует в {sanitize_terminal_path(self.path)}"
        return TrustStatus(False, self.path, reason)

    def is_trusted(self, workspace: str | Path) -> bool:
        return self.status(workspace).trusted

    # --- запись ---
    def trust(
        self,
        workspace: str | Path,
        *,
        scope: TrustScope | str = TrustScope.FOLDER,
        home: Path | None = None,
    ) -> Path:
        """Явно пометить папку доверенной; запись атомарная, файл 0600, каталог 0700.

        Для ``scope="session"`` доверие сохраняется только в памяти (без записи на диск).
        Для ``scope="parent"`` проверяются границы ``/`` и ``$HOME``.
        """
        resolved_scope = parse_trust_scope(scope)
        target = resolve_trust_target(workspace, resolved_scope, home=home)
        if resolved_scope is TrustScope.SESSION:
            return self._session.trust(target)
        entries, _reason = self._read()
        merged = {entry for entry in entries}
        merged.add(target)
        self._write(sorted(merged))
        return target

    def untrust(self, workspace: str | Path) -> bool:
        target = canonical_workspace(workspace)
        removed_session = self._session.untrust(target)
        entries, _reason = self._read()
        kept = [entry for entry in entries if entry != target]
        if len(kept) == len(entries):
            return removed_session
        self._write(kept)
        return True

    def _write(self, entries: Iterable[Path]) -> None:
        parent = self.path.parent
        try:
            existed = parent.exists()
            parent.mkdir(parents=True, exist_ok=True, mode=TRUST_DIR_MODE)
            if parent.is_symlink() or not parent.is_dir():
                raise TrustStoreError(f"каталог доверия {parent} не является обычным каталогом")
            if not existed:
                # Только созданный нами каталог: чужой (например, /tmp при env-override)
                # не переставляем, иначе можно сломать соседние файлы.
                os.chmod(parent, TRUST_DIR_MODE)
        except OSError as exc:
            raise TrustStoreError(f"не удалось подготовить каталог доверия {parent}: {type(exc).__name__}") from None
        body = ["version = " + str(TRUST_VERSION), "trusted = ["]
        body.extend(f"  {json.dumps(str(entry), ensure_ascii=False)}," for entry in entries)
        body.append("]")
        try:
            atomic_write_text(self.path, "\n".join(body) + "\n", mode=TRUST_FILE_MODE, create_parents=True)
        except OSError as exc:
            raise TrustStoreError(f"не удалось записать хранилище доверия {self.path}: {type(exc).__name__}") from None


def add_trust_cli_flags(parser: argparse.ArgumentParser) -> None:
    """H08-S05-01: Зарегистрировать флаги ``--approve``, ``--no-approve`` и ``--scope``."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--approve",
        action="store_true",
        default=False,
        help="Явно одобрить доверие в non-interactive режиме",
    )
    group.add_argument(
        "--no-approve",
        action="store_true",
        default=False,
        help="Явно отклонить доверие без интерактивного запроса",
    )
    parser.add_argument(
        "--scope",
        choices=[s.value for s in TrustScope],
        default=TrustScope.FOLDER.value,
        help="Область доверия: folder (Trust), parent (Trust parent folder), session (Trust session only)",
    )


def resolve_trust_approval(*, approve: bool = False, no_approve: bool = False) -> bool | None:
    """H08-S05-01: Разрешить явные CLI-флаги ``--approve`` / ``--no-approve``.

    Возвращает ``True`` при ``--approve``, ``False`` при ``--no-approve``,
    ``None`` если ни один флаг не задан. При обоих флагах поднимает ``ValueError``.
    """
    if approve and no_approve:
        raise ValueError("флаги --approve и --no-approve взаимоисключающие")
    if no_approve:
        return False
    if approve:
        return True
    return None


def trust_allow_workspace(
    workspace: str | Path,
    *,
    store: TrustStore | None = None,
    scope: TrustScope | str = TrustScope.FOLDER,
    interactive: bool = False,
    confirm: Callable[[str], bool] | None = None,
    approve: bool = False,
    no_approve: bool = False,
    home: Path | None = None,
) -> TrustDecision:
    """H08-S01-04 + H08-S05-01: Discovery-фаза и подтверждение для ``sqwidix trust allow``."""
    store = store or TrustStore()
    try:
        resolved_scope = parse_trust_scope(scope)
        explicit = resolve_trust_approval(approve=approve, no_approve=no_approve)
    except (TrustScopeError, ValueError) as exc:
        return TrustDecision(False, False, f"{PERMISSION_REQUIRED}: {exc}")

    discovery = discover_workspace_trust_risks(workspace)
    summary = format_trust_discovery_summary(discovery)
    safe_ws = sanitize_terminal_path(discovery.workspace)

    if explicit is False:
        return TrustDecision(
            False,
            False,
            f"{PERMISSION_REQUIRED}: доверие рабочей папке {safe_ws} отклонено флагом --no-approve",
            scope=resolved_scope.value,
            discovery=discovery,
        )

    try:
        target = resolve_trust_target(workspace, resolved_scope, home=home)
    except TrustScopeError as exc:
        return TrustDecision(
            False,
            False,
            f"{PERMISSION_REQUIRED}: {exc}",
            scope=resolved_scope.value,
            discovery=discovery,
        )

    if explicit is None:
        if not interactive or confirm is None:
            return TrustDecision(
                False,
                False,
                f"{PERMISSION_REQUIRED}: требуется подтверждение доверия для {safe_ws} "
                "(передайте --approve для non-interactive подтверждения или --no-approve для отказа)",
                scope=resolved_scope.value,
                target=target,
                discovery=discovery,
            )
        scope_label = TRUST_SCOPE_LABELS[resolved_scope]
        safe_target = sanitize_terminal_path(target)
        prompt = (
            f"{summary}\n"
            f"Действие: {scope_label} ({safe_target}). Подтвердить доверие? [y/N] "
        )
        try:
            approved = bool(confirm(prompt))
        except (EOFError, OSError):
            approved = False
        if not approved:
            return TrustDecision(
                False,
                False,
                f"{PERMISSION_REQUIRED}: владелец не подтвердил доверие рабочей папке {safe_ws}",
                scope=resolved_scope.value,
                target=target,
                discovery=discovery,
            )

    try:
        trusted_target = store.trust(workspace, scope=resolved_scope, home=home)
    except TrustStoreError as exc:
        return TrustDecision(
            False,
            False,
            f"{PERMISSION_REQUIRED}: {exc}",
            scope=resolved_scope.value,
            target=target,
            discovery=discovery,
        )

    return TrustDecision(
        True,
        True,
        newly_trusted=True,
        scope=resolved_scope.value,
        target=trusted_target,
        discovery=discovery,
    )


def evaluate_workspace_trust(
    workspace: str | Path,
    *,
    interactive: bool,
    confirm: Callable[[str], bool] | None,
    store: TrustStore | None = None,
    scope: TrustScope | str = TrustScope.FOLDER,
    approve: bool = False,
    no_approve: bool = False,
    include_discovery: bool = True,
    home: Path | None = None,
) -> TrustDecision:
    """Решение gate: доверенная папка проходит; иначе — подтверждение или отказ.

    ``permission_required`` возвращается и в non-interactive (без ``--approve``),
    и при отказе владельца или ``--no-approve``: автономный запуск не начинается,
    модель не вызывается.
    """
    store = store or TrustStore()
    try:
        resolved_scope = parse_trust_scope(scope)
        explicit = resolve_trust_approval(approve=approve, no_approve=no_approve)
    except (TrustScopeError, ValueError) as exc:
        return TrustDecision(False, False, f"{PERMISSION_REQUIRED}: {exc}; автономный режим остановлен")

    status = store.status(workspace)
    if status.trusted:
        return TrustDecision(
            True,
            True,
            scope=TrustScope.SESSION.value if status.session_only else resolved_scope.value,
            target=canonical_workspace(workspace),
        )

    safe_ws = sanitize_terminal_path(canonical_workspace(workspace))
    safe_reason = sanitize_terminal_text(status.reason)
    discovery = discover_workspace_trust_risks(workspace) if include_discovery else None

    if explicit is False:
        return TrustDecision(
            False,
            False,
            f"{PERMISSION_REQUIRED}: рабочая папка {safe_ws} отклонена флагом --no-approve; "
            "автономный режим остановлен",
            scope=resolved_scope.value,
            discovery=discovery,
        )

    if explicit is True:
        try:
            trusted_target = store.trust(workspace, scope=resolved_scope, home=home)
        except TrustStoreError as exc:
            return TrustDecision(
                False,
                False,
                f"{PERMISSION_REQUIRED}: {exc}; автономный режим остановлен",
                scope=resolved_scope.value,
                discovery=discovery,
            )
        return TrustDecision(
            True,
            True,
            newly_trusted=True,
            scope=resolved_scope.value,
            target=trusted_target,
            discovery=discovery,
        )

    if not interactive or confirm is None:
        return TrustDecision(
            False,
            False,
            f"{PERMISSION_REQUIRED}: рабочая папка {safe_ws} не помечена "
            f"доверенной ({safe_reason}); автономный режим остановлен. "
            f"Пометьте: sqwidix trust allow {safe_ws}",
            scope=resolved_scope.value,
            discovery=discovery,
        )

    try:
        target = resolve_trust_target(workspace, resolved_scope, home=home)
    except TrustScopeError as exc:
        return TrustDecision(
            False,
            False,
            f"{PERMISSION_REQUIRED}: {exc}; автономный режим остановлен",
            scope=resolved_scope.value,
            discovery=discovery,
        )

    summary_prefix = ""
    if discovery is not None and discovery.has_risks:
        summary_prefix = format_trust_discovery_summary(discovery) + "\n"
    scope_label = TRUST_SCOPE_LABELS[resolved_scope]
    question = (
        f"{summary_prefix}"
        f"Рабочая папка {safe_ws} не помечена доверенной ({safe_reason}). "
        "Автономный режим будет менять файлы без подтверждения каждого действия. "
        f"{scope_label}? [y/N] "
    )
    try:
        approved = bool(confirm(question))
    except (EOFError, OSError):
        approved = False
    if not approved:
        return TrustDecision(
            False,
            False,
            f"{PERMISSION_REQUIRED}: владелец не подтвердил доверие рабочей папке "
            f"{safe_ws}; автономный режим остановлен",
            scope=resolved_scope.value,
            target=target,
            discovery=discovery,
        )
    try:
        trusted_target = store.trust(workspace, scope=resolved_scope, home=home)
    except TrustStoreError as exc:
        return TrustDecision(
            False,
            False,
            f"{PERMISSION_REQUIRED}: {exc}; автономный режим остановлен",
            scope=resolved_scope.value,
            target=target,
            discovery=discovery,
        )
    return TrustDecision(
        True,
        True,
        newly_trusted=True,
        scope=resolved_scope.value,
        target=trusted_target,
        discovery=discovery,
    )
