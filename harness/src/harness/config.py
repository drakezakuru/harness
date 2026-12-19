"""Конфигурация (контракт, раздел 10). Строгая: неизвестный ключ — ошибка запуска, чтобы убранные
настройки (например `shell`) не жили молча. Ключи не хранятся — только пути к файлам с правами 600."""

from __future__ import annotations

import os
import re
import shlex
import stat
import string
import subprocess
import threading
import time
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .approvals import validate_approval_entry, validate_auto_class
from .limits import Limits, finite_limit
from .network_gate import (
    NETWORK_MODES,
    NetworkMode,
    NetworkPolicy,
    NetworkPolicyScopeError,
    scope_network_policy,
)
from .permissions import PermissionRuleError, parse_host_rules
from .profile import ProfileError, ServerProfile
from .progress_heartbeat import DEFAULT_INTERVAL_S

# S134-04: имя LLM-профиля — короткий стабильный идентификатор, не путь и не Model ID.
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ModelConfig:
    base_url: str = "http://127.0.0.1:12040/v1"
    model: str = "local"
    key_file: str | None = None
    input_usd_per_mtok: float = 0.0
    output_usd_per_mtok: float = 0.0
    timeout: float | None = 120.0
    # A20: the engine never substitutes a token ceiling of its own. `max_output_tokens`
    # is the legacy wire name; `provider_max_output_tokens` is the honest name for a
    # route that *requires* the field (the provider's own maximum, not a task budget).
    # Both unset means `max_tokens` is omitted from the request entirely.
    max_output_tokens: int | None = None
    provider_max_output_tokens: int | None = None
    # Empty reply (finish_reason=stop, no visible text) is its own retryable class:
    # retry the same request this many times before an honest model_error. No K2 penalty.
    empty_retries: int = 1
    # S132-04: append a nudge line on the empty-reply retry. Off by default; the K2
    # counter stays strict either way.
    empty_nudge: bool = False
    # S138-07: transport retry policy per route: exponential backoff with jitter.
    retry_max: int = 5
    retry_base_s: float = 1.0
    # Stream the completion over SSE: bytes flow while the model generates, so
    # gateways that drop silent long requests keep the connection alive.
    stream: bool = False
    # S139-04: explicit owner opt-in that THIS route accepts image parts (PNG/JPEG).
    # Off by default: the provider may support vision, but the harness sends pictures
    # only when the owner declares it. A route without this flag never receives an
    # image part (HttpModel degrades it to a text note at the wire boundary).
    vision: bool = False


MODEL_KEY = "SQWIDIX_API_KEY"
_MODEL_KEY_ALIASES = frozenset({MODEL_KEY, "HARNESS_API_KEY"})

# S136-05: один вызов инструмента — не дольше стольких секунд; стоп после стольких таймаутов подряд.
DEFAULT_TOOL_TIMEOUT_S = 30.0
DEFAULT_MAX_CONSECUTIVE_TIMEOUTS = 3
MAX_CONSECUTIVE_TIMEOUTS_RANGE = (1, 10)

MODEL_FIELDS = set(ModelConfig.__dataclass_fields__)


@dataclass(frozen=True)
class JevConfig:
    url: str = "http://127.0.0.1:12043"
    timeout: float = 8.0
    every_n_steps: int = 15
    # Owner decision 2026-12-11: JEV is initially off. `on` re-enables the gate.
    mode: str = "off"


@dataclass(frozen=True)
class WorkspaceConfig:
    root: str = "./work"


@dataclass(frozen=True)
class SessionConfig:
    dir: str = "./sessions"
    checkpoint_every: int = 10


@dataclass(frozen=True)
class ArtifactsConfig:
    ttl_days: int = 7


@dataclass(frozen=True)
class NotifyConfig:
    key_file: str


@dataclass(frozen=True)
class HeartbeatConfig:
    """Периодичность краткого прогресс-отчёта в чат/панель; `None` (`"off"`) выключает."""

    interval_s: float | None = DEFAULT_INTERVAL_S


@dataclass(frozen=True)
class ContextConfig:
    max_chars: int = 100_000
    keep_groups: int = 5
    # S135-15: `model` — the model writes a summary first (chain of previous summaries,
    # extracted file operations, stable prefix kept byte-identical); the mechanical
    # clearing stays as the fallback. `mechanical` — the old path only.
    compaction: str = "model"
    # How many summaries of the chain stay in the context (newest first). A count, not a size.
    summary_chain: int = 3


@dataclass(frozen=True)
class InstructionsConfig:
    """Project and user instructions (S132-16, S133-07, S137-20).

    Per directory level, from the project root (the nearest `.git` marker, never above
    the workspace) down to the working directory: ``override_name`` replaces the level
    entirely, then the first of ``filenames`` that exists, then the first of
    ``fallback_names``. The user level (``user_dir``: ``AGENTS.md`` and ``rules/*.md``)
    is loaded last; a project rule with the same file name wins over the user one.
    """

    enabled: bool = True
    filenames: tuple[str, ...] = ("AGENTS.md",)
    override_name: str | None = "AGENTS.override.md"
    fallback_names: tuple[str, ...] = ("CLAUDE.md",)
    user_dir: str | None = "~/.sqwidix"
    rules_dir: str | None = ".harness/rules"
    # Nested instruction files load on demand, when a file inside is read or listed.
    lazy: bool = True


COMPACTION_MODES = frozenset({"model", "mechanical"})


@dataclass(frozen=True)
class SkillsConfig:
    """База знаний скиллов: индекс + подгрузка релевантных по задаче (load-on-demand).

    ``root`` — каталог skilldex; ``manifest_path`` — файл с разрешёнными приватными
    скиллами (без него доступны только публичные curated-скиллы).
    """

    enabled: bool = False
    # W045-14: пустой root — скиллы выключены (нет путей владельца в OSS-дефолте).
    root: str = ""
    manifest_path: str | None = None
    context_budget_tokens: int = 1500
    max_skills: int = 5

    def __post_init__(self) -> None:
        # W045-14: без каталога скиллы не индексируются — пустой root означает «выключено».
        if self.enabled and not str(self.root or "").strip():
            object.__setattr__(self, "enabled", False)


@dataclass(frozen=True)
class WebConfig:
    search_url: str | None = None


@dataclass(frozen=True)
class OwnerConfig:
    """Выбор серверного API владельца. Пароль/cookie/CSRF здесь не хранятся: пароль — только из окружения
    (`SQWIDIX_OWNER_PASSWORD`, прежнее `HARNESS_OWNER_PASSWORD`) или из файла `password_file`
    с правами 600 (ключ `OWNER_PASSWORD=`)."""

    api_base: str
    password_file: str | None = None
    timeout: float = 15.0


@dataclass(frozen=True)
class MemoryConfig:
    """Persistent memory: opt-in, чтобы не создавать SQLite в чужих сессиях молча."""

    enabled: bool = False
    db_path: str = ""
    user_id: str = "default"
    context_chars: int = 2000
    review_interval_hours: float = 24.0
    review_every_n_tasks: int = 20
    max_facts: int = 50


@dataclass(frozen=True)
class ToolsConfig:
    """S136-05: явный предел времени на один вызов инструмента и остановка после N таймаутов подряд.

    ``timeout_s=None`` (в конфиге ``"off"``) выключает предел. Ограничение только по времени (A20).
    ``max_consecutive_timeouts`` — сколько таймаутов подряд выдерживает цикл; любой инструмент,
    уложившийся в срок, обнуляет счётчик.
    """

    timeout_s: float | None = DEFAULT_TOOL_TIMEOUT_S
    max_consecutive_timeouts: int = DEFAULT_MAX_CONSECUTIVE_TIMEOUTS


@dataclass(frozen=True)
class VerificationConfig:
    """Trusted host-configured checks. Never populated from a workspace or a cycle command."""

    allowlist: dict[str, tuple[str, ...]] = field(default_factory=dict)


# S133-13: `simple` is the default cycle profile (per-step workspace snapshots +
# /undo//redo); `advanced` keeps the full CycleRegistry/ledger/rollback/rewind surface.
CYCLE_PROFILES = frozenset({"simple", "advanced"})


@dataclass(frozen=True)
class CycleConfig:
    """S133-13: cycle profile selection, strict (`[cycle] profile`)."""

    profile: str = "simple"

    def __post_init__(self) -> None:
        if not isinstance(self.profile, str) or self.profile not in CYCLE_PROFILES:
            raise ValueError(f"unknown cycle profile: {self.profile!r}")


def _default_plan_split() -> Any:
    """F-01 config defaults live in zone_run; imported lazily to keep config.py a leaf module."""
    from .zone_run import PlanSplitConfig

    return PlanSplitConfig()


@dataclass(frozen=True)
class GitConfig:
    """S135-04: optional auto-commit of the agent's own edits; off by default, never push.

    ``auto_commit`` — ``off`` | ``per_step`` (after the next non-mutating step closes a
    batch) | ``per_task`` (at finish). ``message`` — ``auto`` (deterministic subject) or a
    template with ``{action}``/``{paths}``/``{count}``. ``trailer`` adds
    ``Co-authored-by: sqwidix (<model>)``.
    """

    auto_commit: str = "off"
    message: str = "auto"
    trailer: bool = True


@dataclass(frozen=True)
class ApprovalConfig:
    """S132-07/S135-12: human-only правила и auto-approve по классам действий.

    Значения — сырые строки правил: строгая проверка выполняется в `harness.approvals`,
    разбор в `ApprovalPolicy` — на каждом запуске, без глобального состояния.
    """

    human_only: tuple[str, ...] = ()
    auto_approve: tuple[str, ...] = ()
    # S133-03/A1-Z2: сохранённые решения once/always/reject и project-store.
    saved: bool = True
    store: str = ".harness/approvals.json"


@dataclass(frozen=True)
class PermissionsConfig:
    """S133-02: упорядоченные правила `{action, resource, effect}`.

    Сырые таблицы сохраняются для round-trip `config dump`; строгий разбор и
    превращение в `PermissionRule` — в `harness.permissions` на каждом запуске.
    """

    rules: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class NetworkConfig:
    """H08-S02-09: сетевая политика (`mode`: `deny` | `allowlist` | `allow`, `allowed_hosts`)."""

    mode: NetworkMode = "deny"
    allowed_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        policy = NetworkPolicy(mode=self.mode, allowed_hosts=self.allowed_hosts)
        object.__setattr__(self, "mode", policy.mode)
        object.__setattr__(self, "allowed_hosts", policy.allowed_hosts)

    def to_policy(self) -> NetworkPolicy:
        return NetworkPolicy(mode=self.mode, allowed_hosts=self.allowed_hosts)


def scope_network_config(
    global_network: NetworkConfig | Config,
    project_network: NetworkConfig | Config | None,
    *,
    fail_closed: bool = True,
) -> NetworkConfig:
    """Enforce local scoping of project ``[network]`` against global ``[network]`` (`H08-S02-09`).

    A project config can never weaken global ``mode`` (e.g. ``deny`` -> ``allowlist``/``allow``)
    and can never widen ``allowed_hosts`` beyond the globally trusted host list.
    """
    g_cfg = global_network.network if isinstance(global_network, Config) else global_network
    if project_network is None:
        return g_cfg
    p_cfg = project_network.network if isinstance(project_network, Config) else project_network
    scoped = scope_network_policy(g_cfg.to_policy(), p_cfg.to_policy(), fail_closed=fail_closed)
    return NetworkConfig(mode=scoped.mode, allowed_hosts=scoped.allowed_hosts)


@dataclass(frozen=True)
class SubagentsConfig:
    """W047-01: configurable subagent concurrency & tree limits (`[subagents]`)."""

    max_parallel: int = 4
    max_spawns_per_call: int = 6
    max_live: int = 20


@dataclass(frozen=True)
class Config:
    model: ModelConfig = field(default_factory=ModelConfig)
    jev: JevConfig = field(default_factory=JevConfig)
    limits: Limits = field(default_factory=Limits)
    subagents: SubagentsConfig = field(default_factory=SubagentsConfig)
    workspace: WorkspaceConfig = field(default_factory=WorkspaceConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    artifacts: ArtifactsConfig = field(default_factory=ArtifactsConfig)
    notify: NotifyConfig | None = None
    heartbeat: HeartbeatConfig = field(default_factory=HeartbeatConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    web: WebConfig = field(default_factory=WebConfig)
    instructions: InstructionsConfig = field(default_factory=InstructionsConfig)
    server: ServerProfile | None = None
    owner: OwnerConfig | None = None
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    verification: VerificationConfig = field(default_factory=VerificationConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    git: GitConfig = field(default_factory=GitConfig)
    # S133-13: `simple` snapshots the workspace per step; `advanced` keeps cycle artifacts.
    cycle: CycleConfig = field(default_factory=CycleConfig)
    # S134-04: named saved LLM routes (`[profiles.<name>]`), switchable mid-session.
    model_profiles: dict[str, ModelConfig] = field(default_factory=dict)
    # S132-07/S135-12: human-only rules and per-class auto-approve.
    approvals: ApprovalConfig = field(default_factory=ApprovalConfig)
    # S133-02: ordered action/resource/effect rules checked before JEV.
    permissions: PermissionsConfig = field(default_factory=PermissionsConfig)
    # H08-S02-09: scoped network policy (`deny` | `allowlist` | `allow` + `allowed_hosts`).
    network: NetworkConfig = field(default_factory=NetworkConfig)
    fallback_model: ModelConfig | None = None
    mini_model: ModelConfig | None = None
    # S135-07: separate plan/act routes. The architect answers the plan phase,
    # the editor applies the approved plan; both fall back to the main model.
    architect_model: ModelConfig | None = None
    editor_model: ModelConfig | None = None
    model_wait_window_s: float | None = None
    # F-01 4.3.10: strict `[plan_split]` (A20: only steps/seconds budgets).
    plan_split: Any = field(default_factory=_default_plan_split)


def _section(data: dict[str, Any], name: str, allowed: set[str]) -> dict[str, Any]:
    raw = data.get(name, {})
    if not isinstance(raw, dict):
        raise ConfigError(f"[{name}] должен быть разделом")
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"[{name}]: неизвестные ключи {', '.join(sorted(unknown))}")
    return raw


def _number(section: str, key: str, value: Any, *, integer: bool, allow_off: bool) -> float | int | None:
    if allow_off and (value is None or value == "off"):
        return None
    ok = isinstance(value, int) if integer else isinstance(value, int | float)
    if isinstance(value, bool) or not ok or not finite_limit(value) or value <= 0:
        want = "целое положительное" if integer else "конечное положительное число"
        suffix = ' или "off"' if allow_off else ""
        raise ConfigError(f"[{section}].{key}: нужно {want}{suffix}, получено {value!r}")
    if integer:
        return value
    try:
        return float(value)
    except OverflowError:
        raise ConfigError(f"[{section}].{key}: число слишком велико для вещественного лимита, получено {value!r}") from None


def _file_name(section: str, key: str, value: Any) -> str:
    """A bare file name for an instruction file: never a path, never empty, no controls."""
    if (not isinstance(value, str) or not value or value != value.strip() or value in {".", ".."}
            or any(char in "/\\:" for char in value) or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)):
        raise ConfigError(f"[{section}].{key}: нужно имя файла без разделителей пути, получено {value!r}")
    return value


def _file_name_list(section: str, key: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"[{section}].{key}: нужен массив имён файлов")
    names = tuple(_file_name(section, key, item) for item in value)
    if len(set(names)) != len(names):
        raise ConfigError(f"[{section}].{key}: имена файлов повторяются")
    return names


def _instructions_section(data: dict[str, Any]) -> InstructionsConfig:
    section = _section(data, "instructions", {"enabled", "filenames", "override_name", "fallback_names",
                                              "user_dir", "rules_dir", "lazy"})
    enabled = section.get("enabled", True)
    lazy = section.get("lazy", True)
    if not isinstance(enabled, bool):
        raise ConfigError("[instructions].enabled: нужно true или false")
    if not isinstance(lazy, bool):
        raise ConfigError("[instructions].lazy: нужно true или false")
    names = _file_name_list("instructions", "filenames", section.get("filenames", list(InstructionsConfig.filenames)))
    fallback = _file_name_list("instructions", "fallback_names",
                               section.get("fallback_names", list(InstructionsConfig.fallback_names)))
    clash = set(names) & set(fallback)
    if clash:
        raise ConfigError(f"[instructions]: fallback_names не должны повторять filenames: {', '.join(sorted(clash))}")
    override = section.get("override_name", InstructionsConfig.override_name)
    if override is None or override == "off":
        override = None
    else:
        override = _file_name("instructions", "override_name", override)
        if override in names or override in fallback:
            raise ConfigError("[instructions].override_name: имя override-файла не должно совпадать с filenames/fallback_names")
    user_dir = section.get("user_dir", InstructionsConfig.user_dir)
    if user_dir is None or user_dir == "off":
        user_dir = None
    elif not isinstance(user_dir, str) or not user_dir.strip() or "\x00" in user_dir:
        raise ConfigError(f"[instructions].user_dir: нужен путь к каталогу или \"off\", получено {user_dir!r}")
    rules_dir = section.get("rules_dir", InstructionsConfig.rules_dir)
    if rules_dir is None or rules_dir == "off":
        rules_dir = None
    elif (not isinstance(rules_dir, str) or not rules_dir.strip() or "\x00" in rules_dir
          or rules_dir.startswith(("/", "\\")) or "\\" in rules_dir
          or any(part in {"", ".", ".."} for part in rules_dir.split("/"))):
        raise ConfigError(f"[instructions].rules_dir: нужен относительный путь без '..', получено {rules_dir!r}")
    return InstructionsConfig(enabled=enabled, filenames=names, override_name=override, fallback_names=fallback,
                              user_dir=user_dir, rules_dir=rules_dir, lazy=lazy)


def _context_section(data: dict[str, Any]) -> ContextConfig:
    section = _section(data, "context", {"max_chars", "keep_groups", "compaction", "summary_chain"})
    mode = section.get("compaction", ContextConfig.compaction)
    if mode not in COMPACTION_MODES:
        raise ConfigError(f"[context].compaction: нужно 'model' или 'mechanical', получено {mode!r}")
    chain = section.get("summary_chain", ContextConfig.summary_chain)
    if type(chain) is not int or not 1 <= chain <= 10:
        raise ConfigError(f"[context].summary_chain: нужно целое 1..10 (число сводок в цепочке, не размер), получено {chain!r}")
    return ContextConfig(max_chars=section.get("max_chars", ContextConfig.max_chars),
                         keep_groups=section.get("keep_groups", ContextConfig.keep_groups),
                         compaction=mode, summary_chain=chain)


def _route_from_fields(raw: dict[str, Any], section: str) -> ModelConfig:
    """Общая строгая проверка одной model-route (основной маршрут, fallback, профиль)."""
    fields = dict(_section({section: raw}, section, MODEL_FIELDS))
    url, name = fields.get("base_url"), fields.get("model")
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        valid_url = (parsed is not None and parsed.scheme in {"http", "https"} and parsed.hostname
                     and parsed.username is None and parsed.password is None
                     and parsed.port != 0 and not parsed.query and not parsed.fragment
                     and not any(char.isspace() for char in url))
    except ValueError:
        valid_url = False
    if not valid_url or not isinstance(name, str) or not name.strip():
        raise ConfigError(f"[{section}]: нужны base_url (HTTP(S) без учётных данных) и model")
    key_file = fields.get("key_file")
    # `None` means "no external key file" (the dump round-trips it explicitly).
    if key_file is not None:
        if not isinstance(key_file, str) or not key_file.strip():
            raise ConfigError(f"[{section}].key_file: нужен путь к файлу, env:VAR_NAME или !command")
        validate_secret_ref(key_file, section=section)
    if "stream" in fields and not isinstance(fields["stream"], bool):
        raise ConfigError(f"[{section}].stream: нужно true или false")
    if "vision" in fields and not isinstance(fields["vision"], bool):
        raise ConfigError(f"[{section}].vision: нужно true или false")
    for name in ("timeout", "input_usd_per_mtok", "output_usd_per_mtok"):
        if name in fields:
            value = fields[name]
            if name == "timeout" and (value is None or value == "off"):
                fields[name] = None
                continue
            if not finite_limit(value) or value < 0:
                raise ConfigError(f"[{section}].{name}: некорректное число")
            if name == "timeout" or value:
                fields[name] = _number(section, name, value, integer=False, allow_off=False)
    if "max_output_tokens" in fields:
        fields["max_output_tokens"] = _number(section, "max_output_tokens", fields["max_output_tokens"],
                                              integer=True, allow_off=True)
    return ModelConfig(**fields)


def _optional_model_route(model: dict[str, Any], key: str) -> ModelConfig | None:
    if key not in model:
        return None
    return _route_from_fields(model[key], f"model.{key}")


def _profiles_section(data: dict[str, Any]) -> dict[str, ModelConfig]:
    """S134-04: `[profiles.<name>]` — полные маршруты, сохраняемые в конфиге.

    Профиль — это полноценный ModelConfig: те же ключи и та же строгая проверка,
    что у основного маршрута; имя профиля не путь и не Model ID.
    """
    raw = data.get("profiles", {})
    if not isinstance(raw, dict):
        raise ConfigError("[profiles] должен быть разделом профилей")
    if len(raw) > 32:
        raise ConfigError("[profiles]: не больше 32 профилей")
    profiles: dict[str, ModelConfig] = {}
    for name, fields in raw.items():
        if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
            raise ConfigError(f"[profiles]: недопустимое имя профиля {name!r}")
        if not isinstance(fields, dict):
            raise ConfigError(f"[profiles.{name}] должен быть таблицей модели")
        profiles[name] = _route_from_fields(fields, f"profiles.{name}")
    return profiles


def _approvals_section(data: dict[str, Any]) -> ApprovalConfig:
    """S132-07/S135-12: human-only правила и auto-approve по классам; неизвестное — ошибка."""
    section = _section(data, "approvals", {"human_only", "auto_approve", "saved", "store"})
    def entries(key: str) -> tuple[str, ...]:
        value = section.get(key, [])
        if not isinstance(value, list) or len(value) > 64:
            raise ConfigError(f"[approvals].{key}: нужен массив до 64 правил")
        if len(set(map(str, value))) != len(value) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"[approvals].{key}: правила — уникальные непустые строки")
        return tuple(value)
    human = entries("human_only")
    auto = entries("auto_approve")
    for entry in human:
        try:
            validate_approval_entry(entry)
        except ValueError as exc:
            raise ConfigError(f"[approvals].human_only: {exc}") from None
    for name in auto:
        try:
            validate_auto_class(name)
        except ValueError as exc:
            raise ConfigError(f"[approvals].auto_approve: {exc}") from None
    saved = section.get("saved", True)
    if not isinstance(saved, bool):
        raise ConfigError("[approvals].saved: нужен bool")
    store = section.get("store", ".harness/approvals.json")
    if not isinstance(store, str) or not store.strip() or len(store) > 256:
        raise ConfigError("[approvals].store: нужен непустой относительный путь до 256 символов")
    store_path = Path(store)
    if store_path.is_absolute() or ".." in store_path.parts:
        raise ConfigError("[approvals].store: путь должен быть относительным и внутри workspace")
    return ApprovalConfig(human_only=human, auto_approve=auto, saved=saved, store=store)


def _permissions_section(data: dict[str, Any]) -> PermissionsConfig:
    """S133-02: строгий `[permissions] rules`; неизвестное — ошибка запуска."""
    section = _section(data, "permissions", {"rules"})
    entries = section.get("rules", [])
    try:
        parse_host_rules(entries)
    except PermissionRuleError as exc:
        raise ConfigError(str(exc)) from None
    if not entries:
        return PermissionsConfig()
    return PermissionsConfig(rules=tuple(
        {"action": item["action"], "resource": item["resource"], "effect": item["effect"]}
        for item in entries
    ))


def _cycle_section(data: dict[str, Any]) -> CycleConfig:
    """S133-13: strict `[cycle]`; unknown keys and unknown profile values are startup errors."""
    section = _section(data, "cycle", {"profile"})
    profile = section.get("profile", CycleConfig.profile)
    if not isinstance(profile, str) or profile not in CYCLE_PROFILES:
        raise ConfigError(
            f"[cycle].profile: нужно 'simple' или 'advanced', получено {profile!r}"
        )
    return CycleConfig(profile=str(profile))


def _plan_split_section(data: dict[str, Any]) -> Any:
    """F-01 4.3.10: strict `[plan_split]`; tokens/max_kb/context_kb and unknown keys are errors."""
    from .zone_run import PlanSplitConfigError, parse_plan_split_config

    raw = data.get("plan_split", {})
    if not isinstance(raw, dict):
        raise ConfigError("[plan_split] должен быть разделом")
    try:
        return parse_plan_split_config(raw)
    except PlanSplitConfigError as exc:
        raise ConfigError(f"[plan_split] {exc}") from None


def _network_section(data: dict[str, Any]) -> NetworkConfig:
    """H08-S02-09: строгий `[network]`; mode (`deny`|`allowlist`|`allow`) и `allowed_hosts`."""
    section = _section(data, "network", {"mode", "allowed_hosts"})
    mode = section.get("mode", NetworkConfig.mode)
    if not isinstance(mode, str) or mode not in NETWORK_MODES:
        raise ConfigError(f"[network].mode: нужно 'deny', 'allowlist' или 'allow', получено {mode!r}")
    raw_hosts = section.get("allowed_hosts", [])
    if not isinstance(raw_hosts, list) or not all(isinstance(item, str) for item in raw_hosts):
        raise ConfigError("[network].allowed_hosts: нужен массив строк-хостов")
    try:
        return NetworkConfig(mode=mode, allowed_hosts=tuple(raw_hosts))  # type: ignore[arg-type]
    except ValueError as exc:
        raise ConfigError(f"[network]: {exc}") from None


def parse(data: dict[str, Any]) -> Config:
    unknown = set(data) - {"model", "jev", "limits", "subagents", "workspace", "session", "artifacts", "notify", "heartbeat", "context", "skills", "web", "server", "owner", "verification", "instructions", "tools", "git", "cycle", "profiles", "approvals", "permissions", "plan_split", "network"}
    unknown.discard("memory")
    if unknown:
        raise ConfigError(f"неизвестные разделы: {', '.join(sorted(unknown))}")

    m = _section(data, "model", MODEL_FIELDS | {"fallback", "mini", "architect", "editor", "wait_window_s"})
    for cap_key in ("max_output_tokens", "provider_max_output_tokens"):
        if cap_key in m:
            m[cap_key] = _number("model", cap_key, m[cap_key], integer=True, allow_off=True)
    if m.get("max_output_tokens") is not None and m.get("provider_max_output_tokens") is not None:
        raise ConfigError("[model]: задайте только provider_max_output_tokens — это честное имя потолка "
                          "провайдера; max_output_tokens оставлен как legacy-алиас")
    if "timeout" in m:
        m["timeout"] = _number("model", "timeout", m["timeout"], integer=False, allow_off=True)
    if "stream" in m and not isinstance(m["stream"], bool):
        raise ConfigError("[model].stream: нужно true или false")
    if "vision" in m and not isinstance(m["vision"], bool):
        raise ConfigError("[model].vision: нужно true или false")
    if "empty_nudge" in m and not isinstance(m["empty_nudge"], bool):
        raise ConfigError("[model].empty_nudge: нужно true или false")
    if "empty_retries" in m:
        value = m["empty_retries"]
        if type(value) is not int or not 0 <= value <= 2:
            raise ConfigError(f"[model].empty_retries: нужно целое 0..2, получено {value!r}")
    if "retry_max" in m:
        value = m["retry_max"]
        if type(value) is not int or not 0 <= value <= 10:
            raise ConfigError(f"[model].retry_max: нужно целое 0..10, получено {value!r}")
    if "retry_base_s" in m:
        m["retry_base_s"] = _number("model", "retry_base_s", m["retry_base_s"], integer=False, allow_off=False)
    if m.get("key_file") is not None:
        if not isinstance(m["key_file"], str) or not m["key_file"].strip():
            raise ConfigError("[model].key_file: нужен путь к файлу, env:VAR_NAME или !command")
        validate_secret_ref(m["key_file"], section="model")
    model = ModelConfig(**{key: value for key, value in m.items() if key in MODEL_FIELDS})
    model_wait_window_s = None
    if "wait_window_s" in m:
        raw_wait = m["wait_window_s"]
        if isinstance(raw_wait, bool) or not isinstance(raw_wait, int | float) or not isfinite(raw_wait) or raw_wait < 0:
            raise ConfigError(f"[model].wait_window_s: нужно конечное неотрицательное число, получено {raw_wait!r}")
        model_wait_window_s = float(raw_wait)
    j = _section(data, "jev", {"url", "timeout", "every_n_steps", "mode"})
    jev = JevConfig(**{k: j[k] for k in j})
    if jev.every_n_steps < 1:
        raise ConfigError("[jev].every_n_steps: нужно целое >= 1")
    if jev.mode not in {"off", "on"}:
        raise ConfigError(f"[jev].mode: нужно 'off' или 'on', получено {jev.mode!r}")

    if "tokens" in data.get("limits", {}) if isinstance(data.get("limits"), dict) else False:
        raise ConfigError("[limits].tokens: бюджет по токенам в проекте не применяется (A20): "
                          "ограничивают только время и число шагов — используйте [limits].seconds и [limits].steps")
    lim = _section(data, "limits", {"steps", "minutes", "usd", "hard_usd", "max_children", "max_depth",
                                    "seconds", "cycles", "protocol_errors", "repeated_actions",
                                    "repeated_actions_read_only", "no_progress_steps",
                                    "no_progress_read_only_steps", "denied_in_row"})
    protocol_errors = lim.get("protocol_errors", Limits().protocol_errors)
    if type(protocol_errors) is not int or not 3 <= protocol_errors <= 10:
        raise ConfigError(f"[limits].protocol_errors: нужно целое 3..10, получено {protocol_errors!r}")
    repeated_actions = lim.get("repeated_actions", Limits().repeated_actions)
    if type(repeated_actions) is not int or not 2 <= repeated_actions <= 10:
        raise ConfigError(f"[limits].repeated_actions: нужно целое 2..10, получено {repeated_actions!r}")
    repeated_actions_read_only = lim.get("repeated_actions_read_only")
    if repeated_actions_read_only is not None and (type(repeated_actions_read_only) is not int or not 2 <= repeated_actions_read_only <= 20):
        raise ConfigError(f"[limits].repeated_actions_read_only: нужно целое 2..20, получено {repeated_actions_read_only!r}")
    no_progress_steps = lim.get("no_progress_steps", Limits().no_progress_steps)
    if type(no_progress_steps) is not int or not 3 <= no_progress_steps <= 40:
        raise ConfigError(f"[limits].no_progress_steps: нужно целое 3..40, получено {no_progress_steps!r}")
    no_progress_read_only_steps = lim.get("no_progress_read_only_steps")
    if no_progress_read_only_steps is not None and (type(no_progress_read_only_steps) is not int or not 3 <= no_progress_read_only_steps <= 100):
        raise ConfigError(f"[limits].no_progress_read_only_steps: нужно целое 3..100, получено {no_progress_read_only_steps!r}")
    denied_in_row = lim.get("denied_in_row", Limits().denied_in_row)
    if type(denied_in_row) is not int or not 1 <= denied_in_row <= 10:
        raise ConfigError(f"[limits].denied_in_row: нужно целое 1..10, получено {denied_in_row!r}")
    limits = Limits(
        steps=_number("limits", "steps", lim.get("steps"), integer=True, allow_off=True),  # type: ignore[arg-type]
        minutes=_number("limits", "minutes", lim.get("minutes"), integer=False, allow_off=True),  # type: ignore[arg-type]
        usd=_number("limits", "usd", lim.get("usd"), integer=False, allow_off=True),  # type: ignore[arg-type]
        hard_usd=_number("limits", "hard_usd", lim.get("hard_usd"), integer=False, allow_off=True),  # type: ignore[arg-type]
        max_children=_number("limits", "max_children", lim.get("max_children"), integer=True, allow_off=True),  # type: ignore[arg-type]
        max_depth=_number("limits", "max_depth", lim.get("max_depth", Limits().max_depth), integer=True, allow_off=False),  # type: ignore[arg-type]
        seconds=_number("limits", "seconds", lim.get("seconds"), integer=False, allow_off=True),  # type: ignore[arg-type]
        cycles=_number("limits", "cycles", lim.get("cycles"), integer=True, allow_off=True),  # type: ignore[arg-type]
        protocol_errors=protocol_errors,
        repeated_actions=repeated_actions,
        repeated_actions_read_only=repeated_actions_read_only,
        no_progress_steps=no_progress_steps,
        no_progress_read_only_steps=no_progress_read_only_steps,
        denied_in_row=denied_in_row,
    )
    sub_raw = _section(data, "subagents", {"max_parallel", "max_spawns_per_call", "max_live"})
    sub_parallel = sub_raw.get("max_parallel", SubagentsConfig().max_parallel)
    if type(sub_parallel) is not int or not 1 <= sub_parallel <= 32:
        raise ConfigError(f"[subagents].max_parallel: нужно целое 1..32, получено {sub_parallel!r}")
    sub_spawns = sub_raw.get("max_spawns_per_call", SubagentsConfig().max_spawns_per_call)
    if type(sub_spawns) is not int or not 1 <= sub_spawns <= 64:
        raise ConfigError(f"[subagents].max_spawns_per_call: нужно целое 1..64, получено {sub_spawns!r}")
    sub_live = sub_raw.get("max_live", SubagentsConfig().max_live)
    if type(sub_live) is not int or not 1 <= sub_live <= 100:
        raise ConfigError(f"[subagents].max_live: нужно целое 1..100, получено {sub_live!r}")
    subagents = SubagentsConfig(max_parallel=sub_parallel, max_spawns_per_call=sub_spawns, max_live=sub_live)

    w = _section(data, "workspace", {"root"})
    s = _section(data, "session", {"dir", "checkpoint_every"})
    a = _section(data, "artifacts", {"ttl_days"})
    c = _context_section(data)
    instructions = _instructions_section(data)
    profiles = _profiles_section(data)
    approvals = _approvals_section(data)
    permissions = _permissions_section(data)
    network = _network_section(data)
    cycle = _cycle_section(data)
    plan_split = _plan_split_section(data)
    sk = _section(data, "skills", {"enabled", "root", "manifest_path", "context_budget_tokens", "max_skills"})
    skills = SkillsConfig(
        enabled=bool(sk.get("enabled", False)),
        root=str(sk.get("root", SkillsConfig.root)),
        manifest_path=sk.get("manifest_path"),
        context_budget_tokens=_number("skills", "context_budget_tokens", sk.get("context_budget_tokens", SkillsConfig.context_budget_tokens), integer=True, allow_off=False),  # type: ignore[arg-type]
        max_skills=_number("skills", "max_skills", sk.get("max_skills", SkillsConfig.max_skills), integer=True, allow_off=False),  # type: ignore[arg-type]
    )
    web = _section(data, "web", {"search_url"})
    session = SessionConfig(**{k: s[k] for k in s})
    if session.checkpoint_every < 1:
        raise ConfigError("[session].checkpoint_every: нужно целое >= 1")
    artifacts = ArtifactsConfig(**{k: a[k] for k in a})
    if artifacts.ttl_days < 1:
        raise ConfigError("[artifacts].ttl_days: нужно целое >= 1")

    notify = None
    if "notify" in data:
        n = _section(data, "notify", {"key_file"})
        if "key_file" not in n:
            raise ConfigError("[notify]: нужен key_file")
        notify = NotifyConfig(key_file=n["key_file"])

    heartbeat = HeartbeatConfig()
    if "heartbeat" in data:
        hb = _section(data, "heartbeat", {"interval_s"})
        if "interval_s" in hb:
            interval = hb["interval_s"]
            if interval is None or interval == "off":
                heartbeat = HeartbeatConfig(interval_s=None)
            elif type(interval) not in (int, float) or not 0 < interval <= threading.TIMEOUT_MAX:
                raise ConfigError("[heartbeat].interval_s: нужен положительный конечный интервал в пределах таймера или 'off'")
            else:
                heartbeat = HeartbeatConfig(interval_s=float(interval))

    server = None
    if "server" in data:
        fields = {"owner_id", "server_id", "host", "port", "user", "workspace", "fingerprint", "key_ref", "node_id"}
        raw = dict(_section(data, "server", fields))
        if fields - {"port", "node_id"} - set(raw):
            raise ConfigError("[server]: missing required profile fields")
        node_id = raw.pop("node_id", None)
        try:
            server = ServerProfile(**raw)
            if node_id is not None:  # явное соответствие метки серверному UUID узла; метка сама UUID не становится
                server = server.with_node_id(node_id)
        except ProfileError as exc:
            raise ConfigError(f"[server]: {exc}") from exc

    owner = None
    if "owner" in data:
        o = _section(data, "owner", {"api_base", "password_file", "timeout"})
        if not isinstance(o.get("api_base"), str) or not o["api_base"]:
            raise ConfigError("[owner]: нужен api_base (origin сервера)")
        timeout = o.get("timeout", 15.0)
        if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
            raise ConfigError("[owner].timeout: нужно положительное число")
        owner = OwnerConfig(api_base=o["api_base"], password_file=o.get("password_file"), timeout=float(timeout))

    mem = _section(data, "memory", {"enabled", "db_path", "user_id", "context_chars", "review_interval_hours",
                                     "review_every_n_tasks", "max_facts"})
    memory = MemoryConfig(**mem)
    if not isinstance(memory.enabled, bool):
        raise ConfigError("[memory].enabled: нужно true или false")
    if not isinstance(memory.db_path, str):
        raise ConfigError("[memory].db_path: нужен путь или пустая строка")
    if not isinstance(memory.user_id, str) or not memory.user_id.strip():
        raise ConfigError("[memory].user_id: нужна непустая строка")
    for key in ("context_chars", "review_every_n_tasks", "max_facts"):
        _number("memory", key, getattr(memory, key), integer=True, allow_off=False)
    if memory.context_chars < 200:
        raise ConfigError("[memory].context_chars: нужно не меньше 200")
    interval = _number("memory", "review_interval_hours", memory.review_interval_hours,
                       integer=False, allow_off=False)
    if not isfinite(interval * 3600):
        raise ConfigError("[memory].review_interval_hours: нужен конечный интервал")

    trusted_checks = _section(data, "verification", {"allowlist"}).get("allowlist", {})
    if not isinstance(trusted_checks, dict) or len(trusted_checks) > 20:
        raise ConfigError("[verification].allowlist: expected at most 20 named checks")
    allowlist: dict[str, tuple[str, ...]] = {}
    for check_id, argv in trusted_checks.items():
        if (not isinstance(check_id, str) or not check_id or len(check_id) > 64 or not check_id.isascii()
                or not all(ch.isalnum() or ch in "-_" for ch in check_id)
                or not isinstance(argv, list) or not 1 <= len(argv) <= 32
                or not all(isinstance(a, str) and 0 < len(a) <= 1024 and "\x00" not in a for a in argv)):
            raise ConfigError("[verification].allowlist: invalid check ID or argument vector")
        allowlist[check_id] = tuple(argv)

    # S136-05: предел времени на инструмент — конечное положительное число или "off"; порог остановки — целое в диапазоне.
    tl = _section(data, "tools", {"timeout_s", "max_consecutive_timeouts"})
    tool_timeout = _number("tools", "timeout_s", tl.get("timeout_s", ToolsConfig.timeout_s),
                           integer=False, allow_off=True)
    if tool_timeout is not None and tool_timeout > threading.TIMEOUT_MAX:
        raise ConfigError("[tools].timeout_s: слишком большое число для таймера потоков")
    max_timeouts = tl.get("max_consecutive_timeouts", ToolsConfig.max_consecutive_timeouts)
    low, high = MAX_CONSECUTIVE_TIMEOUTS_RANGE
    if type(max_timeouts) is not int or not low <= max_timeouts <= high:
        raise ConfigError(f"[tools].max_consecutive_timeouts: нужно целое {low}..{high}, получено {max_timeouts!r}")

    # S135-04: auto-commit is opt-in; the message is deterministic unless a template is given.
    g = _section(data, "git", {"auto_commit", "message", "trailer"})
    auto_commit = g.get("auto_commit", GitConfig.auto_commit)
    if auto_commit not in {"off", "per_step", "per_task"}:
        raise ConfigError(f"[git].auto_commit: нужно 'off', 'per_step' или 'per_task', получено {auto_commit!r}")
    commit_message = g.get("message", GitConfig.message)
    if (not isinstance(commit_message, str) or not commit_message.strip()
            or len(commit_message) > 500 or any(ch in commit_message for ch in "\r\n\x00")):
        raise ConfigError("[git].message: нужна непустая однострочная строка (auto или шаблон)")
    if commit_message != "auto" and "{paths}" not in commit_message and "{action}" not in commit_message:
        raise ConfigError("[git].message: шаблон должен содержать {paths} или {action} (или \"auto\")")
    if commit_message != "auto":
        try:
            fields = {name for _, name, _, _ in string.Formatter().parse(commit_message) if name}
        except ValueError:
            raise ConfigError("[git].message: шаблон не разбирается (проверьте фигурные скобки)") from None
        unknown_fields = fields - {"action", "paths", "count"}
        if unknown_fields:
            raise ConfigError(f"[git].message: неизвестные подстановки {', '.join(sorted(unknown_fields))}")
    trailer = g.get("trailer", GitConfig.trailer)
    if not isinstance(trailer, bool):
        raise ConfigError("[git].trailer: нужно true или false")
    git_cfg = GitConfig(auto_commit=auto_commit, message=commit_message, trailer=trailer)

    return Config(
        memory=memory, verification=VerificationConfig(allowlist), tools=ToolsConfig(tool_timeout, max_timeouts),
        git=git_cfg,
        server=server, owner=owner,
        model=model, fallback_model=_optional_model_route(m, "fallback"), mini_model=_optional_model_route(m, "mini"),
        architect_model=_optional_model_route(m, "architect"), editor_model=_optional_model_route(m, "editor"),
        model_wait_window_s=model_wait_window_s,
        jev=jev, limits=limits, subagents=subagents, workspace=WorkspaceConfig(**{k: w[k] for k in w}),
        session=session, artifacts=artifacts, notify=notify, heartbeat=heartbeat,
        context=c, skills=skills, web=WebConfig(**{k: web[k] for k in web}),
        instructions=instructions,
        model_profiles=profiles, approvals=approvals,
        permissions=permissions, network=network, cycle=cycle,
        plan_split=plan_split,
    )


def load(path: str | os.PathLike[str] | None) -> Config:
    if path is None:
        return Config()
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"нет файла конфигурации: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"конфигурация не разобралась: {exc}") from exc
    return parse(data)


def read_secret_file(path: str | os.PathLike[str], *, required_key: str | None = None) -> dict[str, str]:
    """Прочитать файл `KEY=VALUE` с правами 600 (группа и остальные — ничего). Значения не логируются."""
    p = Path(path)
    try:
        mode = stat.S_IMODE(p.stat().st_mode)
    except FileNotFoundError as exc:
        raise ConfigError(f"нет файла с ключами: {p}") from exc
    if mode & 0o077:
        raise ConfigError(f"у файла с ключами {p} права {oct(mode)}: нужны 600")
    model_key = required_key in _MODEL_KEY_ALIASES
    out: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            if required_key is not None:
                raise ConfigError(f"файл модели должен содержать {required_key}=VALUE")
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in out and (key == required_key or key in _MODEL_KEY_ALIASES):
            raise ConfigError(f"повтор ключа {required_key} в файле модели")
        out[key] = value.strip().strip("\"'")
    present = _MODEL_KEY_ALIASES & out.keys()
    if len(present) > 1:
        raise ConfigError("файл модели должен содержать только одну строку с ключом модели (SQWIDIX_API_KEY)")
    if model_key and present:
        assert required_key is not None
        out[required_key] = out[next(iter(present))]
    if required_key is not None and not out.get(required_key):
        raise ConfigError(f"файл модели должен содержать {required_key}=VALUE")
    return out


# H08-S05-04: provider secret references (`env:VAR_NAME` and `!command`) with
# process-memory-only cache (never written to disk or logs; complementary to S134-01).
ENV_SECRET_PREFIX = "env:"
CMD_SECRET_PREFIX = "!"
DEFAULT_SECRET_CMD_TIMEOUT_S = 5.0
MAX_SECRET_CMD_TIMEOUT_S = 60.0
_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def is_env_secret_ref(ref: str | None) -> bool:
    return isinstance(ref, str) and ref.startswith(ENV_SECRET_PREFIX)


def is_cmd_secret_ref(ref: str | None) -> bool:
    return isinstance(ref, str) and ref.startswith(CMD_SECRET_PREFIX)


def parse_env_secret_ref(ref: str) -> str:
    """Validate `env:VAR_NAME` and return only the environment variable name."""
    if not is_env_secret_ref(ref):
        raise ConfigError("ожидалась ссылка вида env:VAR_NAME")
    var_name = ref[len(ENV_SECRET_PREFIX):]
    if not var_name or not _ENV_VAR_NAME.fullmatch(var_name):
        raise ConfigError(f"недопустимое имя переменной окружения в ссылке {ref!r}")
    return var_name


def format_env_secret_ref(var_name: str) -> str:
    """Build a disk-safe `env:VAR_NAME` reference (stores only the name, never the secret)."""
    if not isinstance(var_name, str) or not _ENV_VAR_NAME.fullmatch(var_name):
        raise ConfigError(f"недопустимое имя переменной окружения: {var_name!r}")
    return f"{ENV_SECRET_PREFIX}{var_name}"


def parse_cmd_secret_ref(ref: str) -> tuple[str, ...]:
    """Validate `!command ...` and split into an argv tuple (no shell execution)."""
    if not is_cmd_secret_ref(ref):
        raise ConfigError("ожидалась ссылка вида !command")
    raw = ref[len(CMD_SECRET_PREFIX):].strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ConfigError("недопустимая команда получения секрета")
    try:
        argv = shlex.split(raw)
    except ValueError:
        raise ConfigError("команда получения секрета не разобралась (проверьте кавычки)") from None
    if not argv or not argv[0]:
        raise ConfigError("пустая команда получения секрета")
    return tuple(argv)


def validate_secret_ref(ref: str, *, section: str = "model") -> str:
    """Validate a provider `key_file` reference (`env:VAR_NAME`, `!command`, or file path)."""
    if not isinstance(ref, str) or not ref.strip() or "\x00" in ref:
        raise ConfigError(f"[{section}].key_file: нужен путь к файлу, env:VAR_NAME или !command")
    if is_env_secret_ref(ref):
        parse_env_secret_ref(ref)
        return ref
    if is_cmd_secret_ref(ref):
        parse_cmd_secret_ref(ref)
        return ref
    return ref


class SecretResolverCache:
    """Process-memory-only cache for resolved `!command` secrets (`H08-S05-04`).

    Never persists to disk, never logs secret values, and redacts its own `repr`.
    """

    def __init__(
        self,
        *,
        ttl_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = None if ttl_s is None else max(0.0, float(ttl_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[str, float]] = {}

    def __repr__(self) -> str:
        with self._lock:
            count = len(self._entries)
        return f"<SecretResolverCache entries={count}>"

    def get(self, key: str) -> str | None:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            value, stored_at = item
            if self._ttl_s is not None and (self._clock() - stored_at) >= self._ttl_s:
                self._entries.pop(key, None)
                return None
            return value

    def set(self, key: str, value: str) -> None:
        with self._lock:
            self._entries[key] = (value, self._clock())

    def invalidate(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_SECRET_CACHE = SecretResolverCache()


def clear_secret_cache() -> None:
    """Clear the process-memory secret resolver cache."""
    _SECRET_CACHE.clear()


def resolve_secret_ref(
    ref: str,
    *,
    required_key: str | None = MODEL_KEY,
    environ: Mapping[str, str] | None = None,
    cache: SecretResolverCache | None = None,
    timeout_s: float = DEFAULT_SECRET_CMD_TIMEOUT_S,
    use_cache: bool = True,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Resolve a provider secret from `env:VAR_NAME`, `!command`, or a mode-0600 file (`H08-S05-04`).

    - `env:VAR_NAME`: reads from `environ` (default `os.environ`); only the var name is stored on disk.
    - `!command`: executes argv with `shell=False` and bounded timeout, strips trailing newline(s),
      and stores the result in a process-memory-only cache (never written to disk or logs).
    - file path: delegates to `read_secret_file` (mode-0600 `KEY=VALUE`).
    """
    if not isinstance(ref, str) or not ref.strip():
        raise ConfigError("пустая ссылка на секрет")

    if is_env_secret_ref(ref):
        var_name = parse_env_secret_ref(ref)
        env_map = os.environ if environ is None else environ
        raw_val = env_map.get(var_name)
        if raw_val is None:
            raise ConfigError(f"переменная окружения {var_name} не задана")
        secret = raw_val.rstrip("\r\n").strip()
        if not secret:
            raise ConfigError(f"переменная окружения {var_name} пуста")
        return secret

    if is_cmd_secret_ref(ref):
        argv = parse_cmd_secret_ref(ref)
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not isfinite(timeout_s) or not 0 < timeout_s <= MAX_SECRET_CMD_TIMEOUT_S:
            raise ConfigError(f"некорректный timeout_s для команды секрета: нужен (0, {MAX_SECRET_CMD_TIMEOUT_S}]")
        target_cache = _SECRET_CACHE if cache is None else cache
        cache_key = f"cmd:{'\x1f'.join(argv)}"
        if use_cache:
            cached = target_cache.get(cache_key)
            if cached is not None:
                return cached
        exec_fn = subprocess.run if runner is None else runner
        try:
            proc = exec_fn(
                list(argv),
                shell=False,
                capture_output=True,
                text=True,
                timeout=float(timeout_s),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise ConfigError(f"команда получения секрета превысила таймаут {timeout_s:g}s") from None
        except OSError as exc:
            raise ConfigError(f"не удалось запустить команду получения секрета: {type(exc).__name__}") from None
        if proc.returncode != 0:
            raise ConfigError(f"команда получения секрета завершилась с кодом {proc.returncode}")
        secret = (proc.stdout or "").rstrip("\r\n")
        if not secret:
            raise ConfigError("команда получения секрета вернула пустое значение")
        if use_cache:
            target_cache.set(cache_key, secret)
        return secret

    secrets = read_secret_file(ref, required_key=required_key)
    if required_key is not None:
        return secrets[required_key]
    if not secrets:
        raise ConfigError(f"файл с ключами {ref} не содержит значений")
    return next(iter(secrets.values()))
