"""Находки парсеров предложений (`all-finds.jsonl`) для API и бота — только чтение.

Парсеры пишут JSONL в `researchers/sources/parsers/out/`, свод — `all-finds.jsonl`.
Наружу отдаются только публичные поля; `title`, `what_free` и `excerpt`
дополнительно чистятся `dontdo.guards.secrets.redact_text` (B6/B7). Для
`source_type=mail` полная пара `email:pass` маскируется (`lo***@gmail.com:•••`):
в файле она остаётся для бота полных ключей, в API — нет.

Файл в git не лежит: на проде свод — `/var/lib/swarmdeck/parsers/all-finds.jsonl`
(`SWARMDECK_PARSERS_FINDS`), в dev — каталог кода.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from dontdo.guards.secrets import redact_text

REPO_ROOT = Path(__file__).resolve().parents[3]
STABLE_FINDS_PATH = Path("/var/lib/swarmdeck/parsers/all-finds.jsonl")

_PUBLIC_FIELDS = (
    "id", "source_type", "source_id", "url", "title", "what_free",
    "gate", "value_guess", "collector", "found_at", "smtp", "imap",
)

_EMAIL = r"(?P<local>[A-Za-z0-9._%+\-]+)@(?P<domain>[A-Za-z0-9.\-]+\.[A-Za-z]{2,})"
# Пара «ящик + секрет»: разделитель «:», «;» или пробел — значения не важны.
_EMAIL_PAIR_RE = re.compile(_EMAIL + r"\s*[:;]?\s*(?P<password>\S+)")
_EMAIL_RE = re.compile(_EMAIL)

MASKED_PASSWORD = "•••"

_CACHE: dict[str, Any] = {"key": None, "rows": []}


def _candidates() -> list[Path]:
    raw = os.environ.get("SWARMDECK_PARSERS_FINDS", "").strip()
    if raw:
        # Явный путь из env — единственный: подменять его файлом из каталога
        # кода нельзя (иначе тесты и dev читают не тот свод, а опечатка в
        # конфиге остаётся незамеченной).
        return [Path(raw)]
    return [
        STABLE_FINDS_PATH,
        REPO_ROOT / "researchers" / "sources" / "parsers" / "out" / "all-finds.jsonl",
        REPO_ROOT / "researchers" / "parsers" / "out" / "all-finds.jsonl",
        Path("/srv/swarmdeck/current/app/researchers/sources/parsers/out/all-finds.jsonl"),
        Path("/srv/swarmdeck/current/app/researchers/parsers/out/all-finds.jsonl"),
    ]


def findings_path() -> Path | None:
    for candidate in _candidates():
        if candidate.is_file():
            return candidate
    return None


def _text(row: dict[str, Any], field: str) -> str:
    value = row.get(field)
    return "" if value is None else str(value)


def _mask_address(local: str, domain: str) -> str:
    return f"{local[:2]}***@{domain}"


def mask_mail_value(value: str) -> str:
    """Маска пары ящик:пароль для `source_type=mail`.

    Оставляет локальную часть (2 символа) и домен, пароль скрывает целиком —
    для `email:pass` и для `email pass`. Полная пара остаётся в файле.
    """
    if not value:
        return ""

    def _pair(match: re.Match[str]) -> str:
        return f"{_mask_address(match.group('local'), match.group('domain'))}:{MASKED_PASSWORD}"

    masked, count = _EMAIL_PAIR_RE.subn(_pair, value)
    if count:
        return masked
    return _EMAIL_RE.sub(lambda m: _mask_address(m.group("local"), m.group("domain")), value)


def _public(row: dict[str, Any]) -> dict[str, Any] | None:
    try:
        item: dict[str, Any] = {field: _text(row, field) for field in _PUBLIC_FIELDS}
    except (TypeError, ValueError):
        return None
    if not item["id"] and not item["url"]:
        return None
    item["credentials_in_post"] = bool(row.get("credentials_in_post"))
    excerpt = row.get("excerpt")
    if not isinstance(excerpt, str):
        excerpt = ""
    if item["source_type"] == "mail":
        # Пара живёт в what_free и в excerpt: маскируем оба, не надеясь только
        # на эвристику redact_text (пароль без цифр она пропустит).
        item["what_free"] = mask_mail_value(item["what_free"])
        excerpt = mask_mail_value(excerpt)
    # Парсер уже режет известные форматы ключей; здесь вторая линия защиты —
    # ключи, пары «ящик + секрет» и слово «пароль» со значением в любой строке.
    item["title"] = redact_text(item["title"][:400])[0][:200]
    item["what_free"] = redact_text(item["what_free"][:400])[0][:200]
    item["excerpt"] = redact_text(excerpt[:400])[0][:400]
    return item


# Порядок выдачи: сначала ценное, внутри — свежее. Каталоги (freetier) —
# карта «где вообще есть free tier», а не событие, поэтому при равной
# ценности уходят ниже динамических источников (TG/форумы/RSS/…).
_VALUE_RANK = {"high": 3, "medium": 2, "low": 1}
_CATALOG_SOURCES = {"freetier", "discover"}


def _sort_key(row: dict[str, Any]) -> tuple[int, int, str]:
    return (
        _VALUE_RANK.get(row["value_guess"], 0),
        0 if row["source_type"] in _CATALOG_SOURCES else 1,
        row["found_at"],
    )


def _load(path: Path) -> list[dict[str, Any]]:
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if _CACHE["key"] == key:
        return _CACHE["rows"]
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                item = _public(row)
                if item is not None:
                    rows.append(item)
    # Свод дописывается и сливается из нескольких файлов: порядок строк в файле
    # не гарантирует порядок находок. Сначала high → medium → low (чтобы
    # офферы из TG/форумов не тонули под свежими RSS-новостями), внутри —
    # по `found_at`; каталог freetier при равной ценности идёт после событий.
    rows.sort(key=_sort_key, reverse=True)
    _CACHE["key"] = key
    _CACHE["rows"] = rows
    return rows


def _meta(path: Path | None) -> dict[str, Any]:
    """Путь, mtime и возраст свода — чтобы панель видела, что файл не обновлялся."""
    if path is None:
        return {"path": None, "mtime": None, "age_s": None}
    try:
        stat = path.stat()
    except OSError:
        return {"path": str(path), "mtime": None, "age_s": None}
    return {
        "path": str(path),
        "mtime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime)),
        "age_s": max(0, int(time.time() - stat.st_mtime)),
    }


def query(limit: int = 50, offset: int = 0, source: str | None = None,
          q: str | None = None, gate: str | None = None,
          value_guess: str | None = None,
          only_credentials: bool = False) -> dict[str, Any]:
    path = findings_path()
    if path is None:
        return {"configured": False, "total": 0, "items": [],
                "path": None, "mtime": None, "age_s": None}
    rows = _load(path)
    if source:
        needle = source.strip().lower()
        rows = [
            row for row in rows
            if needle in row["source_type"].lower() or needle in row["collector"].lower()
        ]
    if q:
        needle = q.strip().lower()
        rows = [
            row for row in rows
            if needle in row["title"].lower()
            or needle in row["what_free"].lower()
            or needle in row["excerpt"].lower()
        ]
    if gate:
        wanted = gate.strip()
        rows = [row for row in rows if row["gate"] == wanted]
    if value_guess:
        wanted = value_guess.strip()
        rows = [row for row in rows if row["value_guess"] == wanted]
    if only_credentials:
        rows = [row for row in rows if row["credentials_in_post"]]
    total = len(rows)
    start = max(0, offset)
    size = max(1, min(limit, 200))
    return {
        "configured": True,
        "total": total,
        "items": rows[start:start + size],
        **_meta(path),
    }


def summary() -> dict[str, Any]:
    path = findings_path()
    if path is None:
        return {"configured": False, "total": 0, "by_source": {},
                "credentials_in_post": 0,
                "path": None, "mtime": None, "age_s": None}
    rows = _load(path)
    by_source: dict[str, int] = {}
    for row in rows:
        by_source[row["source_type"]] = by_source.get(row["source_type"], 0) + 1
    return {
        "configured": True,
        "total": len(rows),
        "by_source": by_source,
        "credentials_in_post": sum(1 for row in rows if row["credentials_in_post"]),
        **_meta(path),
    }