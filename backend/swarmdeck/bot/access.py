"""Доступ: кто владелец. Полномочия определяет сервер по настроенным id, а не клиент и не подпись/username (AC08-01/02)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum


class Verdict(StrEnum):
    owner = "owner"  # выполнять
    refuse = "refuse"  # ответить коротким отказом (например, группа, где команды не принимаются)
    silent = "silent"  # не отвечать вовсе: чужой не должен узнать, что бот существует и кто владелец


@dataclass(frozen=True)
class BotSettings:
    owner_user_id: int
    owner_chat_id: int  # личный чат владельца с ботом


@dataclass(frozen=True)
class Incoming:
    """Минимум от update, нужный для решения о доступе; всё остальное бот не использует."""

    update_id: int
    kind: str  # message | callback_query | edited_message | channel_post | other
    chat_id: int | None
    chat_type: str | None  # private | group | supergroup | channel
    user_id: int | None
    is_bot: bool = False
    sender_chat_id: int | None = None  # сообщение «от имени чата/канала»
    is_anonymous_admin: bool = False


_EXECUTABLE = frozenset({"message", "callback_query"})  # правка и посты каналов не исполняются как новые команды (→ п. B39)
_GROUPS = frozenset({"group", "supergroup"})


def authorize(update: Incoming, settings: BotSettings) -> Verdict:
    if update.kind not in _EXECUTABLE or update.user_id is None or update.chat_id is None:
        return Verdict.silent
    if update.is_bot or update.sender_chat_id is not None or update.is_anonymous_admin:
        return Verdict.silent  # анонимный админ, канал и боты — не владелец
    if update.chat_type == "private":
        is_owner = update.chat_id == settings.owner_chat_id and update.user_id == settings.owner_user_id
        return Verdict.owner if is_owner else Verdict.silent
    if update.chat_type in _GROUPS:
        return Verdict.refuse  # админ разрешённой группы — отказ: команды принимаются только в личном чате владельца
    return Verdict.silent


@dataclass
class StrangerLedger:
    """Агрегированный аудит чужих обращений: первое за сутки даёт одну запись, дальше — только счётчик; id не хранятся."""

    counts: dict[date, int] = field(default_factory=dict)

    def record(self, today: date) -> bool:
        """True — это первое чужое обращение за эти сутки (нужна одна запись аудита)."""
        first = today not in self.counts
        self.counts[today] = self.counts.get(today, 0) + 1
        return first
