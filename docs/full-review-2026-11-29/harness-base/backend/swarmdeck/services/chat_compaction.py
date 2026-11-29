"""Компакция истории чата с Главным: вместо молчаливого лимита — сводка прежних сообщений.

Сводка хранится обычным ChatMessage с author='system' и маркером SUMMARY_MARKER в начале,
поэтому миграция не нужна. Откат — SWARMDECK_CHAT_COMPACTION=0 (возврат к HISTORY_LIMIT).
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Protocol

SUMMARY_MARKER = "[[сводка контекста]]"
REMAINING_RATIO = 0.20
KEEP_RECENT = 6
FETCH_LIMIT = 2000
DEFAULT_CONTEXT_TOKENS = 128_000

SUMMARY_PROMPT = (
    "Сожми переписку в рабочую сводку для продолжения диалога. Сохрани: принятые решения и их причины, "
    "открытые вопросы, имена задач/планов/файлов, ограничения владельца. Без вступлений, только сводка."
)


class _Row(Protocol):
    author: str
    content: str


def enabled() -> bool:
    return os.environ.get("SWARMDECK_CHAT_COMPACTION", "1").strip().lower() not in {"0", "false", "off", "no"}


def context_tokens() -> int:
    raw = os.environ.get("SWARMDECK_CHAT_CONTEXT_TOKENS", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_CONTEXT_TOKENS
    except ValueError:
        return DEFAULT_CONTEXT_TOKENS
    return value if value >= 1000 else DEFAULT_CONTEXT_TOKENS


def estimate_tokens(text: str) -> int:
    return len(text) // 3 + 1


def is_summary(row: _Row) -> bool:
    return row.author == "system" and row.content.startswith(SUMMARY_MARKER)


def since_last_summary(rows: Sequence[_Row]) -> list:
    """Строки в порядке времени; всё, что старше последней сводки, отбрасывается."""
    for index in range(len(rows) - 1, -1, -1):
        if is_summary(rows[index]):
            return list(rows[index:])
    return list(rows)


def needs_compaction(rows: Sequence[_Row], pending: str, system: str, window: int) -> bool:
    used = estimate_tokens(system) + estimate_tokens(pending) + sum(estimate_tokens(r.content) for r in rows)
    return window - used < window * REMAINING_RATIO and len(rows) > KEEP_RECENT


def split_for_compaction(rows: Sequence[_Row]) -> tuple[list, list]:
    return list(rows[:-KEEP_RECENT]), list(rows[-KEEP_RECENT:])


def summary_request(old: Sequence[_Row]) -> list[dict[str, str]]:
    lines = []
    for row in old:
        who = "владелец" if row.author == "owner" else "Главный" if row.author == "conductor" else "сводка"
        body = row.content[len(SUMMARY_MARKER):].strip() if is_summary(row) else row.content
        lines.append(f"{who}: {body}")
    return [{"role": "system", "content": SUMMARY_PROMPT}, {"role": "user", "content": "\n\n".join(lines)}]


def to_model_messages(rows: Sequence[_Row]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in rows:
        if is_summary(row):
            out.append({"role": "assistant", "content": "Сводка предыдущего контекста:\n" + row.content[len(SUMMARY_MARKER):].strip()})
        elif row.author != "system":
            out.append({"role": "user" if row.author == "owner" else "assistant", "content": row.content})
    return out
