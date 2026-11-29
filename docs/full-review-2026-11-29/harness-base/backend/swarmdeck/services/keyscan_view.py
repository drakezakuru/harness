"""Чтение журнала находок keyscan (`findings.jsonl`) для API и бота — только чтение.

keyscan (researchers/scanners/keyscan) пишет на VPS `/opt/keyscan/findings.jsonl`: одна
JSON-строка на находку, поля `ts, provider, masked, sha256, valid, source`. Сырых ключей
в файле нет по контракту сканера (B6/B7), поэтому отдавать наружу можно только эти же поля;
`sha256` (отпечаток ключа, → п. B50) наружу не уходит — он нужен только самому сканеру
и почтальону для дедупликации.

Хранилище не дублируется: это тот самый файл, который пишет keyscan; бэкенд его только читает.
"""

from __future__ import annotations

import json
import os
from typing import Any

# Путь можно переопределить в тестах/на другом хосте; на проде — файл keyscan.
FINDINGS_PATH = os.environ.get("SWARMDECK_KEYSCAN_FINDINGS", "/opt/keyscan/findings.jsonl")

# Статусы, при которых ключ реально можно использовать (совпадает с NOTIFY_STATUSES почтальона).
USABLE_STATUSES = ("live", "live-limited", "no-funds", "live-unprobed")

_PUBLIC_FIELDS = ("ts", "provider", "masked", "valid", "source")

# Окно чтения с хвоста файла: строка находки ≤ ~500 байт, окно покрывает месяцы работы сканера.
_WINDOW_BYTES = 2_000_000


def _public(row: dict[str, Any]) -> dict[str, str] | None:
    """Только публичные строковые поля; битая запись (нет провайдера/маски/статуса) пропускается."""
    try:
        item = {field: str(row[field]) for field in _PUBLIC_FIELDS}
    except (KeyError, TypeError):
        return None
    return item


def read_window(path: str | None = None, *, max_bytes: int = _WINDOW_BYTES) -> tuple[list[dict[str, str]], bool]:
    """Хвост журнала (новые первыми) и признак «файл есть».

    Битые строки пропускаются молча (формат jsonl допускает обрыв последней строки
    при падении писателя); файл целиком в память не читается — только хвост `max_bytes`.
    Путь по умолчанию — модульный `FINDINGS_PATH` (переопределяется окружением/тестами).
    """
    path = path or FINDINGS_PATH
    if not os.path.exists(path):
        return [], False
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - max_bytes))
            tail = handle.read()
    except OSError:
        return [], True
    rows: list[dict[str, str]] = []
    for raw in tail.splitlines():
        try:
            item = _public(json.loads(raw))
        except ValueError:
            continue
        if item is not None:
            rows.append(item)
    rows.reverse()
    return rows, True


def latest(rows: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    """Первые `limit` записей окна (оно уже новое-раньше)."""
    return rows[:limit]


def usable(rows: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    """Последние записи с рабочими статусами (живые могут быть старше хвоста «последних»)."""
    return [row for row in rows if row["valid"] in USABLE_STATUSES][:limit]


def count_by_status(rows: list[dict[str, str]]) -> dict[str, int]:
    """Счётчики по статусам для сводки (порядок не гарантирован — сортирует вызывающий)."""
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["valid"]] = counts.get(row["valid"], 0) + 1
    return counts
