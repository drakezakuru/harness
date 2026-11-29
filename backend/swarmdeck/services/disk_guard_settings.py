"""Настройки автоочистки диска: панель пишет JSON, сторож `disk-guard.sh` на хостах читает его.

Файл живёт вне БД намеренно: сторож запускается systemd-таймером без базы и должен уметь
прочитать пороги даже когда служба лежит. Значения валидируются здесь, а не в скрипте."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

SETTINGS_PATH = Path(os.environ.get("SWARMDECK_DISK_GUARD_JSON", "/etc/swarmdeck/disk-guard.json"))

DEFAULTS: dict[str, int] = {
    "clean_pct": 80,        # с какого заполнения начинать чистку
    "full_pct": 95,         # потолок: выше — новые агенты не запускаются
    "retention_days": 7,    # сколько держать рабочие каталоги роя с отчётом
    "keep_releases": 5,     # сколько свежих релизов панели держать
    "keep_backups": 7,      # сколько свежих дампов БД держать
    "workroy_max_gb": 100,  # жёсткий потолок /srv/work-roy
}

LIMITS: dict[str, tuple[int, int]] = {
    "clean_pct": (50, 94),
    "full_pct": (90, 99),
    "retention_days": (1, 90),
    "keep_releases": (1, 20),
    "keep_backups": (1, 30),
    "workroy_max_gb": (10, 1000),
}


class DiskGuardSettingsError(ValueError):
    """Значение вне допустимого диапазона (сообщение безопасно для клиента)."""


def load() -> dict[str, int]:
    """Слитые настройки: дефолты поверх того, что лежит в файле (битое поле игнорируется)."""
    values = dict(DEFAULTS)
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return values
    if not isinstance(raw, dict):
        return values
    for key, (lo, hi) in LIMITS.items():
        item = raw.get(key)
        if isinstance(item, int) and not isinstance(item, bool) and lo <= item <= hi:
            values[key] = item
    return values


def save(values: dict[str, Any]) -> dict[str, int]:
    """Проверяет каждое поле и атомарно переписывает файл; возвращает сохранённый набор."""
    cleaned: dict[str, int] = {}
    for key, (lo, hi) in LIMITS.items():
        item = values.get(key, DEFAULTS[key])
        if isinstance(item, bool) or not isinstance(item, int) or not lo <= item <= hi:
            raise DiskGuardSettingsError(f"{key}: целое от {lo} до {hi}")
        cleaned[key] = item
    if cleaned["clean_pct"] >= cleaned["full_pct"]:
        raise DiskGuardSettingsError("clean_pct должен быть строго меньше full_pct")
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_PATH)
    return cleaned


def usage_percent(path: str = "/") -> int:
    """Занятость раздела в процентах — для карточки панели."""
    stat = os.statvfs(path)
    total = stat.f_blocks * stat.f_frsize
    free = stat.f_bavail * stat.f_frsize
    if total <= 0:
        return 0
    return round((total - free) / total * 100)
