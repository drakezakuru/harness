"""Воркер CHI1 мастер-роя (Волна 2, МАСТЕР-РОЙ/06-ПЛАН-ПОСЛЕ-ОТВЕТОВ-v2).

Служба `swarmdeck-roy-worker` живёт на узле, измеряет RAM/CPU/диск, берёт задачу из
общей очереди мастера (`POST /api/roy/claim`), запускает агента только через bash
`deploy/roy`, шлёт heartbeat, следит за прогрессом `agent.log` и `REPORT.md`, завершает
задачу `complete`/`fail`.

Границы (решения владельца 2026-10-19):
- `max_agents` — авто по ресурсам, жёсткий потолок в настройках (обычно 2 на 8 ГБ);
- лимиты на агента (RAM/CPU/диск), резервы и `hard_cap` задаются окружением
  (`WorkerLimits.from_env`, переменные `SWARMDECK_ROY_*`); плотный профиль 1024/512/10
  держит до 10 агентов на 8 ГБ — см. `docs/гайды/ГАЙД-ЛИМИТЫ-ВОРКЕРА-ENV.md`;
- MemoryMax и CPUQuota на агента через transient scope systemd; по умолчанию равны
  лимитам на агента (3072M / 100% одного ядра), явный `SWARMDECK_ROY_MEMORY_MAX` перекрывает;
- жёсткого таймаута нет: watchdog по отсутствию прогресса (15–30 минут), до двух retry (1 и 2 минуты);
- SIGTERM → 90 с → SIGKILL всей группе процессов;
- логи 100 МБ × 3 файла, `.home` и копия кода — 7 дней после завершения;
- квота `.home` 5 ГБ проверяется до запуска.

Модуль намеренно не зависит от ORM и миграций: с мастером он говорит только по HTTP,
поэтому может стоять на любом узле и не требует DSN. Запуск: `python -m
swarmdeck.services.roy_worker` (обёртка — `deploy/roy-worker`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from dontdo.guards.secrets import redact_text
from swarmdeck.runtime.dense import (
    DEFAULT_LIGHT_KIND,
    DEFAULT_MODEL_CONCURRENCY,
    DEFAULT_TASK_TIMEOUT_SEC,
    RUNTIME_IN_PROCESS,
    RUNTIME_PROCESS,
    DenseError,
    InProcessExecutor,
    LightResult,
    LightSpec,
)
from swarmdeck.services import heartbeat, roy_budget_client, roy_overlay, roy_runtime
from swarmdeck.services.roy_scope_reaper import (
    JOURNAL_NAME as SCOPE_JOURNAL_NAME,
)
from swarmdeck.services.roy_scope_reaper import (
    ScopeController,
    ScopeJournal,
    reap_orphan_scopes,
    scope_unit,
)

log = logging.getLogger("swarmdeck.roy_worker")

SCHEMA_VERSION = "0.1"
DEFAULT_POLL_SEC = 10.0
DEFAULT_HEARTBEAT_SEC = 30.0
DEFAULT_STALE_SEC = 1800.0
DEFAULT_RETENTION_DAYS = 7
DEFAULT_HOME_QUOTA_BYTES = 5 * 1024**3
DEFAULT_LOG_MAX_BYTES = 100 * 1024**2
DEFAULT_LOG_BACKUPS = 3
DEFAULT_STOP_GRACE_SEC = 90.0
SCOPE_REAP_SEC = 60.0
HEARTBEAT_FAILURE_LIMIT = 3
DEFAULT_MEMORY_MAX = "3072M"
DEFAULT_CPU_QUOTA = "100%"
# Запасная модель на случай, когда реестра моделей нет (`/etc/swarmdeck/models.json`).
# Рабочая модель по умолчанию живёт в реестре и меняется командой `roy-models use`.
DEFAULT_MODEL = "own/gpt-6.1-sol"
MODELS_FILE_ENV = "ROY_MODELS_FILE"
MODELS_FILE = "/etc/swarmdeck/models.json"


def registry_default_model(environ: Mapping[str, str] | None = None) -> str | None:
    """Модель по умолчанию из реестра; нет файла или он битый — `None` (решает запасная)."""
    env = os.environ if environ is None else environ
    path = env.get(MODELS_FILE_ENV, "").strip() or MODELS_FILE
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8")).get("default")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]*/\S+", value) else None
# Решение владельца 2026-10-20: всем ролям `high`. Мастер присылает вариант с задачей;
# это значение — резерв, когда задача пришла без поля (старый мастер).
DEFAULT_REASONING = "high"
REASONING_CHOICES = ("minimal", "medium", "high", "max")
PID_FILE_WAIT_SEC = 20.0
PID_FILE_GRACE_SEC = 5.0  # короткая проверка «агент всё же стартовал» перед fallback без cgroups
FINISH_MARKER = ".roy-finished"
JOB_MANIFEST = ".roy-job.json"
STEER_FILE = "steer.jsonl"
JOB_DIR = ".roy-jobs"
_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SLUG = re.compile(r"[^a-z0-9]+")
_TERMINAL = ("done", "failed", "cancelled", "canceled", "stopped")
_REPORT_HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$", re.MULTILINE)
_PLACEHOLDER_LINE = re.compile(
    r"^(?:[-*+]\s*)?(?:(?:\.{2,}|…+).*|todo\b.*|tbd\b.*|\(?заполн[а-я]*.*\)?|нет данных|n/?a|—|-)$",
    re.IGNORECASE,
)
_REQUIRED_REPORT_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Что сделано (по пунктам задания)", ("что сделано",)),
    ("Полный список созданных и изменённых файлов", ("файл",)),
    ("Точки подключения дословно", ("точки подключения",)),
    ("Нужные миграции", ("миграци",)),
    ("Команды проверки и их итог", ("проверк",)),
    ("Что не вышло и почему", ("не вышло", "не удалось")),
)
REPORT_SKELETON_MIN_BYTES = 700
REPORT_SKELETON_MAX_BYTES = 1100


class WorkerError(Exception):
    """Ошибка конфигурации или запуска воркера; сообщение не содержит секретов."""


class RoyApiError(Exception):
    """Мастер ответил ошибкой; `status` и `code` — без тела с секретами."""

    def __init__(self, status: int, code: str | None = None) -> None:
        self.status = status
        self.code = code
        super().__init__(f"мастер вернул {status}" + (f" ({code})" if code else ""))


@dataclass(frozen=True)
class WorkerLimits:
    ram_per_agent_mb: int = 3072
    ram_reserve_mb: int = 1024
    cpu_per_agent: float = 1.0
    cpu_reserve: float = 1.0
    disk_per_agent_gb: float = 5.0
    disk_reserve_gb: float = 20.0
    load_headroom: float = 1.0
    hard_cap: int = 6
    min_agents: int = 1
    home_quota_bytes: int = DEFAULT_HOME_QUOTA_BYTES
    log_max_bytes: int = DEFAULT_LOG_MAX_BYTES
    log_backups: int = DEFAULT_LOG_BACKUPS
    stop_grace_sec: float = DEFAULT_STOP_GRACE_SEC

    def __post_init__(self) -> None:
        if self.ram_per_agent_mb < 256 or self.ram_reserve_mb < 0:
            raise WorkerError("лимиты RAM: ram_per_agent_mb >= 256, reserve >= 0")
        if self.cpu_per_agent <= 0 or self.cpu_reserve < 0:
            raise WorkerError("лимиты CPU: cpu_per_agent > 0, cpu_reserve >= 0")
        if self.disk_per_agent_gb <= 0 or self.disk_reserve_gb < 0:
            raise WorkerError("лимиты диска: disk_per_agent_gb > 0, reserve >= 0")
        if not 1 <= self.hard_cap <= 64 or not 1 <= self.min_agents <= self.hard_cap:
            raise WorkerError("hard_cap/min_agents: 1 <= min_agents <= hard_cap <= 64")
        if self.load_headroom <= 0:
            raise WorkerError("load_headroom > 0")
        if self.stop_grace_sec < 5:
            raise WorkerError("stop_grace_sec >= 5")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> WorkerLimits:
        """Лимиты из окружения: канон `SWARMDECK_ROY_*`, алиас `ROY_*`; пустое значение — дефолт.

        Невалидное значение (не число, не целое там, где нужно целое, вне диапазона) —
        `WorkerError` с именем переменной, а не молчаливый дефолт. Диапазоны проверяет
        `__post_init__`. Профили и риски плотного режима — `docs/гайды/ГАЙД-ЛИМИТЫ-ВОРКЕРА-ENV.md`.
        """
        env = os.environ if env is None else env

        def raw(name: str) -> str:
            value = env.get(name)
            if value is None:
                value = env.get(name.removeprefix("SWARMDECK_"), "")
            return value.strip()

        def number(name: str, default: float) -> float:
            text = raw(name)
            if not text:
                return default
            try:
                value = float(text)
            except ValueError:
                raise WorkerError(f"{name}: не число") from None
            if not math.isfinite(value):
                raise WorkerError(f"{name}: не число")
            return value

        def integer(name: str, default: int) -> int:
            value = number(name, float(default))
            if value != int(value):
                raise WorkerError(f"{name}: нужно целое")
            return int(value)

        return cls(
            ram_per_agent_mb=integer("SWARMDECK_ROY_RAM_PER_AGENT_MB", cls.ram_per_agent_mb),
            ram_reserve_mb=integer("SWARMDECK_ROY_RAM_RESERVE_MB", cls.ram_reserve_mb),
            cpu_per_agent=number("SWARMDECK_ROY_CPU_PER_AGENT", cls.cpu_per_agent),
            cpu_reserve=number("SWARMDECK_ROY_CPU_RESERVE", cls.cpu_reserve),
            disk_per_agent_gb=number("SWARMDECK_ROY_DISK_PER_AGENT_GB", cls.disk_per_agent_gb),
            disk_reserve_gb=number("SWARMDECK_ROY_DISK_RESERVE_GB", cls.disk_reserve_gb),
            load_headroom=number("SWARMDECK_ROY_LOAD_HEADROOM", cls.load_headroom),
            hard_cap=integer("SWARMDECK_ROY_HARD_CAP", cls.hard_cap),
            min_agents=integer("SWARMDECK_ROY_MIN_AGENTS", cls.min_agents),
        )


@dataclass(frozen=True)
class ResourceSnapshot:
    ram_total_mb: int
    ram_free_mb: int
    load1: float
    cpu_count: int
    disk_free_gb: float

    def claim_fields(self) -> dict[str, Any]:
        return {
            "ram_total_mb": self.ram_total_mb,
            "ram_free_mb": self.ram_free_mb,
            "free_ram_mb": self.ram_free_mb,
            "load1": round(self.load1, 3),
            "disk_free_gb": round(self.disk_free_gb, 3),
        }


@dataclass(frozen=True)
class Gate:
    ok: bool
    reason: str
    max_agents: int
    running: int
    free_slots: int

    def claim_fields(self) -> dict[str, Any]:
        return {
            "agents_running": self.running,
            "agents_max": self.max_agents,
        }


@dataclass(frozen=True)
class WorkerConfig:
    api_base: str
    node_name: str
    node_id: str | None
    token_file: str | None
    zones: tuple[str, ...]
    work_root: str
    base_dir: str
    dirprefix: str
    roy_bin: str
    shell: str = "/bin/bash"
    model_default: str = ""  # пусто — берётся реестр; заданное SWARMDECK_ROY_MODEL перекрывает реестр
    reasoning_default: str = DEFAULT_REASONING
    roy_timeout: str = "0"
    poll_sec: float = DEFAULT_POLL_SEC
    heartbeat_sec: float = DEFAULT_HEARTBEAT_SEC
    stale_sec: float = DEFAULT_STALE_SEC
    retention_days: int = DEFAULT_RETENTION_DAYS
    configured_max_agents: int = 0
    use_cgroups: bool = True
    cgroup_user: bool = False
    memory_max: str = DEFAULT_MEMORY_MAX
    cpu_quota: str = DEFAULT_CPU_QUOTA
    api_timeout_sec: float = 15.0
    capabilities: tuple[str, ...] = ()
    # Плотный режим (L8-DENSE): ёмкость лёгких слотов узла (0 — выключен), лимит
    # одновременных вызовов модели и таймаут одной лёгкой задачи. Лёгкие задачи
    # выполняются in-process и не занимают тяжёлые слоты (configured_max_agents).
    light_slots: int = 0
    light_model_concurrency: int = DEFAULT_MODEL_CONCURRENCY
    light_task_timeout_sec: float = DEFAULT_TASK_TIMEOUT_SEC
    # Overlay-каталоги (L8-ROY-OVERLAY): монтировать общую базу поверх каталога агента.
    overlay: bool = False
    overlay_root: str = ""
    require_cgroups: bool = False
    limits: WorkerLimits | None = None

    def __post_init__(self) -> None:
        if not self.api_base.startswith(("http://", "https://")):
            raise WorkerError("SWARMDECK_ROY_API_BASE: нужен http(s)")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.node_name):
            raise WorkerError("SWARMDECK_ROY_NODE_NAME: латиница/цифры, _ и -, до 64")
        if not self.zones or any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", z) for z in self.zones):
            raise WorkerError("SWARMDECK_ROY_ZONES: зоны через запятую, латиница/цифры")
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", cap) for cap in self.capabilities):
            raise WorkerError("SWARMDECK_ROY_CAPABILITIES: возможности через запятую, латиница/цифры")
        for value in (self.work_root, self.base_dir, self.dirprefix, self.roy_bin):
            if not value.startswith("/"):
                raise WorkerError("пути воркера должны быть абсолютными")
        if self.overlay_root and not self.overlay_root.startswith("/"):
            raise WorkerError("SWARMDECK_ROY_OVERLAY_ROOT: путь должен быть абсолютным")
        if not self.dirprefix.startswith(self.work_root.rstrip("/") + "/"):
            raise WorkerError("SWARMDECK_ROY_DIRPREFIX должен лежать внутри SWARMDECK_ROY_WORK_ROOT")
        if self.poll_sec < 1 or self.heartbeat_sec < 5:
            raise WorkerError("poll_sec >= 1, heartbeat_sec >= 5")
        if self.stale_sec < 60:
            raise WorkerError("stale_sec >= 60")
        if not 0 <= self.retention_days <= 365:
            raise WorkerError("retention_days: 0..365")
        if self.configured_max_agents < 0 or self.configured_max_agents > 64:
            raise WorkerError("configured_max_agents: 0..64 (0 — авто)")
        if self.reasoning_default not in REASONING_CHOICES:
            raise WorkerError("SWARMDECK_ROY_REASONING: minimal|medium|high|max")
        if not 0 <= self.light_slots <= 1024:
            raise WorkerError("SWARMDECK_ROY_LIGHT_SLOTS: 0..1024 (0 — выключен)")
        if self.light_model_concurrency < 1:
            raise WorkerError("SWARMDECK_ROY_LIGHT_MODEL_CONCURRENCY: >= 1")
        if self.light_task_timeout_sec <= 0:
            raise WorkerError("SWARMDECK_ROY_LIGHT_TASK_TIMEOUT_SEC: > 0")
        if self.require_cgroups:
            if not self.use_cgroups:
                raise WorkerError("SWARMDECK_ROY_REQUIRE_CGROUPS требует SWARMDECK_ROY_CGROUPS=1")
            self.memory_ceiling_mb()
            self.cpu_ceiling()

    def memory_ceiling_mb(self) -> int | None:
        if not self.require_cgroups:
            return None
        if not re.fullmatch(r"[1-9][0-9]{0,8}M", self.memory_max):
            raise WorkerError("SWARMDECK_ROY_MEMORY_MAX: нужен положительный целый лимит в MiB (например 704M)")
        return int(self.memory_max[:-1])

    def cpu_ceiling(self) -> float | None:
        if not self.require_cgroups:
            return None
        if not re.fullmatch(r"[1-9][0-9]{0,8}%", self.cpu_quota):
            raise WorkerError("SWARMDECK_ROY_CPU_QUOTA: нужен положительный целый процент (например 25%)")
        return int(self.cpu_quota[:-1]) / 100

    def effective_default_model(self) -> str:
        return self.model_default or registry_default_model() or DEFAULT_MODEL

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        require_token: bool = True,
    ) -> WorkerConfig:
        env = os.environ if env is None else env

        def text(name: str, default: str = "") -> str:
            return env.get(name, "").strip() or default

        def number(name: str, default: float) -> float:
            raw = text(name)
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError:
                raise WorkerError(f"{name}: не число") from None
            if not math.isfinite(value):
                raise WorkerError(f"{name}: не число")
            return value

        def integer(name: str, default: int) -> int:
            value = number(name, float(default))
            if value != int(value):
                raise WorkerError(f"{name}: нужно целое")
            return int(value)

        limits = WorkerLimits.from_env(env)
        def flag(name: str, default: bool) -> bool:
            value = text(name, str(int(default))).lower()
            if value not in ("0", "false", "no", "1", "true", "yes"):
                raise WorkerError(f"{name}: ожидается 0 или 1")
            return value in ("1", "true", "yes")

        token_file = text("SWARMDECK_ROY_NODE_TOKEN_FILE") or None
        if require_token and token_file is None:
            raise WorkerError("SWARMDECK_ROY_NODE_TOKEN_FILE: не задан")
        zones = tuple(part.strip() for part in text("SWARMDECK_ROY_ZONES", "swarmdeck").split(",") if part.strip())
        capabilities = tuple(
            part.strip()
            for part in text("SWARMDECK_ROY_CAPABILITIES", "").split(",")
            if part.strip()
        )
        return cls(
            api_base=text("SWARMDECK_ROY_API_BASE", "http://127.0.0.1:8000"),
            node_name=text("SWARMDECK_ROY_NODE_NAME", "chi1"),
            node_id=text("SWARMDECK_ROY_NODE_ID") or None,
            token_file=token_file,
            zones=zones,
            work_root=text("SWARMDECK_ROY_WORK_ROOT", "/srv/work"),
            base_dir=text("SWARMDECK_ROY_BASE", "/srv/work/roy-base"),
            dirprefix=text("SWARMDECK_ROY_DIRPREFIX", "/srv/work/roy-"),
            roy_bin=text("SWARMDECK_ROY_BIN", "/usr/local/bin/roy"),
            model_default=text("SWARMDECK_ROY_MODEL"),
            reasoning_default=text("SWARMDECK_ROY_REASONING", DEFAULT_REASONING),
            roy_timeout=text("SWARMDECK_ROY_TIMEOUT", "0"),
            poll_sec=number("SWARMDECK_ROY_POLL_SEC", DEFAULT_POLL_SEC),
            heartbeat_sec=number("SWARMDECK_ROY_HEARTBEAT_SEC", DEFAULT_HEARTBEAT_SEC),
            stale_sec=number("SWARMDECK_ROY_STALE_SEC", DEFAULT_STALE_SEC),
            retention_days=integer("SWARMDECK_ROY_RETENTION_DAYS", DEFAULT_RETENTION_DAYS),
            configured_max_agents=integer("SWARMDECK_ROY_MAX_AGENTS", 0),
            use_cgroups=flag("SWARMDECK_ROY_CGROUPS", True),
            cgroup_user=flag("SWARMDECK_ROY_CGROUP_USER", False),
            memory_max=text("SWARMDECK_ROY_MEMORY_MAX") or f"{limits.ram_per_agent_mb}M",
            cpu_quota=text("SWARMDECK_ROY_CPU_QUOTA") or _cpu_quota(limits.cpu_per_agent),
            api_timeout_sec=number("SWARMDECK_ROY_API_TIMEOUT_SEC", 15.0),
            capabilities=capabilities,
            light_slots=integer("SWARMDECK_ROY_LIGHT_SLOTS", 0),
            light_model_concurrency=integer(
                "SWARMDECK_ROY_LIGHT_MODEL_CONCURRENCY", DEFAULT_MODEL_CONCURRENCY
            ),
            light_task_timeout_sec=number(
                "SWARMDECK_ROY_LIGHT_TASK_TIMEOUT_SEC", DEFAULT_TASK_TIMEOUT_SEC
            ),
            overlay=roy_overlay.enabled(env),
            overlay_root=text("SWARMDECK_ROY_OVERLAY_ROOT") or text("ROY_OVERLAY_ROOT"),
            require_cgroups=flag("SWARMDECK_ROY_REQUIRE_CGROUPS", False),
            limits=limits,
        )


def overlay_layer_root(config: WorkerConfig) -> Path:
    """Корень слоёв overlay: явный конфиг, иначе `<work_root>/.roy-overlays`."""
    if config.overlay_root:
        return Path(config.overlay_root)
    return roy_overlay.layer_root_for(config.work_root)


def _cpu_quota(cores: float) -> str:
    percent = cores * 100
    if not math.isfinite(percent):
        raise WorkerError("SWARMDECK_ROY_CPU_PER_AGENT: слишком большое значение для CPUQuota")
    return f"{max(1, round(percent))}%"


def parse_meminfo(text: str) -> tuple[int, int]:
    values: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        if not rest:
            continue
        parts = rest.split()
        if not parts or not parts[0].isdigit():
            continue
        values[name.strip()] = int(parts[0]) // 1024
    try:
        total = values["MemTotal"]
        free = values.get("MemAvailable", values.get("MemFree", 0))
    except KeyError:
        raise WorkerError("в /proc/meminfo нет MemTotal") from None
    if total <= 0 or free < 0:
        raise WorkerError("/proc/meminfo: некорректные значения")
    return total, min(free, total)


def measure_resources(workdir: str = "/", *, proc_root: str = "/proc") -> ResourceSnapshot:
    try:
        meminfo = Path(proc_root, "meminfo").read_text(encoding="ascii")
    except OSError:
        raise WorkerError("/proc/meminfo недоступен") from None
    total, free = parse_meminfo(meminfo)
    try:
        load1 = float(os.getloadavg()[0])
    except (OSError, AttributeError):
        load1 = 0.0
    try:
        usage = shutil.disk_usage(workdir)
    except OSError:
        try:
            usage = shutil.disk_usage("/")
        except OSError:
            raise WorkerError("диск недоступен для измерения") from None
    return ResourceSnapshot(
        ram_total_mb=total,
        ram_free_mb=free,
        load1=max(0.0, load1),
        cpu_count=max(1, os.cpu_count() or 1),
        disk_free_gb=round(usage.free / 1024**3, 3),
    )


def auto_max_agents(
    snapshot: ResourceSnapshot, limits: WorkerLimits, *, memory_ceiling_mb: int | None = None,
    cpu_ceiling: float | None = None,
) -> int:
    per_agent = limits.ram_per_agent_mb if memory_ceiling_mb is None else memory_ceiling_mb
    by_ram = max(0, snapshot.ram_total_mb - limits.ram_reserve_mb) // per_agent
    by_cpu = max(0.0, snapshot.cpu_count - limits.cpu_reserve) / max(limits.cpu_per_agent, cpu_ceiling or 0)
    by_disk = max(0.0, snapshot.disk_free_gb - limits.disk_reserve_gb) / limits.disk_per_agent_gb
    capacity = int(min(limits.hard_cap, by_ram, by_cpu, by_disk))
    return max(limits.min_agents, capacity) if memory_ceiling_mb is None else capacity


def _requirement(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, number)


def job_requirements(job: Mapping[str, Any]) -> dict[str, int]:
    raw = job.get("requires")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, int] = {}
    if "ram_mb" in raw:
        result["ram_mb"] = _requirement(raw.get("ram_mb"))
    elif "ram" in raw:
        result["ram_mb"] = _requirement(raw.get("ram"))
    if "cpu_millicores" in raw:
        result["cpu_millicores"] = _requirement(raw.get("cpu_millicores"))
    elif "cpu" in raw:
        result["cpu_millicores"] = _requirement(raw.get("cpu"))
    if "disk_gb" in raw:
        result["disk_gb"] = _requirement(raw.get("disk_gb"))
    return result


def requirement_reason(
    snapshot: ResourceSnapshot, limits: WorkerLimits, job: Mapping[str, Any], *,
    memory_ceiling_mb: int | None = None,
    cpu_ceiling: float | None = None,
) -> str | None:
    need = job_requirements(job)
    ram = need.get("ram_mb", 0)
    if ram and (
        (memory_ceiling_mb is not None and ram > memory_ceiling_mb)
        or snapshot.ram_free_mb < ram + limits.ram_reserve_mb
    ):
        return "requires_ram"
    cpu = need.get("cpu_millicores", 0)
    if cpu and (
        (cpu_ceiling is not None and cpu > round(cpu_ceiling * 1000))
        or snapshot.cpu_count * 1000 - snapshot.load1 * 1000 < cpu
    ):
        return "requires_cpu"
    disk = need.get("disk_gb", 0)
    if disk and snapshot.disk_free_gb < disk + limits.disk_reserve_gb:
        return "requires_disk"
    return None


def resource_gate(
    snapshot: ResourceSnapshot,
    running: int,
    limits: WorkerLimits,
    *,
    configured_max: int = 0,
    job: Mapping[str, Any] | None = None,
    memory_ceiling_mb: int | None = None,
    cpu_ceiling: float | None = None,
) -> Gate:
    if memory_ceiling_mb is None and configured_max > 0:
        max_agents = min(limits.hard_cap, configured_max)
    else:
        max_agents = auto_max_agents(
            snapshot, limits, memory_ceiling_mb=memory_ceiling_mb, cpu_ceiling=cpu_ceiling,
        )
        if configured_max > 0:
            max_agents = min(configured_max, max_agents)
    running = max(0, running)
    free_slots = max(0, max_agents - running)

    def gate(ok: bool, reason: str) -> Gate:
        return Gate(ok=ok, reason=reason, max_agents=max_agents, running=running, free_slots=free_slots)

    if max_agents == 0:
        return gate(False, "insufficient_capacity")
    if free_slots == 0:
        return gate(False, "slots_full")
    if snapshot.ram_free_mb < max(limits.ram_per_agent_mb, memory_ceiling_mb or 0) + limits.ram_reserve_mb:
        return gate(False, "low_ram")
    if snapshot.disk_free_gb < limits.disk_per_agent_gb + limits.disk_reserve_gb:
        return gate(False, "low_disk")
    if snapshot.load1 > snapshot.cpu_count * limits.load_headroom:
        return gate(False, "high_load")
    if job is not None:
        reason = requirement_reason(
            snapshot, limits, job, memory_ceiling_mb=memory_ceiling_mb, cpu_ceiling=cpu_ceiling,
        )
        if reason is not None:
            return gate(False, reason)
    return gate(True, "ok")


def slug(value: str) -> str:
    lowered = _SLUG.sub("-", str(value).lower()).strip("-")
    return lowered[:48].strip("-") or "job"


def agent_name(job_id: str, title: str = "", zone: str = "") -> str:
    if not _JOB_ID.fullmatch(job_id):
        raise WorkerError("job_id: только латиница/цифры, _ и -, до 64")
    suffix = job_id[:8]
    stem = slug(title or zone or "job")
    return f"{stem}-{suffix}"[:63].strip("-")


def report_footer() -> str:
    return (
        "\n\nОБЯЗАТЕЛЬНО В КОНЦЕ РАБОТЫ: создай REPORT.md в корне своей папки. "
        "В нём — что сделано, полный список файлов, миграции, команды проверок с итогом "
        "passed/failed и что не вышло. Без REPORT.md задача считается невыполненной.\n"
    )


def _report_sections(report: str) -> list[tuple[str, str]]:
    matches = list(_REPORT_HEADING.finditer(report))
    sections: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        level = len(match.group(1))
        end = len(report)
        for following in matches[index + 1:]:
            if len(following.group(1)) <= level:
                end = following.start()
                break
        sections.append((match.group(2).lower(), report[match.end():end].strip()))
    return sections


def _placeholder_only(body: str) -> bool:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    content = [line for line in lines if not line.startswith("#")]
    if not lines:
        return True
    if not content:
        return False  # раздел из одних подзаголовков — не пустой (как в integrator_queue)
    return all(_PLACEHOLDER_LINE.fullmatch(line) for line in content)


def _sections_without_content(report: str) -> list[str]:
    sections = _report_sections(report)
    missing: list[str] = []
    for title, keys in _REQUIRED_REPORT_SECTIONS:
        bodies = [body for heading, body in sections if any(key in heading for key in keys)]
        if not bodies or all(_placeholder_only(body) for body in bodies):
            missing.append(title)
    return missing


def report_contract_gaps(report: str) -> list[str]:
    """Недостатки отчёта: контракт `integrator_queue` плюс защита от отчёта-скелета."""
    from swarmdeck.services.integrator_queue import validate_report_contract

    gaps = validate_report_contract(report)
    if gaps:
        return gaps
    missing = _sections_without_content(report)
    if not missing:
        return []
    size = len(report.encode("utf-8"))
    where = (
        f" {size} Б"
        if REPORT_SKELETON_MIN_BYTES <= size <= REPORT_SKELETON_MAX_BYTES
        else ""
    )
    return ["отчёт-скелет" + where + ": разделы без содержания: " + "; ".join(missing)]


def read_report_contract(path: Path) -> tuple[str | None, list[str]]:
    """Читает REPORT.md и возвращает (текст, недостатки); при ошибке чтения текст None."""
    try:
        report = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, ["REPORT.md не читается"]
    return report, report_contract_gaps(report)


def write_prompt(path: Path, prompt: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = prompt if "REPORT.md" in prompt else prompt.rstrip() + report_footer()
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def prompt_path(config: WorkerConfig, job_id: str) -> Path:
    if not _JOB_ID.fullmatch(job_id):
        raise WorkerError("job_id: недопустимые символы")
    return Path(config.work_root) / JOB_DIR / f"{job_id}.prompt"


def continuation_prompt(original: str) -> str:
    return (
        "ПРОДОЛЖИ С МЕСТА. Предыдущий запуск не показывал прогресса и был остановлен. "
        "Не начинай с нуля: проверь уже сделанное и доведи задачу до REPORT.md.\n\n" + original
    )


def job_manifest_path(directory: Path) -> Path:
    return Path(directory) / JOB_MANIFEST


def write_job_manifest(job: ActiveJob) -> Path:
    """Манифест задачи рядом с pid: по нему worker после рестарта подхватывает живого агента.

    Каталог агента к этому моменту уже создан `roy` (`cp -a` базы делает только он),
    поэтому манифест пишется уже после запуска и не мешает созданию копии.
    """
    path = job_manifest_path(job.agent_dir)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "job_id": job.job_id,
        "title": job.title,
        "zone": job.zone,
        "model": job.model,
        "reasoning": job.reasoning,
        "role": job.role,
        "prompt": job.original_prompt,
        "agent_name": job.agent_name,
        "lease_epoch": job.lease_epoch,
        "pid": job.pid,
        "started_at": job.started_at,
        "restarts": job.restarts,
        "cgroup": job.cgroup,
        "workspace": job.workspace,
        "runtime": job.runtime,
        "light_kind": job.light_kind,
    }
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def read_job_manifest(directory: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(job_manifest_path(directory).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("job_id") else None


def remove_job_manifest(directory: Path) -> None:
    try:
        job_manifest_path(directory).unlink()
    except OSError:
        pass


def write_steer(directory: Path, text: str, *, job_id: str = "", at: float | None = None) -> Path:
    """Дописать указание владельца в `steer.jsonl` каталога агента.

    Формат — JSONL (одна запись на строку), права 600. Launcher/агент читает файл
    между шагами; существующий `task_overrides` при этом не меняется.
    """
    text = text.strip()
    if not text:
        raise WorkerError("steer: пустой текст")
    path = Path(directory) / STEER_FILE
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    entry = {
        "at": datetime.fromtimestamp(time.time() if at is None else at, tz=UTC).isoformat(),
        "job_id": job_id,
        "kind": "steer",
        "text": text,
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.chmod(path, 0o600)
    return path


def read_steers(directory: Path) -> list[dict[str, Any]]:
    """Прочитать накопленные steer-записи (для launcher/агента между шагами)."""
    items: list[dict[str, Any]] = []
    try:
        lines = (Path(directory) / STEER_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return items
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("text"):
            items.append(entry)
    return items


def build_launch_argv(
    config: WorkerConfig,
    name: str,
    prompt_file: Path,
    model: str | None = None,
    *,
    use_cgroups: bool | None = None,
    user_scope: bool | None = None,
) -> list[str]:
    cgroups = config.use_cgroups if use_cgroups is None else use_cgroups
    user = config.cgroup_user if user_scope is None else user_scope
    command = [config.shell, config.roy_bin, "launch", name, str(prompt_file)]
    if model:
        command.append(model)
    if not cgroups:
        return command
    unit = f"roy-{name}"[:120]
    prefix = ["systemd-run"]
    if user:
        prefix.append("--user")
    # --scope несовместим с --no-block; roy launch сам уводит агента в фон.
    return [
        *prefix,
        "--scope",
        "--collect",
        "--quiet",
        f"--unit={unit}",
        "-p",
        f"MemoryMax={config.memory_max}",
        "-p",
        "MemorySwapMax=0",
        "-p",
        f"CPUQuota={config.cpu_quota}",
        "--",
        *command,
    ]


def pid_alive(pid: int | None, *, proc_root: str = "/proc") -> bool:
    if pid is None or pid <= 1:
        return False
    try:
        stat = Path(proc_root, str(pid), "stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    parts = stat.rsplit(")", 1)
    return len(parts) == 2 and parts[1].strip()[:1] not in ("Z", "X")


def pid_workdir(pid: int | None, *, proc_root: str = "/proc") -> str | None:
    if pid is None or pid <= 1:
        return None
    try:
        return os.readlink(Path(proc_root, str(pid), "cwd"))
    except OSError:
        return None


def pid_matches(pid: int | None, directory: str | Path, *, proc_root: str = "/proc") -> bool:
    current = pid_workdir(pid, proc_root=proc_root)
    if current is None:
        return False
    try:
        return os.path.realpath(current) == os.path.realpath(directory)
    except OSError:
        return False


def find_agent_pid(directory: str | Path, *, proc_root: str = "/proc") -> int | None:
    """Живой процесс агента по рабочему каталогу — когда `roy` не успел записать pid-файл.

    `roy launch` пишет `roy.pid` в самом конце; если он падает после старта opencode,
    pid-файла нет, а агент жив. Ищем процесс, чей cwd — каталог этого агента.
    """
    target = os.path.realpath(directory)
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return None
    best: int | None = None
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if not pid_alive(pid, proc_root=proc_root):
            continue
        if pid_workdir(pid, proc_root=proc_root) == target:
            best = pid if best is None else min(best, pid)
    return best


def wait_for_pid(
    path: Path,
    *,
    timeout_sec: float = PID_FILE_WAIT_SEC,
    directory: str | Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
    proc_root: str = "/proc",
    monotonic: Callable[[], float] = time.monotonic,
) -> int | None:
    deadline = monotonic() + timeout_sec
    while monotonic() < deadline:
        try:
            raw = Path(path).read_text(encoding="ascii").strip()
            pid = int(raw)
        except (OSError, ValueError):
            pid = None
        if pid is not None and pid_alive(pid, proc_root=proc_root):
            if directory is None or pid_matches(pid, directory, proc_root=proc_root):
                return pid
        sleep(0.1)
    return None


def file_signature(path: Path) -> tuple[int, float] | None:
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime


def rotate_log(
    path: Path,
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backups: int = DEFAULT_LOG_BACKUPS,
) -> bool:
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size < max_bytes or backups < 1:
        return False
    for index in range(backups - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        target = path.with_name(f"{path.name}.{index + 1}")
        if source.exists():
            os.replace(source, target)
    if backups >= 1:
        shutil.copyfile(path, path.with_name(f"{path.name}.1"))
    with path.open("r+b") as fh:
        fh.truncate(0)
    return True


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop_process_group(
    pid: int,
    *,
    timeout_sec: float = DEFAULT_STOP_GRACE_SEC,
    kill: Callable[[int, int], None] = os.killpg,
    group_alive: Callable[[int], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    getpgid: Callable[[int], int] = os.getpgid,
) -> str:
    if pid <= 1:
        raise WorkerError("отказ останавливать pid <= 1")
    try:
        pgid = getpgid(pid)
    except ProcessLookupError:
        return "already_gone"
    if pgid <= 1:
        raise WorkerError("отказ останавливать группу pid <= 1")
    try:
        kill(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return "already_gone"
    check_group = group_alive if group_alive is not None else _group_alive
    deadline = monotonic() + timeout_sec
    while monotonic() < deadline:
        if not check_group(pgid):
            return "terminated"
        sleep(0.2)
    try:
        kill(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return "already_gone"
    return "killed"


def watchdog_action(
    *,
    now: float,
    last_progress_at: float,
    stale_sec: float,
    restarts: int,
    max_restarts: int = 1,
    process_alive: bool = True,
    report_exists: bool = False,
    process_ok: bool = True,
) -> str:
    if report_exists and not process_alive:
        return "done"
    if not process_alive:
        return "finished_without_report" if process_ok else "lost"
    if now - last_progress_at < stale_sec:
        return "ok"
    return "restart" if restarts < max_restarts else "fail"


def mark_finished(directory: Path, *, at: float | None = None) -> None:
    stamp = datetime.fromtimestamp(time.time() if at is None else at, tz=UTC).isoformat()
    try:
        Path(directory, FINISH_MARKER).write_text(stamp + "\n", encoding="utf-8")
    except OSError:
        log.warning("не удалось записать маркер завершения в %s", directory)


def finished_at(directory: Path) -> float | None:
    marker = Path(directory, FINISH_MARKER)
    try:
        raw = marker.read_text(encoding="utf-8").strip()
        return datetime.fromisoformat(raw).timestamp()
    except (OSError, ValueError):
        return None


def stop_orphans(
    *,
    work_root: str,
    dirprefix: str,
    base_dir: str,
    stopper: Callable[[int], str] = stop_process_group,
    alive: Callable[[int], bool] = pid_alive,
    matches: Callable[[int, str | Path], bool] = pid_matches,
    proc_root: str = "/proc",
    discard: Callable[[Path], bool] | None = None,
    layer_root: str | None = None,
) -> list[str]:
    """Остановить агентов, переживших падение воркера: тот же pid+каталог, иначе — не трогаем.

    Scope systemd не является частью cgroup службы воркера, поэтому после её падения агент
    может остаться жить. На старте воркер гасит только свои каталоги (`dirprefix`) и только
    если pid из `roy.pid` действительно работает в этом каталоге; чужие процессы не трогаются.
    Остановленный сирота в overlay-каталоге убирается вместе со слоем (L8).
    """
    root = Path(work_root)
    prefix = Path(dirprefix).name
    base_name = Path(base_dir).name
    layers = Path(layer_root) if layer_root else roy_overlay.layer_root_for(root)
    discard_overlay = discard if discard is not None else (
        lambda path: roy_overlay.discard_if_overlay(path, layer_root=layers, proc_root=proc_root)
    )
    stopped: list[str] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return stopped
    for entry in entries:
        if not entry.is_dir() or entry.is_symlink():
            continue
        if not entry.name.startswith(prefix) or entry.name == base_name:
            continue
        try:
            pid = int(Path(entry, "roy.pid").read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            continue
        if not alive(pid) or not matches(pid, entry, proc_root=proc_root):
            mark_finished(entry)
            continue
        try:
            stopper(pid)
        except (WorkerError, OSError):
            log.warning("не удалось остановить осиротевшего агента %s", entry.name)
            continue
        mark_finished(entry)
        try:
            discard_overlay(entry)
        except (OSError, roy_overlay.OverlayError) as exc:
            log.warning("не удалось убрать overlay сироты %s: %s", entry.name, exc)
        stopped.append(entry.name)
    return stopped


def cleanup_expired(
    *,
    work_root: str,
    dirprefix: str,
    base_dir: str,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: float | None = None,
    remove: Callable[[Path], None] = shutil.rmtree,
    unmount: Callable[[Path], str] | None = None,
    layer_root: str | None = None,
    preserve: Callable[[Path], bool] | None = None,
) -> list[str]:
    """Ретеншн-реапер: удалить просроченные каталоги, предварительно сняв overlay (L8).

    Порядок важен: rmtree смонтированного каталога пробил бы whiteout'ы против
    базы и оставил бы мусорное монтирование. Слой агента удаляется вместе с каталогом.
    """
    if retention_days <= 0:
        return []
    root = Path(work_root)
    prefix = Path(dirprefix).name
    base_name = Path(base_dir).name
    layers = Path(layer_root) if layer_root else roy_overlay.configured_layer_root(root)
    detach = unmount if unmount is not None else (
        lambda entry: roy_overlay.detach_workspace(entry, layer_root=layers)
    )
    current = time.time() if now is None else now
    cutoff = current - retention_days * 86400
    removed: list[str] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return removed
    for entry in entries:
        if not entry.is_dir() or entry.is_symlink():
            continue
        if not entry.name.startswith(prefix) or entry.name == base_name:
            continue
        stamp = finished_at(entry)
        if stamp is None or stamp > cutoff:
            continue
        if preserve is not None and preserve(entry):
            continue
        try:
            detach(entry)
        except (OSError, roy_overlay.OverlayError) as exc:
            log.warning("не удалось снять монтирование %s перед удалением: %s", entry, exc)
            continue
        try:
            remove(entry)
        except OSError:
            log.warning("не удалось удалить просроченную копию %s", entry)
            continue
        layer = layers / entry.name
        if layer.is_dir():
            try:
                shutil.rmtree(layer)
            except OSError:
                log.warning("не удалось удалить слой %s", layer)
        removed.append(entry.name)
    return removed


def directory_size(path: Path, *, limit: int | None = None) -> int:
    total = 0
    try:
        entries = list(os.scandir(path))
    except OSError:
        return 0
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if entry.is_symlink():
            continue
        if entry.is_dir(follow_symlinks=False):
            total += directory_size(Path(entry.path), limit=limit)
        else:
            total += info.st_size
        if limit is not None and total >= limit:
            return total
    return total


def load_token_file(path: str) -> str:
    file = Path(path)
    try:
        info = file.stat()
    except OSError:
        raise WorkerError("файл токена узла недоступен") from None
    if file.is_symlink() or not file.is_file() or info.st_mode & 0o077:
        raise WorkerError("токен узла: файл должен быть обычным и с правами 600")
    token = file.read_text(encoding="utf-8").strip()
    if not token or len(token) > 512:
        raise WorkerError("токен узла: пустой или слишком длинный")
    return token


class RoyApi:
    """HTTP-клиент мастера. Только loopback/туннель; токен — Bearer, в логи не попадает."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        node_name: str,
        node_id: str | None = None,
        timeout_sec: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.node_name = node_name
        self.node_id = node_id
        self._headers = {"Authorization": f"Bearer {token}"}
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(base_url=self.base_url, timeout=timeout_sec)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        allow_not_found: bool = False,
    ) -> Any:
        response = await self._client.request(method, path, json=body, headers=self._headers)
        if response.status_code in (200, 201):
            if not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                return None
        if response.status_code == 204 or (allow_not_found and response.status_code == 404):
            return None
        code = None
        try:
            payload = response.json()
            code = (payload.get("error") or {}).get("code")
        except (ValueError, AttributeError):
            code = None
        raise RoyApiError(response.status_code, code)

    async def claim(self, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        body = await self._call("POST", "/api/roy/claim", payload, allow_not_found=True)
        if not isinstance(body, Mapping):
            return None
        for key in ("job", "data"):
            candidate = body.get(key)
            if isinstance(candidate, Mapping) and candidate.get("job_id"):
                return dict(candidate)
        return dict(body) if body.get("job_id") else None

    async def budget_check(self, job_id: str) -> dict[str, Any]:
        body = await self._call("POST", f"/api/roy/jobs/{job_id}/budget/check", {})
        return dict(body) if isinstance(body, Mapping) else {}

    async def report_usage(self, job_id: str, *, records: list[Mapping[str, Any]]) -> None:
        await self._call("POST", f"/api/roy/jobs/{job_id}/usage", {"records": [dict(item) for item in records]})

    async def heartbeat(
        self,
        job_id: str,
        *,
        lease_epoch: int | None,
        progress: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        body = await self._call(
            "POST",
            f"/api/roy/jobs/{job_id}/heartbeat",
            {"lease_epoch": lease_epoch},
        )
        return dict(body) if isinstance(body, Mapping) else None

    async def node_jobs(self) -> list[dict[str, Any]] | None:
        """Активные lease этого узла (adopt после рестарта); None — эндпоинт недоступен."""
        try:
            body = await self._call("GET", "/api/roy/node/jobs", allow_not_found=True)
        except RoyApiError as exc:
            if exc.status in (404, 405):
                return None
            raise
        if not isinstance(body, Mapping):
            return None
        items = body.get("items")
        if not isinstance(items, list):
            return None
        return [dict(item) for item in items if isinstance(item, Mapping)]

    async def take_steer(self, job_id: str) -> str | None:
        """Забрать накопленный steer для задачи (мастер помечает его выданным)."""
        try:
            body = await self._call(
                "GET",
                f"/api/roy/node/jobs/{job_id}/steer",
                allow_not_found=True,
            )
        except RoyApiError as exc:
            if exc.status in (404, 405):
                return None
            raise
        if isinstance(body, str):
            return body.strip() or None
        if not isinstance(body, Mapping):
            return None
        for key in ("steer", "text", "note"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        items = body.get("items")
        if isinstance(items, list):
            texts = [
                str(item.get("text") or "").strip()
                for item in items
                if isinstance(item, Mapping)
            ]
            merged = "\n".join(text for text in texts if text)
            return merged or None
        return None

    async def complete(
        self,
        job_id: str,
        *,
        lease_epoch: int | None,
        result: Mapping[str, Any],
    ) -> None:
        await self._call(
            "POST",
            f"/api/roy/jobs/{job_id}/complete",
            {"state": "done", "lease_epoch": lease_epoch, "result": dict(result)},
        )

    async def save_report(
        self,
        job_id: str,
        *,
        lease_epoch: int | None,
        content: str,
    ) -> str | None:
        body = await self._call(
            "POST",
            f"/api/roy/jobs/{job_id}/report",
            {"lease_epoch": lease_epoch, "content": content},
        )
        for key in ("artifact_id", "data"):
            candidate = body.get(key) if isinstance(body, Mapping) else None
            if isinstance(candidate, Mapping):
                candidate = candidate.get("artifact_id")
            if candidate:
                return str(candidate)
        return None

    async def fail(
        self,
        job_id: str,
        *,
        lease_epoch: int | None,
        reason: str,
        result: Mapping[str, Any] | None = None,
    ) -> None:
        await self._call(
            "POST",
            f"/api/roy/jobs/{job_id}/fail",
            {
                "state": "failed",
                "lease_epoch": lease_epoch,
                "result": {**dict(result or {}), "reason": reason[:2000]},
            },
        )


@dataclass
class ActiveJob:
    job_id: str
    title: str
    zone: str
    model: str | None
    role: str
    original_prompt: str
    agent_name: str
    agent_dir: Path
    prompt_file: Path
    log_file: Path
    report_file: Path
    pid_file: Path
    lease_epoch: int | None = None
    stop_epoch: int = 0
    pid: int | None = None
    started_at: float = 0.0
    last_progress_at: float = 0.0
    last_log_size: int = 0
    last_log_mtime: float = 0.0
    restarts: int = 0
    report_seen: bool = False
    # Режим «мышления», с которым задача реально запущена (`roy --variant`). Нужен,
    # чтобы ledger знал вариант даже там, где opencode его не записал.
    reasoning: str | None = None
    last_heartbeat_at: float = 0.0
    heartbeat_failures: int = 0
    steer_count: int = 0
    adopted: bool = False
    cgroup: bool = False
    # Overlay-каталог (L8-ROY-OVERLAY): "overlay" — смонтирован слой, "copy" — копия.
    workspace: str = "copy"
    # Плотный режим: рантайм задачи и ссылка на asyncio-задачу лёгкого исполнителя.
    # У лёгкой задачи нет pid/процесса — её жизненный цикл держит InProcessExecutor.
    runtime: str = RUNTIME_PROCESS
    light_kind: str = DEFAULT_LIGHT_KIND
    light_task: asyncio.Task | None = field(default=None, repr=False, compare=False)
    scope_stopped: bool = False
    # Отчёт готов, но терминальный итог ещё не сдан (LIVE + L8-ROY-ENV):
    # не убивать/не рестартовать задачу, следующий тик повторит только доставку.
    report_delivery_pending: bool = False

    def progress(self, now: float) -> bool:
        signature = file_signature(self.log_file)
        report = self.report_file.exists()
        changed = False
        if signature is not None:
            size, mtime = signature
            changed = size != self.last_log_size or mtime != self.last_log_mtime
            self.last_log_size, self.last_log_mtime = size, mtime
        if report and not self.report_seen:
            self.report_seen = True
            changed = True
        if changed:
            self.last_progress_at = now
        return changed

    def result(self) -> dict[str, Any]:
        finished = time.time()
        log_size = file_signature(self.log_file)
        return {
            "outcome": "completed",
            "job_id": self.job_id,
            "agent_name": self.agent_name,
            "agent_dir": str(self.agent_dir),
            "report_path": str(self.report_file),
            "pid": self.pid,
            "lease_epoch": self.lease_epoch,
            "started_at": datetime.fromtimestamp(self.started_at, tz=UTC).isoformat(),
            "finished_at": datetime.fromtimestamp(finished, tz=UTC).isoformat(),
            "duration_sec": round(max(0.0, finished - self.started_at), 3),
            "log_bytes": 0 if log_size is None else log_size[0],
            "restarts": self.restarts,
            "cgroup": self.cgroup,
            "workspace": self.workspace,
        }

    def failure_result(self, reason: str) -> dict[str, Any]:
        result = self.result()
        result.update({"outcome": "failed", "reason": reason, "report_exists": self.report_file.exists()})
        return result


class Worker:
    def __init__(
        self,
        config: WorkerConfig,
        *,
        api: RoyApi | None = None,
        limits: WorkerLimits | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        snapshotter: Callable[[], ResourceSnapshot] | None = None,
        launcher: Callable[[ActiveJob], tuple[int | None, bool]] | None = None,
        stopper: Callable[[int], str] = stop_process_group,
        executor: InProcessExecutor | None = None,
        scope_controller: ScopeController | None = None,
        scope_journal: ScopeJournal | None = None,
        runtime_selector: roy_runtime.RuntimeSelector | None = None,
        own_runner: roy_runtime.OwnLightRunner | None = None,
    ) -> None:
        self.config = config
        self.limits = limits or config.limits or WorkerLimits.from_env()
        self.clock = clock
        self.sleep = sleep
        self.snapshotter = snapshotter or (lambda: measure_resources(config.work_root))
        self.launcher = launcher or self._launch
        self.stopper = stopper
        self.scope_controller = scope_controller if scope_controller is not None else (
            ScopeController(user=config.cgroup_user) if config.use_cgroups else None
        )
        self.scope_journal = scope_journal or ScopeJournal(
            Path(config.work_root) / JOB_DIR / SCOPE_JOURNAL_NAME
        )
        self.api = api
        self.runtime_selector = runtime_selector
        self.own_runner = own_runner
        self.active: dict[str, ActiveJob] = {}
        self.heartbeat_failure_limit = HEARTBEAT_FAILURE_LIMIT
        self._stopping = False
        self._last_cleanup = 0.0
        # Плотный режим: исполнитель лёгких задач включается только при light_slots > 0.
        # Без адаптера модели модельные виды лёгких задач честно падают (no_model_adapter),
        # но никогда не запускаются процессом.
        if executor is not None:
            self.executor: InProcessExecutor | None = executor
        elif config.light_slots > 0:
            self.executor = InProcessExecutor(
                max_concurrent=config.light_slots,
                model_concurrency=config.light_model_concurrency,
                task_timeout_sec=config.light_task_timeout_sec,
                metrics_path=Path(config.work_root) / JOB_DIR / "light-metrics.jsonl",
                clock=clock,
            )
        else:
            self.executor = None
        self._last_scope_reap = 0.0

    def request_stop(self) -> None:
        self._stopping = True

    async def _api(self) -> RoyApi:
        if self.api is not None:
            return self.api
        token_path = self.config.token_file
        if token_path is None:
            raise WorkerError("токен узла не задан")
        token = await asyncio.to_thread(load_token_file, token_path)
        self.api = RoyApi(
            self.config.api_base,
            token,
            node_name=self.config.node_name,
            node_id=self.config.node_id,
            timeout_sec=self.config.api_timeout_sec,
        )
        return self.api

    async def run(self, *, once: bool = False) -> None:
        api = await self._api()
        try:
            await self.recover(api)
        except (RoyApiError, httpx.HTTPError, OSError, WorkerError) as exc:
            # Мастер может быть недоступен на старте: живых агентов в этом случае не трогаем.
            log.warning("восстановление задач пропущено: %s", type(exc).__name__)
        try:
            while not self._stopping:
                try:
                    await self.tick()
                except RoyApiError as exc:
                    log.warning("мастер недоступен: %s", exc)
                except (httpx.HTTPError, OSError, WorkerError) as exc:
                    log.warning("цикл воркера: %s", type(exc).__name__)
                if once:
                    break
                await self.sleep(self.config.poll_sec)
        finally:
            await self.shutdown()
            await api.close()

    async def shutdown(self) -> None:
        self._stopping = True
        for job in list(self.active.values()):
            if job.report_delivery_pending:
                # REPORT.md и манифест остаются источником для следующего recover.
                continue
            if job.runtime == RUNTIME_IN_PROCESS:
                self._cancel_light(job)
            elif job.pid is not None and pid_matches(job.pid, job.agent_dir):
                try:
                    await asyncio.to_thread(self.stopper, job.pid)
                except (WorkerError, OSError):
                    log.warning("не удалось остановить агента %s", job.agent_name)
            await self._stop_scope(job, "worker_shutdown")
            mark_finished(job.agent_dir)
        self.active.clear()
        if self.executor is not None:
            await self.executor.shutdown()

    def _cancel_light(self, job: ActiveJob) -> None:
        """Погасить asyncio-задачу лёгкого исполнителя (отмена/потеря lease/стоп)."""
        task = job.light_task
        if task is not None and not task.done():
            task.cancel()

    async def recover(self, api: RoyApi) -> dict[str, list[str]]:
        """Подхватить живые задачи с lease, остановить только подтверждённых сирот.

        Живой процесс подхватывается (adopt), если есть манифест запуска (`.roy-job.json`)
        или мастер показывает его в активных lease этого узла. Если мастер недоступен и
        манифеста нет — процесс не трогаем: лучше оставить живую задачу, чем убить её
        при рестарте worker'а.
        """
        remote: dict[str, dict[str, Any]] | None = None
        lister = getattr(api, "node_jobs", None)
        if lister is not None:
            try:
                items = await lister()
            except (RoyApiError, httpx.HTTPError, OSError) as exc:
                log.warning("список задач узла недоступен: %s", type(exc).__name__)
                items = None
            if items is not None:
                remote = {}
                for item in items:
                    job_id = str(item.get("job_id") or "")
                    if not job_id:
                        continue
                    name = str(item.get("agent_name") or "")
                    if not name:
                        name = agent_name(
                            job_id,
                            str(item.get("title") or ""),
                            str(item.get("zone") or ""),
                        )
                    remote[name] = item
        root = Path(self.config.work_root)
        prefix = Path(self.config.dirprefix).name
        base = Path(self.config.base_dir).name
        try:
            entries = await asyncio.to_thread(
                lambda: sorted(
                    path
                    for path in root.iterdir()
                    if path.is_dir() and not path.is_symlink()
                )
            )
        except OSError:
            entries = []
        result: dict[str, list[str]] = {"adopted": [], "orphans": [], "skipped": [], "completed": [], "requeued": []}
        now = self.clock()
        for directory in entries:
            if not directory.name.startswith(prefix) or directory.name == base:
                continue
            # Лёгкие задачи не переживают рестарт воркера (они in-process, без pid).
            # Возвращаем их в очередь мастеру, чтобы не висели в running до reap.
            manifest = read_job_manifest(directory)
            if manifest is not None and manifest.get("runtime") == RUNTIME_IN_PROCESS:
                if await self._requeue_interrupted(api, directory, manifest):
                    result["requeued"].append(directory.name)
                else:
                    mark_finished(directory)
                continue
            try:
                pid = int((directory / "roy.pid").read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                pid = _int((manifest or {}).get("pid"), default=0)
                if pid <= 0 and not (manifest is not None and (directory / "REPORT.md").exists()):
                    continue
            if pid <= 0 or not pid_alive(pid) or not pid_matches(pid, directory):
                if (directory / FINISH_MARKER).exists():
                    continue
                # Агент успел завершиться, пока воркер лежал: готовый REPORT.md надо сдать,
                # иначе задача висит в running до reap и падает на повторе (L3-LIVE R2).
                if manifest is not None and (directory / "REPORT.md").exists():
                    if await self._complete_finished(api, directory, manifest):
                        result["completed"].append(directory.name)
                    # Не возвращать завершившуюся модель в очередь при временном
                    # отказе complete: следующий тик (_reap) повторит только сдачу
                    # отчёта, не перезапуская агента.
                    continue
                if manifest is not None and await self._requeue_interrupted(api, directory, manifest):
                    result["requeued"].append(directory.name)
                    continue
                mark_finished(directory)
                continue
            remote_job = remote.get(directory.name) if remote is not None else None
            if manifest and remote_job and remote_job.get("job_id") != manifest.get("job_id"):
                remote_job = None
            data = manifest or remote_job
            if data is None:
                if remote is None:
                    result["skipped"].append(directory.name)
                    log.warning(
                        "живой агент %s без манифеста и без связи с мастером — не трогаю",
                        directory.name,
                    )
                else:
                    try:
                        await asyncio.to_thread(self.stopper, pid)
                        result["orphans"].append(directory.name)
                    except (WorkerError, OSError):
                        log.warning("не удалось остановить осиротевшего агента %s", directory.name)
                        result["skipped"].append(directory.name)
                        continue
                    mark_finished(directory)
                    try:
                        await asyncio.to_thread(
                            roy_overlay.discard_if_overlay,
                            directory,
                            layer_root=overlay_layer_root(self.config),
                        )
                    except (OSError, roy_overlay.OverlayError) as exc:
                        log.warning("не удалось убрать overlay сироты %s: %s", directory.name, exc)
                continue
            job_id = str((remote_job or data).get("job_id") or data.get("job_id") or "")
            if not _JOB_ID.fullmatch(job_id) or job_id in self.active:
                continue
            lease_epoch = _epoch(
                (manifest or {}).get("lease_epoch", (remote_job or {}).get("lease_epoch"))
            )
            prompt = str((manifest or {}).get("prompt") or (remote_job or {}).get("prompt") or "")
            started_at = _float((manifest or {}).get("started_at"), default=0.0)
            if started_at <= 0:
                started_at = now
            log_sig = file_signature(directory / "agent.log")
            report_sig = file_signature(directory / "REPORT.md")
            last_progress = log_sig[1] if log_sig is not None else started_at
            if report_sig is not None:
                last_progress = max(last_progress, report_sig[1])
            active = ActiveJob(
                job_id=job_id,
                title=str((manifest or data).get("title") or ""),
                zone=str((manifest or data).get("zone") or ""),
                model=str((manifest or data).get("model") or "") or None,
                reasoning=str((manifest or data).get("reasoning") or "") or None,
                role=str((manifest or data).get("role") or ""),
                original_prompt=prompt,
                agent_name=str(data.get("agent_name") or directory.name),
                agent_dir=directory,
                prompt_file=prompt_path(self.config, job_id),
                log_file=directory / "agent.log",
                report_file=directory / "REPORT.md",
                pid_file=directory / "roy.pid",
                lease_epoch=lease_epoch,
                pid=pid,
                started_at=started_at,
                last_progress_at=last_progress or now,
                last_log_size=0 if log_sig is None else log_sig[0],
                last_log_mtime=0.0 if log_sig is None else log_sig[1],
                restarts=_int((manifest or {}).get("restarts"), default=0),
                report_seen=(directory / "REPORT.md").exists(),
                last_heartbeat_at=0.0,
                adopted=True,
                cgroup=bool((manifest or {}).get("cgroup", False)),
                workspace=str((manifest or data).get("workspace") or "")
                or ("overlay" if roy_overlay.is_mounted(directory) else "copy"),
            )
            self.active[job_id] = active
            await self._heartbeat(api, active, force=True)
            if job_id in self.active:
                if manifest is None:
                    # Подхватили по данным мастера — фиксируем манифест, чтобы
                    # следующий рестарт не зависел от доступности API.
                    await asyncio.to_thread(write_job_manifest, active)
                result["adopted"].append(directory.name)
                log.info("подхвачена живая задача %s (%s)", job_id, directory.name)
            else:
                result["orphans"].append(directory.name)
        return result

    async def _complete_finished(self, api: RoyApi, directory: Path, manifest: Mapping[str, Any]) -> bool:
        """Сдать отчёт агента, завершившегося пока воркер лежал. True — задача больше не висит."""
        job_id = str(manifest.get("job_id") or "")
        if not _JOB_ID.fullmatch(job_id) or job_id in self.active:
            return False
        log_sig = file_signature(directory / "agent.log")
        report_sig = file_signature(directory / "REPORT.md")
        started_at = _float(manifest.get("started_at"), default=0.0)
        job = ActiveJob(
            job_id=job_id,
            title=str(manifest.get("title") or ""),
            zone=str(manifest.get("zone") or ""),
            model=str(manifest.get("model") or "") or None,
            reasoning=str(manifest.get("reasoning") or "") or None,
            role=str(manifest.get("role") or ""),
            original_prompt=str(manifest.get("prompt") or ""),
            agent_name=str(manifest.get("agent_name") or directory.name),
            agent_dir=directory,
            prompt_file=prompt_path(self.config, job_id),
            log_file=directory / "agent.log",
            report_file=directory / "REPORT.md",
            pid_file=directory / "roy.pid",
            lease_epoch=_epoch(manifest.get("lease_epoch")),
            pid=None,
            started_at=started_at,
            last_progress_at=(report_sig or log_sig or (started_at, 0.0))[1] or started_at,
            last_log_size=0 if log_sig is None else log_sig[0],
            restarts=_int(manifest.get("restarts"), default=0),
            report_seen=True,
            cgroup=bool(manifest.get("cgroup", False)),
            workspace=str(manifest.get("workspace") or "")
            or ("overlay" if roy_overlay.is_mounted(directory) else "copy"),
            report_delivery_pending=True,
        )
        self.active[job_id] = job
        await self._complete(api, job)
        return job_id not in self.active

    async def _requeue_interrupted(self, api: RoyApi, directory: Path, manifest: Mapping[str, Any]) -> bool:
        """Агент убит рестартом воркера (scope в его cgroup) — вернуть задачу в очередь.

        Без этого задача остаётся в `running` до reap (15 мин) и падает повтором. Мастер
        сам решает про retry_count: `fail` до исчерпания попыток ставит её обратно в `queued`.
        """
        job_id = str(manifest.get("job_id") or "")
        if not _JOB_ID.fullmatch(job_id):
            return False
        log.warning("задача %s прервана рестартом воркера — возвращаю в очередь", job_id)
        try:
            await api.fail(
                job_id,
                lease_epoch=_epoch(manifest.get("lease_epoch")),
                reason="worker_restart",
                result={"outcome": "failed", "reason": "worker_restart", "agent_dir": str(directory)},
            )
        except (RoyApiError, httpx.HTTPError) as exc:
            log.warning("не удалось вернуть %s в очередь: %s", job_id, type(exc).__name__)
            return False
        mark_finished(directory)
        return True

    async def tick(self) -> None:
        now = self.clock()
        api = await self._api()
        await self._reap(api, now)
        await self._reap_scopes(api, now)
        await self._cleanup(now)
        snapshot = await asyncio.to_thread(self.snapshotter)
        # Тяжёлый гейт считает только процессные задачи: лёгкие (in-process) не занимают
        # тяжёлые слоты и не расходуют RAM/CPU-квоту процесса агента.
        running = sum(1 for job in self.active.values() if job.runtime == RUNTIME_PROCESS and not job.report_delivery_pending)
        gate = resource_gate(
            snapshot,
            running,
            self.limits,
            configured_max=self.config.configured_max_agents,
            memory_ceiling_mb=self.config.memory_ceiling_mb(),
            cpu_ceiling=self.config.cpu_ceiling(),
        )
        # Heartbeat идёт параллельно запуску: `_start` уходит в to_thread, а пульс
        # уже живущих задач не ждёт медленный `subprocess.run(timeout=60)`.
        beats = asyncio.create_task(self._heartbeats(api, now))
        try:
            if gate.ok:
                # Контракт /api/roy/claim — строгий (_Claim, extra=forbid): только метрики роли.
                payload = {**snapshot.claim_fields(), **gate.claim_fields()}
                if self.config.capabilities:
                    payload["capabilities"] = list(self.config.capabilities)
                if self.executor is not None:
                    # Declaration ёмкости лёгких слотов: мастер сохраняет её в реестре.
                    payload["light_slots"] = self.executor.max_concurrent
                job = await api.claim(payload)
                if job is not None:
                    await self._start(api, job, snapshot, gate)
            await self._drain_light(api, snapshot)
        finally:
            await beats
        await self._poll_steers(api)
        heartbeat.try_beat(
            "roy-worker",
            "busy" if self.active else "alive",
            note=f"{self.config.node_name}: {len(self.active)}/{gate.max_agents}",
        )

    async def _drain_light(self, api: RoyApi, snapshot: ResourceSnapshot) -> None:
        """Плотный режим: добрать лёгкие задачи до заполнения пула за один тик.

        Мастер отдаёт по одной задаче на claim; без этого цикла 100 лёгких задач
        набирались бы 100 тиков. Просим только рантайм in-process, пока есть свободные
        лёгкие слоты; тяжёлый гейт здесь не при чём.
        """
        if self.executor is None and self.own_runner is None:
            return
        max_slots = self.executor.max_concurrent if self.executor is not None else 1
        for _ in range(max_slots):
            if self.executor is not None and self.executor.free_slots() <= 0:
                return
            if self._stopping:
                return
            payload = {**snapshot.claim_fields(), "light_slots": max_slots}
            payload["runtime"] = RUNTIME_IN_PROCESS
            if self.config.capabilities:
                payload["capabilities"] = list(self.config.capabilities)
            job = await api.claim(payload)
            if job is None:
                return
            await self._start_light(api, job)

    async def _reap(self, api: RoyApi, now: float) -> None:
        for job in list(self.active.values()):
            if job.report_delivery_pending:
                await self._complete(api, job)
                continue
            if job.runtime == RUNTIME_IN_PROCESS:
                await self._reap_light(api, job, now)
                continue
            if job.pid is not None:
                rotate_log(
                    job.log_file,
                    max_bytes=self.limits.log_max_bytes,
                    backups=self.limits.log_backups,
                )
            job.progress(now)
            alive = job.pid is not None and pid_alive(job.pid) and pid_matches(job.pid, job.agent_dir)
            action = watchdog_action(
                now=now,
                last_progress_at=job.last_progress_at,
                stale_sec=self.config.stale_sec,
                restarts=job.restarts,
                process_alive=alive,
                report_exists=job.report_file.exists(),
                process_ok=job.pid is not None,
            )
            if action == "ok":
                continue
            if action == "done":
                job.report_delivery_pending = True
                await self._complete(api, job)
            elif action == "finished_without_report":
                await self._fail(api, job, "exit_without_report")
            elif action == "restart":
                await self._restart(api, job)
            elif action == "fail":
                await self._fail(api, job, "no_progress")
            else:
                await self._fail(api, job, "process_lost")

    async def _reap_light(self, api: RoyApi, job: ActiveJob, now: float) -> None:
        """Жизненный цикл лёгкой задачи держит asyncio-задача исполнителя, не процесс."""
        task = job.light_task
        if task is None:
            await self._fail(api, job, "process_lost")
            return
        if not task.done():
            # Живая asyncio-задача — это прогресс; зависание ловит таймаут исполнителя.
            job.last_progress_at = now
            return
        if task.cancelled():
            await self._abandon(job, "light_cancelled")
            return
        try:
            result = task.result()
        except Exception:  # noqa: BLE001 — сбой задачи не роняет воркер
            await self._fail(api, job, "light_failed")
            return
        if result is None:
            metric = self.executor.metrics.for_job(job.job_id) if self.executor is not None else None
            reason = (metric.reason if metric is not None else None) or "light_failed"
            await self._fail(api, job, reason)
            return
        await self._complete_light(api, job, result)

    def _runtime_decision(self, job: Mapping[str, Any]) -> roy_runtime.RuntimeDecision:
        """Решение по флагу ROY_RUNTIME и approval-полям; дефолт — opencode."""
        selector = self.runtime_selector or roy_runtime.selector_for_worker()
        return selector.decide(
            job,
            role=str(job.get("role") or ""),
            sandbox=bool(job.get("sandbox", True)),
            approval=roy_runtime.approval_from_job(job),
        )

    async def _start_light(self, api: RoyApi, job: dict[str, Any]) -> None:
        job_id = str(job.get("job_id") or "").strip()
        if not _JOB_ID.fullmatch(job_id) or job_id in self.active:
            return
        zone = str(job.get("zone") or "")
        name = agent_name(job_id, str(job.get("title") or ""), zone)
        directory = Path(self.config.dirprefix + name)

        def stub(prompt: str = "") -> ActiveJob:
            return ActiveJob(
                job_id=job_id,
                title=str(job.get("title") or ""),
                zone=zone,
                model=None,
                role=str(job.get("role") or ""),
                original_prompt=prompt,
                agent_name=name,
                agent_dir=directory,
                prompt_file=prompt_path(self.config, job_id),
                log_file=directory / "agent.log",
                report_file=directory / "REPORT.md",
                pid_file=directory / "roy.pid",
                lease_epoch=_epoch(job.get("lease_epoch")),
                stop_epoch=_epoch(job.get("stop_epoch")) or 0,
                runtime=RUNTIME_IN_PROCESS,
            )

        decision = self._runtime_decision(job)
        own_path = decision.runtime == RUNTIME_IN_PROCESS
        if own_path and not decision.allowed:
            await self._fail(api, stub(), decision.reason)
            return
        if own_path and self.own_runner is None:
            await self._fail(api, stub(), "own_runtime_unavailable")
            return
        if not own_path and self.executor is None:
            await self._fail(api, stub(), "runtime_unsupported")
            return
        if zone and zone not in self.config.zones:
            await self._fail(api, stub(), "zone_not_allowed")
            return
        prompt = str(job.get("prompt") or job.get("goal") or "").strip()
        if not prompt:
            await self._fail(api, stub(), "empty_prompt")
            return
        kind = str(job.get("light_kind") or DEFAULT_LIGHT_KIND)
        model = str(job.get("model") or "") or self.config.effective_default_model()
        # Бюджетные ворота те же, что у тяжёлых (B29): вызов модели платный.
        budget_reason = await roy_budget_client.check_before_launch(api, job_id)
        if budget_reason is not None:
            await self._fail(api, stub(), budget_reason)
            return
        if not own_path and self.executor is not None and self.executor.free_slots() <= 0:
            await self._fail(api, stub(), "light_slots_full")
            return
        active = ActiveJob(
            job_id=job_id,
            title=str(job.get("title") or ""),
            zone=zone,
            model=model,
            reasoning=str(job.get("reasoning") or "") or self.config.reasoning_default,
            role=str(job.get("role") or ""),
            original_prompt=prompt,
            agent_name=name,
            agent_dir=directory,
            prompt_file=prompt_path(self.config, job_id),
            log_file=directory / "agent.log",
            report_file=directory / "REPORT.md",
            pid_file=directory / "roy.pid",
            lease_epoch=_epoch(job.get("lease_epoch")),
            stop_epoch=_epoch(job.get("stop_epoch")) or 0,
            started_at=self.clock(),
            last_progress_at=self.clock(),
            last_heartbeat_at=0.0,
            runtime=RUNTIME_IN_PROCESS,
            light_kind=kind,
        )
        spec = LightSpec(job_id=job_id, prompt=prompt, kind=kind, model=model)
        if own_path:
            runner = self.own_runner

            async def run_own() -> LightResult | None:
                return await runner(spec, directory)

            active.light_task = asyncio.create_task(run_own(), name=f"own:{job_id}")
        else:
            try:
                active.light_task = self.executor.submit(spec)  # type: ignore[union-attr]
            except DenseError as exc:
                await self._fail(api, active, str(exc))
                return
        self.active[job_id] = active
        try:
            await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True, mode=0o700)
        except OSError:
            log.warning("каталог лёгкой задачи %s не создан", name)
        await asyncio.to_thread(write_job_manifest, active)
        heartbeat.try_beat(f"roy-{name}"[:64], "alive", note=f"light job {job_id}")
        await self._heartbeat(api, active, force=True)

    async def _report_light_usage(self, api: RoyApi, job: ActiveJob, result: LightResult) -> None:
        """Токены лёгкой задачи — прямо в экономику мастера (opencode-ledger тут нет)."""
        if not (result.tokens_in or result.tokens_out):
            return
        method = getattr(api, "report_usage", None)
        if method is None:
            return
        record = {
            "event_key": f"dense:{job.job_id}",
            "source": "dense",
            "model": job.model,
            "agent": job.agent_name,
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
        }
        try:
            await method(job.job_id, records=[record])
        except Exception as exc:  # noqa: BLE001 — учёт не должен ломать завершение задачи
            log.warning("usage(light) %s: %s", job.job_id, type(exc).__name__)

    async def _complete_light(self, api: RoyApi, job: ActiveJob, result: LightResult) -> None:
        metric = self.executor.metrics.for_job(job.job_id) if self.executor is not None else None
        text, redacted = redact_text(result.text)
        finished = self.clock()
        payload: dict[str, Any] = {
            "outcome": "completed",
            "job_id": job.job_id,
            "runtime": RUNTIME_IN_PROCESS,
            "light_kind": job.light_kind,
            "agent_name": job.agent_name,
            "model": job.model,
            "text": text[:65536],
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "duration_sec": (
                metric.duration_sec
                if metric is not None
                else round(max(0.0, finished - job.started_at), 3)
            ),
            "started_at": datetime.fromtimestamp(job.started_at, tz=UTC).isoformat(),
            "finished_at": datetime.fromtimestamp(finished, tz=UTC).isoformat(),
            "lease_epoch": job.lease_epoch,
        }
        if redacted:
            payload["report_redacted"] = sorted(set(redacted))
        if result.data:
            payload["data"] = dict(result.data)
        await self._report_light_usage(api, job, result)
        try:
            await api.complete(job.job_id, lease_epoch=job.lease_epoch, result=payload)
        except RoyApiError as exc:
            if exc.status in (404, 409):
                await self._abandon(job, "lease_lost")
                return
            log.warning("complete(light) %s: %s", job.job_id, type(exc).__name__)
            return
        except httpx.HTTPError as exc:
            log.warning("complete(light) %s: %s", job.job_id, type(exc).__name__)
            return
        mark_finished(job.agent_dir)
        heartbeat.try_beat(f"roy-{job.agent_name}"[:64], "alive", note="light done")
        self.active.pop(job.job_id, None)

    async def _start(self, api: RoyApi, job: dict[str, Any], snapshot: ResourceSnapshot, gate: Gate) -> None:
        job_id = str(job.get("job_id") or "").strip()
        if not _JOB_ID.fullmatch(job_id) or job_id in self.active:
            return
        # Плотный режим: лёгкую задачу никогда не запускаем процессом. Если исполнитель
        # выключен — честный отказ (задача вернётся в очередь), а не обход требования.
        if str(job.get("runtime") or RUNTIME_PROCESS) == RUNTIME_IN_PROCESS:
            await self._start_light(api, job)
            return
        zone = str(job.get("zone") or "")
        name = agent_name(job_id, str(job.get("title") or ""), zone)
        directory = Path(self.config.dirprefix + name)

        def stub(prompt: str = "") -> ActiveJob:
            return ActiveJob(
                job_id=job_id,
                title=str(job.get("title") or ""),
                zone=zone,
                model=None,
                role=str(job.get("role") or ""),
                original_prompt=prompt,
                agent_name=name,
                agent_dir=directory,
                prompt_file=prompt_path(self.config, job_id),
                log_file=directory / "agent.log",
                report_file=directory / "REPORT.md",
                pid_file=directory / "roy.pid",
                lease_epoch=_epoch(job.get("lease_epoch")),
                stop_epoch=_epoch(job.get("stop_epoch")) or 0,
            )

        if zone and zone not in self.config.zones:
            await self._fail(api, stub(), "zone_not_allowed")
            return
        reason = requirement_reason(
            snapshot, self.limits, job, memory_ceiling_mb=self.config.memory_ceiling_mb(),
            cpu_ceiling=self.config.cpu_ceiling(),
        )
        if reason is not None:
            await self._fail(api, stub(), reason)
            return
        prompt = str(job.get("prompt") or job.get("goal") or "").strip()
        if not prompt:
            await self._fail(api, stub(), "empty_prompt")
            return
        file = write_prompt(prompt_path(self.config, job_id), prompt)
        active = ActiveJob(
            job_id=job_id,
            title=str(job.get("title") or ""),
            zone=str(job.get("zone") or ""),
            model=str(job.get("model") or "") or self.config.effective_default_model(),
            reasoning=str(job.get("reasoning") or "") or self.config.reasoning_default,
            role=str(job.get("role") or ""),
            original_prompt=prompt,
            agent_name=name,
            agent_dir=directory,
            prompt_file=file,
            log_file=directory / "agent.log",
            report_file=directory / "REPORT.md",
            pid_file=directory / "roy.pid",
            lease_epoch=_epoch(job.get("lease_epoch")),
            stop_epoch=_epoch(job.get("stop_epoch")) or 0,
            started_at=self.clock(),
            last_progress_at=self.clock(),
            last_heartbeat_at=0.0,
        )
        if _home_quota_exceeded(active.agent_dir, self.limits.home_quota_bytes):
            await self._fail(api, active, "home_quota")
            return
        budget_reason = await roy_budget_client.check_before_launch(api, job_id)
        if budget_reason is not None:
            await self._fail(api, active, budget_reason)
            return
        self.active[job_id] = active
        try:
            # `_launch` делает subprocess.run(timeout=60): только в потоке, иначе
            # блокируется event loop и heartbeat всех остальных задач.
            pid, cgroup = await asyncio.to_thread(self.launcher, active)
        except Exception as exc:  # noqa: BLE001 — запуск агента не должен ронять воркер
            log.warning("запуск %s не удался: %s", name, type(exc).__name__)
            await self._fail(api, active, "launch_failed")
            return
        active.pid = pid
        active.cgroup = cgroup
        if pid is None:
            await self._fail(api, active, "launch_no_pid")
            return
        await asyncio.to_thread(write_job_manifest, active)
        heartbeat.try_beat(f"roy-{name}"[:64], "alive", note=f"job {job_id}")
        await self._heartbeat(api, active, force=True)

    def _prepare_overlay(self, job: ActiveJob, env: dict[str, str]) -> None:
        """ROY_OVERLAY=1: смонтировать overlay до запуска; сбой — фолбэк на копию с записью в лог."""
        layout = roy_overlay.layout_for(
            job.agent_dir,
            self.config.base_dir,
            layer_root=overlay_layer_root(self.config),
        )
        roy_overlay.clear_env(env)
        # Слой от прошлого запуска, оставшийся без umount, нельзя переиспользовать:
        # он несёт правки прежнего агента. Живое монтирование не трогается.
        try:
            roy_overlay.discard_stale_layer(job.agent_dir, layer_root=overlay_layer_root(self.config))
        except (OSError, roy_overlay.OverlayError) as exc:
            log.warning("не удалось убрать старый слой %s: %s", job.agent_dir, exc)
        mounted = roy_overlay.prepare(layout)
        if mounted is None:
            job.workspace = "copy"
            # Пустой остаток каталога после сбоя монтирования убрал бы `cp -a` базы
            # в лаунчере (он копирует только если каталога нет) — агент остался бы без кода.
            try:
                roy_overlay.discard_if_overlay(job.agent_dir, layer_root=overlay_layer_root(self.config))
                if job.agent_dir.is_dir() and not any(job.agent_dir.iterdir()):
                    job.agent_dir.rmdir()
            except (OSError, roy_overlay.OverlayError) as exc:
                log.warning("не удалось убрать остаток каталога %s: %s", job.agent_dir, exc)
            log.warning(
                "overlay %s недоступен — фолбэк на копию базы (задача %s)",
                job.agent_dir, job.job_id,
            )
            return
        job.workspace = "overlay"
        env[roy_overlay.OVERLAY_ENV] = "1"
        env[roy_overlay.OVERLAY_ENV_ALIAS] = "1"
        env["ROY_OVERLAY_LOWER"] = str(mounted.lower)
        env["ROY_OVERLAY_UPPER"] = str(mounted.upper)
        env["ROY_OVERLAY_WORK"] = str(mounted.work)
        env["ROY_OVERLAY_MERGED"] = str(mounted.merged)

    def _discard_overlay(self, job: ActiveJob) -> None:
        """Снять монтирование и удалить слой остановленной задачи (только overlay, не копию)."""
        if job.workspace != "overlay":
            return
        # Манифест в overlay нужен следующему проходу scope-реапера.
        if job.cgroup and not job.scope_stopped:
            return
        try:
            roy_overlay.discard_if_overlay(job.agent_dir, layer_root=overlay_layer_root(self.config))
        except (OSError, roy_overlay.OverlayError) as exc:
            log.warning("не удалось убрать overlay %s: %s", job.agent_dir, exc)

    def _launch(self, job: ActiveJob) -> tuple[int | None, bool]:
        if not Path(self.config.roy_bin).exists():
            raise WorkerError("лаунчер roy не найден")
        # Каталог агента создаёт сам roy (`cp -a` базы), либо воркер монтирует overlay (L8).
        try:
            job.pid_file.unlink()
        except OSError:
            pass
        env = dict(os.environ)
        roy_overlay.clear_env(env)
        env["ROY_PID_FILE"] = str(job.pid_file)
        env["ROY_TIMEOUT"] = self.config.roy_timeout
        if job.reasoning:
            env["ROY_REASONING_EFFORT"] = job.reasoning
        if self.config.overlay:
            self._prepare_overlay(job, env)
        else:
            # Режим копии: каталог от прошлой overlay-задачи мог остаться смонтированным.
            # Лаунчер копирует базу, только если каталога нет, — иначе агент попадёт
            # в чужой upper, а слой останется мусорным монтированием после задачи.
            try:
                roy_overlay.discard_if_overlay(
                    job.agent_dir, layer_root=overlay_layer_root(self.config)
                )
            except (OSError, roy_overlay.OverlayError) as exc:
                log.warning("не удалось убрать старый overlay %s: %s", job.agent_dir, exc)
        use_cgroups = self.config.use_cgroups
        cfg_user = self.config.cgroup_user
        argv = build_launch_argv(
            self.config,
            job.agent_name,
            job.prompt_file,
            job.model,
            use_cgroups=use_cgroups,
            user_scope=cfg_user,
        )
        try:
            completed = subprocess.run(
                argv,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                start_new_session=True,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkerError("roy launch не запустился") from exc
        if completed.returncode != 0 and use_cgroups:
            # systemd-run может вернуть ошибку уже ПОСЛЕ запуска агента (scope-гонка).
            # Повторный запуск без cgroups дал бы второго агента на одну задачу: сначала
            # проверяем, не появился ли pid, и только потом пробуем fallback.
            existing = wait_for_pid(job.pid_file, directory=job.agent_dir, timeout_sec=PID_FILE_GRACE_SEC)
            if existing is not None:
                log.warning(
                    "cgroups rc=%s, но агент уже запущен (pid %s) — fallback не нужен",
                    completed.returncode, existing,
                )
                return existing, True
            if self.config.require_cgroups:
                raise WorkerError("cgroups недоступны; запуск без ограничения отключён")
            log.warning("cgroups недоступны (rc=%s), запускаю без ограничения", completed.returncode)
            use_cgroups = False
            argv = build_launch_argv(
                self.config,
                job.agent_name,
                job.prompt_file,
                job.model,
                use_cgroups=False,
                user_scope=False,
            )
            completed = subprocess.run(
                argv,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                start_new_session=True,
            )
        if completed.returncode != 0:
            # `roy launch` может вернуть ненулевой код уже после старта агента (фоновые дети,
            # гонка со scope). Прежде чем объявлять провал — проверить, живой ли pid.
            started = wait_for_pid(job.pid_file, directory=job.agent_dir, timeout_sec=PID_FILE_GRACE_SEC)
            if started is None:
                # pid-файла может не быть вовсе: ищем живой процесс агента по cwd.
                started = find_agent_pid(job.agent_dir)
            if started is not None:
                log.warning(
                    "roy launch rc=%s, но агент запущен (pid %s) — считаю запуск успешным",
                    completed.returncode, started,
                )
                try:
                    job.pid_file.write_text(f"{started}\n", encoding="ascii")
                except OSError:
                    log.warning("не удалось записать pid-файл %s", job.pid_file)
                return started, use_cgroups
            raise WorkerError("roy launch завершился ошибкой")
        pid = wait_for_pid(job.pid_file, directory=job.agent_dir)
        if pid is None:
            pid = find_agent_pid(job.agent_dir)
        return pid, use_cgroups

    async def _heartbeats(self, api: RoyApi, now: float) -> None:
        for job in list(self.active.values()):
            if now - job.last_heartbeat_at >= self.config.heartbeat_sec:
                await self._heartbeat(api, job)

    async def _heartbeat(self, api: RoyApi, job: ActiveJob, *, force: bool = False) -> None:
        try:
            body = await api.heartbeat(
                job.job_id,
                lease_epoch=job.lease_epoch,
                progress={
                    "log_bytes": 0 if (sig := file_signature(job.log_file)) is None else sig[0],
                    "report_exists": job.report_file.exists(),
                    "pid": job.pid,
                },
            )
        except RoyApiError as exc:
            if exc.status in (404, 409):
                await self._abandon(job, "lease_lost")
                return
            await self._heartbeat_failed(api, job, exc)
            return
        except (httpx.HTTPError, OSError) as exc:
            await self._heartbeat_failed(api, job, exc)
            return
        job.heartbeat_failures = 0
        view = None
        if isinstance(body, Mapping):
            nested = body.get("job")
            view = nested if isinstance(nested, Mapping) else body
        if isinstance(view, Mapping):
            remote = _epoch(view.get("stop_epoch"))
            if (remote is not None and remote != job.stop_epoch) or view.get("state") == "cancelled":
                if remote is not None:
                    job.stop_epoch = remote
                await self._stop_cancelled(job, "stop_epoch")
                return
        job.last_heartbeat_at = self.clock()

    async def _stop_cancelled(self, job: ActiveJob, reason: str) -> None:
        """Отмена зафиксирована мастером: гасим группу процессов, а не только забываем задачу."""
        await self._stop_process(job, "cancelled")
        mark_finished(job.agent_dir)
        await asyncio.to_thread(self._discard_overlay, job)
        heartbeat.try_beat(
            f"roy-{job.agent_name}"[:64], "alive", note=f"cancelled: {reason}"[:200]
        )
        self.active.pop(job.job_id, None)
        log.info("задача %s отменена (%s) — группа процессов остановлена", job.job_id, reason)

    async def _heartbeat_failed(self, api: RoyApi, job: ActiveJob, exc: Exception) -> None:
        job.heartbeat_failures += 1
        log.warning(
            "heartbeat %s: %s (%d/%d)",
            job.job_id,
            type(exc).__name__,
            job.heartbeat_failures,
            self.heartbeat_failure_limit,
        )
        if job.heartbeat_failures >= self.heartbeat_failure_limit:
            if job.report_delivery_pending:
                # Модель уже завершилась. Не отправлять fail, который может создать
                # новый запуск, пока сдача отчёта ещё не подтверждена.
                return
            await self._lease_unreachable(api, job)

    async def _lease_unreachable(self, api: RoyApi, job: ActiveJob) -> None:
        """Мастер не отвечает на heartbeat N раз: гасим агента, чтобы он не работал «в пустоту»."""
        await self._stop_process(job, "lease_unreachable")
        result = job.failure_result("lease_unreachable")
        fail = getattr(api, "fail", None)
        if fail is not None:
            try:
                await fail(
                    job.job_id,
                    lease_epoch=job.lease_epoch,
                    reason="lease_unreachable",
                    result=result,
                )
            except (RoyApiError, httpx.HTTPError, OSError) as exc:
                log.warning("fail %s (lease_unreachable): %s", job.job_id, type(exc).__name__)
        mark_finished(job.agent_dir)
        await asyncio.to_thread(self._discard_overlay, job)
        self.active.pop(job.job_id, None)
        log.warning(
            "задача %s остановлена: %d подряд ошибок heartbeat (lease_unreachable)",
            job.job_id,
            job.heartbeat_failures,
        )

    async def _stop_process(self, job: ActiveJob, reason: str = "stop") -> None:
        if job.runtime == RUNTIME_IN_PROCESS:
            self._cancel_light(job)
            await self._stop_scope(job, reason)
            return
        if job.pid is not None and pid_matches(job.pid, job.agent_dir):
            try:
                await asyncio.to_thread(self.stopper, job.pid)
            except (WorkerError, OSError):
                log.warning("не удалось остановить агента %s", job.agent_name)
        await self._stop_scope(job, reason)

    async def _stop_scope(self, job: ActiveJob, reason: str) -> str | None:
        """Снять cgroup задачи: killpg не достаёт детей, ушедших в свою сессию (L8-REAPER).

        Вызывается после done/failed/cancelled и при потере lease, в том числе когда
        мастер не подтвердил complete (не-complete исход, нет автоматического replay);
        исход фиксируется в журнале реапера. Успешная остановка идемпотентна. Никогда
        не роняет воркер: сбой systemctl — это запись `unavailable`, а не остановка
        обработки задач.
        """
        if not job.cgroup or self.scope_controller is None or job.scope_stopped:
            return None
        unit = scope_unit(job.agent_name)
        try:
            outcome = await asyncio.to_thread(self.scope_controller.stop, unit)
        except (OSError, ValueError, subprocess.SubprocessError):
            outcome = "unavailable"
        if outcome in ("stopped", "already_gone"):
            job.scope_stopped = True
        await asyncio.to_thread(
            self.scope_journal.write,
            {
                "at": datetime.fromtimestamp(self.clock(), tz=UTC).isoformat(),
                "kind": "scope_stop",
                "job_id": job.job_id,
                "agent_name": job.agent_name,
                "unit": unit,
                "reason": reason,
                "outcome": outcome,
            },
        )
        if outcome not in ("stopped", "already_gone"):
            log.warning("scope %s задачи %s не снят: %s", unit, job.job_id, outcome)
        return outcome

    async def _reap_scopes(self, api: RoyApi, now: float) -> None:
        """Периодический проход реапера: осиротевшие scope завершённых задач (L8-REAPER).

        Мастер опрашивается только за списком активных lease узла; недоступен —
        доказательством остаётся маркер завершения. Живые задачи (`self.active`)
        и чужие scope не трогаются.
        """
        if self.scope_controller is None:
            return
        if self._last_scope_reap and now - self._last_scope_reap < SCOPE_REAP_SEC:
            return
        self._last_scope_reap = now
        master_active: set[str] | None = None
        lister = getattr(api, "node_jobs", None)
        if lister is not None:
            try:
                items = await lister()
            except (RoyApiError, httpx.HTTPError, OSError):
                items = None
            if items is not None:
                master_active = {str(item.get("job_id") or "") for item in items}
        report = await asyncio.to_thread(
            reap_orphan_scopes,
            work_root=self.config.work_root,
            dirprefix=self.config.dirprefix,
            base_dir=self.config.base_dir,
            active_job_ids=set(self.active),
            controller=self.scope_controller,
            journal=self.scope_journal,
            master_active=master_active,
            manifest_reader=read_job_manifest,
            now=now,
        )
        if report["reaped"]:
            log.info("реапер снял осиротевшие scope: %s", ", ".join(report["reaped"]))
        if report["failed"]:
            log.warning("реапер не смог снять scope: %s", ", ".join(report["failed"]))

    async def _poll_steers(self, api: RoyApi) -> None:
        take = getattr(api, "take_steer", None)
        if take is None or not self.active:
            return
        for job in list(self.active.values()):
            try:
                text = await take(job.job_id)
            except RoyApiError as exc:
                if exc.status not in (404, 405):
                    log.warning("steer %s: %s", job.job_id, type(exc).__name__)
                continue
            except (httpx.HTTPError, OSError) as exc:
                log.warning("steer %s: %s", job.job_id, type(exc).__name__)
                continue
            if not text:
                continue
            try:
                await asyncio.to_thread(
                    write_steer,
                    job.agent_dir,
                    text,
                    job_id=job.job_id,
                )
            except (OSError, WorkerError) as exc:
                log.warning("steer %s не записан: %s", job.job_id, type(exc).__name__)
                continue
            job.steer_count += 1
            log.info("steer для %s записан в %s", job.job_id, STEER_FILE)

    async def _save_report(
        self, api: RoyApi, job: ActiveJob, report: str
    ) -> tuple[str | None, int | None]:
        """Возвращает (artifact_id, http_status). 422 — мастер нашёл в тексте секрет."""
        saver = getattr(api, "save_report", None)
        if saver is None:
            return None, None
        try:
            value = await saver(job.job_id, lease_epoch=job.lease_epoch, content=report)
        except RoyApiError as exc:
            log.warning("save_report %s: %s (status=%s)", job.job_id, type(exc).__name__, exc.status)
            return None, exc.status
        except httpx.HTTPError as exc:
            log.warning("save_report %s: %s", job.job_id, type(exc).__name__)
            return None, None
        except Exception as exc:  # noqa: BLE001 — сбой артефакта не должен блокировать complete
            log.warning("save_report %s: %s", job.job_id, type(exc).__name__)
            return None, None
        return None if value is None else str(value), None

    async def _complete(self, api: RoyApi, job: ActiveJob) -> None:
        report, gaps = await asyncio.to_thread(read_report_contract, job.report_file)
        if report is None or gaps:
            log.warning(
                "отчёт %s не по контракту: %s",
                job.job_id,
                "; ".join(gaps) if gaps else "не читается",
            )
            await self._fail(api, job, "report_contract")
            return
        result = job.result()
        job.report_delivery_pending = True
        # Мастер отклоняет отчёт с секретом (422), а воркер без этого жил бы вечно:
        # процесс мёртв, REPORT.md есть — watchdog каждый тик снова зовёт _complete.
        report, redacted = redact_text(report)
        if redacted:
            kinds = sorted(set(redacted))
            result["report_redacted"] = kinds
            log.warning("отчёт %s: вырезаны секреты (%s)", job.job_id, ", ".join(kinds))
        result["report_bytes"] = len(report.encode("utf-8"))
        artifact_id, status = await self._save_report(api, job, report)
        if artifact_id is not None:
            result["artifact_id"] = artifact_id
        elif status == 422:
            log.warning("отчёт %s отклонён мастером: 422", job.job_id)
            await self._fail(api, job, "report_secret_rejected")
            return
        else:
            # Мастер сохранит отчёт сам при complete (маршрут /report недоступен).
            result["report_markdown"] = report
        try:
            await api.complete(job.job_id, lease_epoch=job.lease_epoch, result=result)
        except RoyApiError as exc:
            if exc.status in (404, 409):
                await self._abandon(job, "lease_lost")
                return
            if exc.status == 422:
                log.warning("complete %s отклонён мастером: 422", job.job_id)
                await self._fail(api, job, "complete_rejected")
                return
            log.warning("complete %s: %s", job.job_id, type(exc).__name__)
            await self._stop_scope(job, "done_unconfirmed")
            return
        except httpx.HTTPError as exc:
            log.warning("complete %s: %s", job.job_id, type(exc).__name__)
            await self._stop_scope(job, "done_unconfirmed")
            return
        except Exception as exc:  # noqa: BLE001 — любой сбой complete не должен оставлять cgroup
            log.warning("complete %s: непредвиденная ошибка %s", job.job_id, type(exc).__name__)
            await self._stop_scope(job, "done_unconfirmed")
            return
        mark_finished(job.agent_dir)
        await self._stop_scope(job, "done")
        try:
            await roy_budget_client.settle_usage(api, job)
        except Exception as exc:  # noqa: BLE001 — учёт не должен мешать снятию cgroup
            log.warning("settle_usage %s: %s", job.job_id, type(exc).__name__)
        heartbeat.try_beat(f"roy-{job.agent_name}"[:64], "alive", note="report ready")
        self.active.pop(job.job_id, None)

    async def _fail(self, api: RoyApi, job: ActiveJob, reason: str) -> None:
        if job.runtime == RUNTIME_IN_PROCESS:
            self._cancel_light(job)
        elif job.pid is not None and pid_matches(job.pid, job.agent_dir):
            try:
                await asyncio.to_thread(self.stopper, job.pid)
            except (WorkerError, OSError):
                log.warning("не удалось остановить агента %s", job.agent_name)
        await self._stop_scope(job, "failed")
        result = job.failure_result(reason)
        try:
            await api.fail(job.job_id, lease_epoch=job.lease_epoch, reason=reason, result=result)
        except RoyApiError as exc:
            if exc.status in (404, 409):
                await self._abandon(job, "lease_lost")
                return
            log.warning("fail %s: %s", job.job_id, type(exc).__name__)
            return
        except httpx.HTTPError as exc:
            log.warning("fail %s: %s", job.job_id, type(exc).__name__)
            return
        await roy_budget_client.settle_usage(api, job)
        mark_finished(job.agent_dir)
        if reason in ("launch_failed", "launch_no_pid", "restart_failed", "restart_no_pid"):
            await asyncio.to_thread(self._discard_overlay, job)
        heartbeat.try_beat(f"roy-{job.agent_name}"[:64], "alive", note=f"failed: {reason}"[:200])
        self.active.pop(job.job_id, None)

    async def _abandon(self, job: ActiveJob, reason: str) -> None:
        """Lease потерян (409/404): гасим процесс, чтобы он не спорил с новым claim, и забываем задачу."""
        if job.runtime == RUNTIME_IN_PROCESS:
            self._cancel_light(job)
        elif job.pid is not None and pid_matches(job.pid, job.agent_dir):
            try:
                await asyncio.to_thread(self.stopper, job.pid)
            except (WorkerError, OSError):
                log.warning("не удалось остановить агента %s после потери lease", job.agent_name)
        await self._stop_scope(job, "lease_lost")
        mark_finished(job.agent_dir)
        await asyncio.to_thread(self._discard_overlay, job)
        self.active.pop(job.job_id, None)
        log.warning("задача %s потеряла lease (%s) — процесс остановлен", job.job_id, reason)

    async def _restart(self, api: RoyApi, job: ActiveJob) -> None:
        await self._stop_process(job, "restart")
        job.restarts += 1
        prompt = continuation_prompt(job.original_prompt)
        write_prompt(job.prompt_file, prompt)
        job.report_seen = job.report_file.exists()
        job.started_at = self.clock()
        job.last_progress_at = self.clock()
        job.last_log_size, job.last_log_mtime = 0, 0.0
        job.heartbeat_failures = 0
        try:
            pid, cgroup = await asyncio.to_thread(self.launcher, job)
        except Exception as exc:  # noqa: BLE001
            log.warning("рестарт %s не удался: %s", job.agent_name, type(exc).__name__)
            await self._fail(api, job, "restart_failed")
            return
        job.pid = pid
        job.cgroup = cgroup
        # Успешная остановка относилась к предыдущему экземпляру этого unit.
        job.scope_stopped = False
        if pid is None:
            await self._fail(api, job, "restart_no_pid")
            return
        await asyncio.to_thread(write_job_manifest, job)
        await self._heartbeat(api, job, force=True)

    async def _cleanup(self, now: float) -> None:
        if self._last_cleanup and now - self._last_cleanup < 3600:
            return
        self._last_cleanup = now
        layers = overlay_layer_root(self.config)
        active_dirs = {job.agent_dir for job in self.active.values()}
        controller = self.scope_controller

        def cleanup() -> list[str]:
            pending = controller.active_scopes() if controller is not None else None

            def preserve(directory: Path) -> bool:
                if directory in active_dirs:
                    return True
                manifest = read_job_manifest(directory)
                if not manifest or not manifest.get("cgroup"):
                    return False
                name = manifest.get("agent_name")
                return pending is None or not isinstance(name, str) or scope_unit(name) in pending

            return cleanup_expired(
                work_root=self.config.work_root,
                dirprefix=self.config.dirprefix,
                base_dir=self.config.base_dir,
                retention_days=self.config.retention_days,
                now=now,
                layer_root=str(layers),
                preserve=preserve,
            )

        removed = await asyncio.to_thread(cleanup)
        if removed:
            log.info("удалены просроченные копии: %s", ", ".join(removed))
        reaped = await asyncio.to_thread(
            roy_overlay.reap_garbage_mounts,
            work_root=self.config.work_root,
            dirprefix=self.config.dirprefix,
            layer_root=layers,
            active=[job.agent_dir for job in self.active.values()],
        )
        if reaped:
            log.info("реапер убрал мусорные overlay: %s", ", ".join(reaped))


def _epoch(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any, *, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, *, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _home_quota_exceeded(directory: Path, quota: int) -> bool:
    home = Path(directory, ".home")
    if not home.is_dir():
        return False
    return directory_size(home, limit=quota) >= quota


def limits_summary(limits: WorkerLimits) -> dict[str, Any]:
    return {
        "ram_per_agent_mb": limits.ram_per_agent_mb,
        "ram_reserve_mb": limits.ram_reserve_mb,
        "cpu_per_agent": limits.cpu_per_agent,
        "cpu_reserve": limits.cpu_reserve,
        "disk_per_agent_gb": limits.disk_per_agent_gb,
        "disk_reserve_gb": limits.disk_reserve_gb,
        "load_headroom": limits.load_headroom,
        "hard_cap": limits.hard_cap,
        "min_agents": limits.min_agents,
    }


def dry_run(config: WorkerConfig, limits: WorkerLimits | None = None) -> dict[str, Any]:
    limits = limits or config.limits or WorkerLimits.from_env()
    snapshot = measure_resources(config.work_root)
    gate = resource_gate(
        snapshot, 0, limits, configured_max=config.configured_max_agents,
        memory_ceiling_mb=config.memory_ceiling_mb(),
        cpu_ceiling=config.cpu_ceiling(),
    )
    return {
        "node": config.node_name,
        "zones": list(config.zones),
        "resources": snapshot.claim_fields(),
        "limits": limits_summary(limits),
        "gate": {
            "ok": gate.ok,
            "reason": gate.reason,
            "max_agents": gate.max_agents,
        },
        "cgroups": config.use_cgroups,
        "require_cgroups": config.require_cgroups,
        "memory_max": config.memory_max,
        "cpu_quota": config.cpu_quota,
        "roy_bin": config.roy_bin,
        "base_dir": config.base_dir,
        "light_slots": config.light_slots,
        "light_model_concurrency": config.light_model_concurrency,
        "overlay": config.overlay,
        "overlay_root": str(overlay_layer_root(config)),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="воркер мастер-роя swarmdeck (CHI1)")
    parser.add_argument("--once", action="store_true", help="один цикл и выход")
    parser.add_argument("--dry-run", action="store_true", help="показать ресурсы и гейт без сети")
    parser.add_argument("--print-config", action="store_true", help="показать конфигурацию без секретов")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        config = WorkerConfig.from_env(require_token=not (args.dry_run or args.print_config))
    except WorkerError as exc:
        print(f"roy-worker: {exc}", file=sys.stderr)
        return 2
    if args.print_config:
        print(
            json.dumps(
                {
                    "api_base": config.api_base,
                    "node": config.node_name,
                    "zones": list(config.zones),
                    "work_root": config.work_root,
                    "base_dir": config.base_dir,
                    "dirprefix": config.dirprefix,
                    "max_agents": config.configured_max_agents,
                    "model_default": config.effective_default_model(),
                    "limits": limits_summary(config.limits or WorkerLimits()),
                    "memory_max": config.memory_max,
                    "cpu_quota": config.cpu_quota,
                    "cgroups": config.use_cgroups,
                    "require_cgroups": config.require_cgroups,
                    "light_slots": config.light_slots,
                    "light_model_concurrency": config.light_model_concurrency,
                    "overlay": config.overlay,
                    "overlay_root": str(overlay_layer_root(config)),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.dry_run:
        try:
            print(json.dumps(dry_run(config), ensure_ascii=False, indent=2))
        except WorkerError as exc:
            print(f"roy-worker: {exc}", file=sys.stderr)
            return 2
        return 0
    # Local import: the fallback module imports Worker itself (avoids a cycle).
    from swarmdeck.services.roy_worker_fallback import ModelFallbackWorker

    worker = ModelFallbackWorker(config)

    async def runner() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, worker.request_stop)
            except (NotImplementedError, RuntimeError):
                pass
        await worker.run(once=args.once)

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
