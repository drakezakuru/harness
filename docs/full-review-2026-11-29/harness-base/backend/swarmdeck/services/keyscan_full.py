"""Полные ключи keyscan для владельца: журнал + значения из файлов сканера.

Отличие от `keyscan_view`: тот отдаёт только маскированные значения и хвост
файла, потому что публичная выдача не должна содержать секретов (→ п. B6).
Здесь владелец явно попросил обратный режим: полное значение ключа, любой
провайдер, фильтры и выгрузка целиком.

Безопасность:
  * роут обязан требовать аутентификацию (тот же `authenticate`, что у панели);
  * наружу ничего не кэшируется (`Cache-Control: no-store`);
  * значения берутся из файлов сканера с правами 600, в журнале их нет.

Данные:
  * журнал — `/opt/keyscan/findings.jsonl` (путь переопределяется
    `SWARMDECK_KEYSCAN_FINDINGS`);
  * полные значения — `*.md` в `SWARMDECK_KEYSCAN_FULL_DIRS`
    (по умолчанию `/opt/keyscan/found:/etc/swarmdeck/secrets/keyscan/found`),
    сопоставление по sha256(ключ) → строка журнала.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import threading
import time
from typing import Any

FINDINGS_PATH = os.environ.get("SWARMDECK_KEYSCAN_FINDINGS", "/opt/keyscan/findings.jsonl")
FULL_DIRS = os.environ.get(
    "SWARMDECK_KEYSCAN_FULL_DIRS",
    "/opt/keyscan/found:/etc/swarmdeck/secrets/keyscan/found",
).split(":")

USABLE_STATUSES = ("live", "live-limited", "no-funds", "live-unprobed")

_lock = threading.Lock()
_cache: dict[str, Any] = {"journal_mtime": None, "full_mtime": None,
                          "rows": [], "full": {}}


def _dirs_mtime() -> float:
    stamp = 0.0
    for directory in FULL_DIRS:
        try:
            stamp = max(stamp, os.path.getmtime(directory))
            for path in glob.glob(os.path.join(directory, "*.md")):
                stamp = max(stamp, os.path.getmtime(path))
        except OSError:
            continue
    return stamp


def _load_full() -> dict[tuple[str, str], str]:
    """(провайдер, sha256) → полный ключ. Читается из файлов, кэш по mtime."""
    full: dict[tuple[str, str], str] = {}
    for directory in FULL_DIRS:
        for path in glob.glob(os.path.join(directory, "*.md")):
            provider = os.path.basename(path)[:-3]
            try:
                handle = open(path, encoding="utf-8", errors="replace")
            except OSError:
                continue
            with handle:
                for line in handle:
                    if not line.startswith("| `"):
                        continue
                    parts = line.split("`")
                    if len(parts) < 2:
                        continue
                    key = parts[1]
                    if not key:
                        continue
                    digest = hashlib.sha256(key.encode()).hexdigest()
                    full[(provider, digest)] = key
    return full


def _load_rows() -> list[dict[str, Any]]:
    if not os.path.exists(FINDINGS_PATH):
        return []
    rows: list[dict[str, Any]] = []
    try:
        with open(FINDINGS_PATH, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def _refresh() -> tuple[list[dict[str, Any]], dict[tuple[str, str], str]]:
    with _lock:
        try:
            journal_mtime = os.path.getmtime(FINDINGS_PATH)
        except OSError:
            journal_mtime = None
        full_mtime = _dirs_mtime()
        if journal_mtime != _cache["journal_mtime"]:
            _cache["rows"] = _load_rows()
            _cache["journal_mtime"] = journal_mtime
        if full_mtime != _cache["full_mtime"]:
            _cache["full"] = _load_full()
            _cache["full_mtime"] = full_mtime
        return _cache["rows"], _cache["full"]


def providers() -> list[str]:
    rows, _ = _refresh()
    return sorted({str(row.get("provider") or "?") for row in rows})


def query(
    *,
    provider: str | None = None,
    status: str | None = None,
    usable_only: bool = False,
    with_full: bool = True,
    limit: int = 200,
    offset: int = 0,
    newest_first: bool = True,
) -> dict[str, Any]:
    """Выборка по журналу с полными значениями.

    `limit` ограничивает выдачу, но `total` показывает, сколько всего подходит
    под фильтр — чтобы можно было листать по offset.
    """
    rows, full = _refresh()
    wanted_provider = (provider or "").strip().lower()
    wanted_status = (status or "").strip().lower()

    selected: list[dict[str, Any]] = []
    for row in rows:
        valid = str(row.get("valid") or "")
        prov = str(row.get("provider") or "")
        if wanted_provider and prov.lower() != wanted_provider:
            continue
        if wanted_status and valid.lower() != wanted_status:
            continue
        if usable_only and valid not in USABLE_STATUSES:
            continue
        digest = str(row.get("sha256") or "")
        key = full.get((prov, digest))
        if with_full and not key:
            # Значение не нашлось (файл вычищен или ключ из другого каталога) —
            # пропускаем: в выдаче «полных ключей» пустышка бесполезна.
            continue
        item = {
            "ts": str(row.get("ts") or ""),
            "provider": prov,
            "valid": valid,
            "endpoint": str(row.get("endpoint") or ""),
            "source": str(row.get("source") or ""),
            "masked": str(row.get("masked") or ""),
        }
        if with_full:
            item["key"] = key
        selected.append(item)

    selected.sort(key=lambda item: item["ts"], reverse=newest_first)
    total = len(selected)
    limit = max(1, min(int(limit), 5000))
    offset = max(0, int(offset))
    page = selected[offset: offset + limit]

    providers_count: dict[str, int] = {}
    for item in selected:
        providers_count[item["provider"]] = providers_count.get(item["provider"], 0) + 1

    return {
        "schema_version": "0.2",
        "configured": bool(rows),
        "total": total,
        "offset": offset,
        "limit": limit,
        "providers": dict(sorted(providers_count.items(), key=lambda kv: -kv[1])),
        "items": page,
    }


def summary() -> dict[str, Any]:
    """Счётчики по статусам и провайдерам без выдачи ключей — для быстрого обзора."""
    rows, full = _refresh()
    by_status: dict[str, int] = {}
    by_provider: dict[str, int] = {}
    full_available = 0
    for row in rows:
        valid = str(row.get("valid") or "?")
        prov = str(row.get("provider") or "?")
        by_status[valid] = by_status.get(valid, 0) + 1
        by_provider[prov] = by_provider.get(prov, 0) + 1
        if (prov, str(row.get("sha256") or "")) in full:
            full_available += 1
    return {
        "schema_version": "0.2",
        "records": len(rows),
        "with_full_key": full_available,
        "by_status": dict(sorted(by_status.items(), key=lambda kv: -kv[1])),
        "by_provider": dict(sorted(by_provider.items(), key=lambda kv: -kv[1])),
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
