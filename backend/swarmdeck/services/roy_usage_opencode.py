"""Расход из локальной БД opencode: единственный источник точных токенов.

`agent.log` — текстовый вывод TUI, счётчиков в нём нет (проверено на прогоне a14:
0 записей на 282 КБ лога). opencode хранит usage в своей SQLite:

    <agent_dir>/.home/.local/share/opencode/opencode.db
    таблица message, колонка data (JSON):
      {"role": "assistant", "tokens": {"input": N, "output": N,
                                       "reasoning": N, "cache": {"read": N}}}

Модель пишется только в user-сообщениях сессии, поэтому берём её оттуда.
Режим «мышления» opencode хранит в `session.model` (`{"id": ..., "variant": "high"}`),
а не в сообщениях; читаем его отдельно и только как подсказку — если там пусто,
`roy_budget_client` подставляет настроенный вариант роли.

Модуль не знает про БД приложения: возвращает `TokenRecord`, запись делает
`roy_economy.record_usage`. Чтение — только на чтение (`mode=ro`), файл может
быть занят работающим opencode: SQLite допускает параллельное чтение.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from swarmdeck.services.roy_economy import TokenRecord

#: Путь внутри домашнего каталога агента.
DB_RELATIVE = ".home/.local/share/opencode/opencode.db"
#: Ограничение на число сообщений за один разбор (защита от гигантских БД).
MAX_MESSAGES = 20_000


def database_path(agent_dir: str | os.PathLike[str]) -> Path:
    """Путь к БД opencode агента."""
    return Path(agent_dir) / DB_RELATIVE


def _session_reasoning(conn: sqlite3.Connection) -> str | None:
    """Режим «мышления» из `session.model` — единственное место, куда opencode его пишет.

    У `--variant` opencode подставляет `"default"`, когда режим не задан явно: это не
    режим, а его отсутствие, поэтому такое значение не возвращаем — иначе в ledger
    попало бы «default» вместо реального `high` из настроек роли.
    """
    try:
        rows = conn.execute("SELECT model FROM session LIMIT 50").fetchall()
    except sqlite3.Error:
        return None  # старая схема без колонки model — не повод терять расход
    for (raw,) in rows:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        variant = payload.get("variant") if isinstance(payload, dict) else None
        if isinstance(variant, str) and variant.strip() and variant != "default":
            return variant.strip()[:64]
    return None


def _agent_model(conn: sqlite3.Connection) -> str | None:
    """Модель агента: opencode пишет её в user-сообщениях, не в assistant."""
    for (raw,) in conn.execute("SELECT data FROM message ORDER BY rowid LIMIT 50"):
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if message.get("role") != "user":
            continue
        model = (message.get("model") or {}).get("modelID")
        if model:
            return str(model)
    return None


def records_from_opencode_db(
    agent_dir: str | os.PathLike[str],
    *,
    job_id: uuid.UUID | None = None,
    wave_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    agent: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
) -> list[TokenRecord]:
    """Все факты расхода агента из `opencode.db`.

    `event_key` — id сообщения: повторный разбор той же БД не создаёт дублей
    (`ON CONFLICT (source, event_key) DO NOTHING` в `roy_economy.record_usage`).
    """
    path = database_path(agent_dir)
    if not path.is_file():
        return []
    uri = f"file:{path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT id, time_created, data FROM message "
            "WHERE data LIKE '%\"tokens\"%' ORDER BY rowid LIMIT ?",
            (MAX_MESSAGES,),
        ).fetchall()
        chosen_model = model or _agent_model(conn)
        # Вариант вызова из БД; аргумент сильнее — вызывающий знает настройку задачи.
        chosen_reasoning = reasoning or _session_reasoning(conn)
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    records: list[TokenRecord] = []
    for message_id, created_ms, raw in rows:
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        tokens = payload.get("tokens") or {}
        tokens_in = int(tokens.get("input") or 0)
        tokens_out = int(tokens.get("output") or 0)
        cache_read = int((tokens.get("cache") or {}).get("read") or 0)
        if not (tokens_in or tokens_out or cache_read):
            continue
        observed = (
            datetime.fromtimestamp(created_ms / 1000, tz=UTC)
            if isinstance(created_ms, int) and created_ms > 0
            else datetime.now(UTC)
        )
        records.append(
            TokenRecord(
                source="opencode",
                event_key=str(message_id),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cache_read=cache_read,
                observed_at=observed,
                job_id=job_id,
                wave_id=wave_id,
                owner_id=owner_id,
                agent=agent,
                model=(payload.get("model") or {}).get("modelID") or chosen_model,
                cost_usd=None,
                reasoning=chosen_reasoning,
            )
        )
    return records


def usage_totals(records: list[TokenRecord]) -> dict[str, Any]:
    """Сводка для логов и отчётов (без обращения к БД)."""
    return {
        "calls": len(records),
        "tokens_in": sum(r.tokens_in for r in records),
        "tokens_out": sum(r.tokens_out for r in records),
        "cache_read": sum(r.cache_read for r in records),
    }
