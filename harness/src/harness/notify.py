"""Уведомление владельцу о фатальной остановке (T-34). Токен и chat id — из файла 600, не печатаются."""

from __future__ import annotations

import json
import urllib.request
from typing import Protocol

from harness.config import ConfigError, read_secret_file


class Notifier(Protocol):
    def send(self, text: str) -> bool:
        """`True` — отправлено. Сбой отправки не должен падать исключением наружу."""


class NullNotifier:
    def send(self, text: str) -> bool:
        return False


class TelegramNotifier:
    """Реальная отправка через Bot API. В тестах не используется (там — заглушка `Notifier`)."""

    def __init__(self, key_file: str, *, timeout: float = 10.0) -> None:
        secrets = read_secret_file(key_file)
        token, chat = secrets.get("TELEGRAM_BOT_TOKEN"), secrets.get("TELEGRAM_CHAT_ID")
        if not token or not chat:
            raise ConfigError(f"в {key_file} нужны TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
        self._token, self._chat, self._timeout = token, chat, timeout

    def send(self, text: str) -> bool:
        body = json.dumps({"chat_id": self._chat, "text": text[:3500]}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/sendMessage", data=body, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 — фиксированный хост
                return 200 <= resp.status < 300
        except Exception:  # noqa: BLE001 — токен может быть в тексте исключения: наружу не отдаём
            return False


def fatal_message(session_id: str, reason: str, step: int, usd: float) -> str:
    """Текст без секретов, страниц и содержимого файлов: сессия, причина, шаг, как продолжить."""
    return (
        f"harness: фатальная остановка\nсессия: {session_id}\nпричина: {reason}\n"
        f"шаг: {step}, потрачено: {usd:.4f} USD\nпродолжить: harness run --resume {session_id}"
    )
