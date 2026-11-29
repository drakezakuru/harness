"""Безопасный вывод: HTML-экранирование, разрешённые ссылки, нарезка длинного текста, маски секретов (AC08-17/18/19)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from swarmdeck.bot.callbacks import MAX_BYTES

MESSAGE_LIMIT = 4096  # proposed: лимит текста сообщения Bot API; в плане помечен «сверять» — значение вынесено в параметр
BUTTON_TEXT_LIMIT = 64
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")  # и bidi: страница не должна переставлять буквы в названии
_ENTITY_TAIL = re.compile(r"&[#a-zA-Z0-9]{0,8}$")
MASK = "•"
# Человеческие названия видов согласования (C05). Общие для экрана бота и
# уведомлений из outbox — чтобы «принять патч» не звучало по-разному.
APPROVAL_KIND_RU = {
    "claim": "забрать оффер", "verify_run": "проверка моделей", "patch_accept": "принять патч",
    "deploy": "выкладка", "secret_export": "выдача секрета",
    "restore_reconcile": "сверка после восстановления", "restore_resume": "возобновление после восстановления",
    "revert": "откат", "journal_export": "выгрузка журнала",
    "telegram_publish": "публикация в Telegram", "telegram_configure": "настройка Telegram",
}


def esc(value: str) -> str:
    """Динамический текст: `&`, `<`, `>` экранируются, управляющие символы удаляются — разметка не исполняется."""
    cleaned = _CONTROL.sub("", value)
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def safe_url(url: str) -> str | None:
    """Только http(s) с хостом, без учётных данных; `javascript:`, `data:`, `file:`, `tg:` и прочее — нет."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    host = parts.hostname.lower()
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))


@dataclass(frozen=True)
class Button:
    text: str
    callback_data: str | None = None
    url: str | None = None

    def __post_init__(self) -> None:
        if (self.callback_data is None) == (self.url is None):
            raise ValueError("ровно одно из callback_data/url")
        if not 1 <= len(self.text) <= BUTTON_TEXT_LIMIT:
            raise ValueError("text")
        if self.callback_data is not None and not 1 <= len(self.callback_data.encode()) <= MAX_BYTES:
            raise ValueError("callback_data")
        if self.url is not None and safe_url(self.url) != self.url:
            raise ValueError("url")  # админка, javascript:, data:, file: и ссылки с учётными данными кнопкой не выводятся


def url_button(text: str, url: str) -> Button | None:
    """Кнопка-ссылка или `None`, если ссылка небезопасна."""
    cleaned = safe_url(url)
    return None if cleaned is None else Button(text, url=cleaned)


def chunk(text: str, *, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Нарезка текста на сообщения: каждая часть ПОСЛЕ экранирования ≤ `limit`; режем по строкам, длинную строку — по символам;
    сущность (`&amp;`) не разрезается, поэтому разметка не ломается. Каждая часть — готовый HTML-безопасный текст."""
    if limit < 16:
        raise ValueError("limit")
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        escaped = esc(line)
        while len(escaped) > limit:
            cut = limit
            tail = _ENTITY_TAIL.search(escaped[:cut])
            if tail is not None and tail.start() > 0:
                cut = tail.start()  # не оставляем в части обрубок сущности
            if current:
                parts.append(current)
                current = ""
            parts.append(escaped[:cut])
            escaped = escaped[cut:]
        candidate = escaped if not current else current + "\n" + escaped
        if len(candidate) <= limit:
            current = candidate
        else:
            parts.append(current)
            current = escaped
    if current or not parts:
        parts.append(current)
    return parts


def mask_secret(value: str) -> str:
    """Никогда полный ключ: длинный — маска и последние 4 символа, короткий — только маска без подсказки о длине."""
    if len(value) >= 16:
        return MASK * 4 + value[-4:]
    return MASK * 8


def safe_label(provider: str, credential_id: str) -> str:
    """Безопасная подпись ключа для экрана: провайдер и короткий id, без значения секрета."""
    return f"{esc(provider)} · {esc(credential_id[:8])}"
