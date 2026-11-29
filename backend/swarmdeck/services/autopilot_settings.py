"""Настройки автопилота: глобальные значения для очередей роёв.

Хранится одним JSON-объектом в `owner_settings`-подобной singleton-таблице. Не заводим новую таблицу ради
нескольких полей: настройки общие для установки, а не per-user (мульти-тенант отложен решением владельца).
Значения читаются сервисом `swarm-autopilot` через API и файл, чтобы изменение из панели вступало без перезапуска.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

MAX_PARALLEL = 4
DEFAULTS = {
    "enabled": True,
    "max_parallel": 2,
    "model": "ds/deepseek-v4.1-flash-1017",
    "retry_limit": 3,
    "model_restart": "ds/deepseek-v4.1-flash-1017",
    "max_agents_per_node": 3,
    "browser_max_contexts": 2,
    "waits_give_up_minutes": 30,
    # Браузер и ресурсы: раньше были зашиты в код, теперь настраиваются под мощность сервера.
    "browser_engine": "chrome",
    "browser_ram_mb": 512,
    "browser_cpu_millicores": 500,
    "browser_pids": 64,
    "browser_navigation_timeout_s": 30,
    "browser_settle_ms": 400,
    "browser_max_text_chars": 100000,
    "browser_max_artifact_mb": 20,
    "agent_ram_mb": 3072,
    "agent_cpu_percent": 100,
    "agent_home_quota_mb": 5120,
    "agent_log_mb": 100,
    "agent_log_files": 3,
    "agent_stop_grace_s": 90,
    "disk_reserve_gb": 20,
    "min_free_ram_mb": 512,
}


@dataclass(frozen=True)
class AutopilotSettings:
    enabled: bool = True
    max_parallel: int = 2
    model: str = "ds/deepseek-v4.1-flash-1017"
    retry_limit: int = 3
    model_restart: str = "ds/deepseek-v4.1-flash-1017"
    max_agents_per_node: int = 3
    browser_max_contexts: int = 2
    waits_give_up_minutes: int = 30
    browser_engine: str = "chrome"
    browser_ram_mb: int = 512
    browser_cpu_millicores: int = 500
    browser_pids: int = 64
    browser_navigation_timeout_s: int = 30
    browser_settle_ms: int = 400
    browser_max_text_chars: int = 100000
    browser_max_artifact_mb: int = 20
    agent_ram_mb: int = 3072
    agent_cpu_percent: int = 100
    agent_home_quota_mb: int = 5120
    agent_log_mb: int = 100
    agent_log_files: int = 3
    agent_stop_grace_s: int = 90
    disk_reserve_gb: int = 20
    min_free_ram_mb: int = 512

    def as_dict(self) -> dict:
        return asdict(self)


def _path() -> Path | None:
    raw = os.environ.get("SWARMDECK_AUTOPILOT_SETTINGS", "").strip()
    return Path(raw) if raw else None


def _clamp(data: dict) -> AutopilotSettings:
    def number(name: str, low: int, high: int) -> int:
        try:
            value = int(data.get(name, DEFAULTS[name]))
        except (TypeError, ValueError):
            value = int(DEFAULTS[name])
        return max(low, min(high, value))

    def text(name: str) -> str:
        value = str(data.get(name, DEFAULTS[name]) or "").strip()
        return value or str(DEFAULTS[name])

    return AutopilotSettings(
        enabled=bool(data.get("enabled", DEFAULTS["enabled"])),
        max_parallel=number("max_parallel", 1, MAX_PARALLEL),
        model=text("model"),
        retry_limit=number("retry_limit", 0, 10),
        model_restart=text("model_restart"),
        max_agents_per_node=number("max_agents_per_node", 1, 12),
        browser_max_contexts=number("browser_max_contexts", 1, 16),
        waits_give_up_minutes=number("waits_give_up_minutes", 5, 1440),
        browser_engine=text("browser_engine") if str(data.get("browser_engine", "chrome")) in {"chrome", "chromium"} else "chrome",
        browser_ram_mb=number("browser_ram_mb", 128, 8192),
        browser_cpu_millicores=number("browser_cpu_millicores", 100, 4000),
        browser_pids=number("browser_pids", 8, 1024),
        browser_navigation_timeout_s=number("browser_navigation_timeout_s", 5, 300),
        browser_settle_ms=number("browser_settle_ms", 0, 5000),
        browser_max_text_chars=number("browser_max_text_chars", 1000, 1000000),
        browser_max_artifact_mb=number("browser_max_artifact_mb", 1, 200),
        agent_ram_mb=number("agent_ram_mb", 256, 16384),
        agent_cpu_percent=number("agent_cpu_percent", 10, 800),
        agent_home_quota_mb=number("agent_home_quota_mb", 256, 51200),
        agent_log_mb=number("agent_log_mb", 10, 2000),
        agent_log_files=number("agent_log_files", 1, 10),
        agent_stop_grace_s=number("agent_stop_grace_s", 5, 600),
        disk_reserve_gb=number("disk_reserve_gb", 1, 500),
        min_free_ram_mb=number("min_free_ram_mb", 128, 16384),
    )


def load() -> AutopilotSettings:
    path = _path()
    if path is None or not path.is_file():
        return AutopilotSettings()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return AutopilotSettings()
    return _clamp(data if isinstance(data, dict) else {})


def save(values: dict) -> AutopilotSettings:
    """Слить присланные поля с текущими, проверить границы, записать атомарно (0600)."""
    current = load().as_dict()
    merged = {**current, **{key: value for key, value in values.items() if key in DEFAULTS}}
    settings = _clamp(merged)
    path = _path()
    if path is not None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(settings.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    return settings
