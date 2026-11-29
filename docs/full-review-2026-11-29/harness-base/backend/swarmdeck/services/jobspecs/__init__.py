"""Автоподхват обработчиков планировщика из пакета `swarmdeck.services.jobspecs`.

Зачем: раньше каждый новый job требовал правки одного файла `services/jobs.py`
(23 регистрации в одной функции). Из-за этого агенты не могли добавлять задачи
без конфликта и «описывали» их в отчётах вместо кода.

Правило: модуль в `jobspecs/` объявляет:

    NAME = "waits_followup"
    SCHEDULE = {"kind": "cron", "timezone": "UTC", "expression": "*/5 * * * *"}
    NEEDS_NETWORK = False
    REQUIRES_OWNER = False        # нужен owner_id
    REQUIRES_CONDUCTOR = False    # нужен conductor_chat
    SWARM_ONLY = False            # подключать только в рабочем процессе

    def handler(ctx) -> Handler:
        async def run(job, due): ...

Зависимости приходят через `JobContext`, а не замыканием на аргументы `build_registry`.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

from swarmdeck.services.scheduler import JobSpec

log = logging.getLogger("swarmdeck.jobspecs")

PACKAGE = "swarmdeck.services.jobspecs"


@dataclass(frozen=True)
class JobContext:
    """Всё, что обработчику нужно от процесса. Поля опциональны — по флагам модуля."""

    sessionmaker: Any
    owner_id: Any = None
    conductor_chat: Any = None
    backup: Any = None
    retention: Any = None
    restore_test: Any = None
    swarm: bool = False
    extra: Mapping[str, Any] = field(default_factory=dict)


def discover_specs(ctx: JobContext) -> dict[str, JobSpec]:
    """Собрать обработчики из пакета. Ошибка в одном модуле не ломает остальные."""
    try:
        base = importlib.import_module(PACKAGE)
    except ModuleNotFoundError:
        return {}
    result: dict[str, JobSpec] = {}
    for info in pkgutil.iter_modules(base.__path__):
        if info.name.startswith("_") or info.ispkg:
            continue
        try:
            module = importlib.import_module(f"{PACKAGE}.{info.name}")
        except Exception:  # noqa: BLE001 — сломанный job не должен валить планировщик
            log.exception("job %s не загружен", info.name)
            continue
        if not _ready(module, ctx):
            continue
        name = str(getattr(module, "NAME", "") or info.name)
        factory = getattr(module, "handler", None)
        if factory is None:
            log.warning("job %s: нет функции handler", info.name)
            continue
        try:
            spec = factory(ctx)
        except Exception:  # noqa: BLE001
            log.exception("job %s: handler(ctx) упал", info.name)
            continue
        if spec is not None:
            result[name] = spec
    return result


def _ready(module: ModuleType, ctx: JobContext) -> bool:
    if getattr(module, "SWARM_ONLY", False) and not ctx.swarm:
        return False
    if getattr(module, "REQUIRES_OWNER", False) and ctx.owner_id is None:
        return False
    if getattr(module, "REQUIRES_CONDUCTOR", False) and ctx.conductor_chat is None:
        return False
    if getattr(module, "NEEDS_BACKUP", False) and ctx.backup is None:
        return False
    if getattr(module, "NEEDS_RETENTION", False) and ctx.retention is None:
        return False
    if getattr(module, "NEEDS_RESTORE_TEST", False) and ctx.restore_test is None:
        return False
    return True


def schedules() -> dict[str, dict[str, Any]]:
    """Расписания по умолчанию из модулей: `NAME -> SCHEDULE`."""
    result: dict[str, dict[str, Any]] = {}
    try:
        base = importlib.import_module(PACKAGE)
    except ModuleNotFoundError:
        return result
    for info in pkgutil.iter_modules(base.__path__):
        if info.name.startswith("_") or info.ispkg:
            continue
        try:
            module = importlib.import_module(f"{PACKAGE}.{info.name}")
        except Exception:  # noqa: BLE001
            continue
        name = str(getattr(module, "NAME", "") or info.name)
        schedule = getattr(module, "SCHEDULE", None)
        if isinstance(schedule, dict):
            result[name] = dict(schedule)
    return result
