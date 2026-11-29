"""Проверка данных Telegram Login Widget: подпись токеном бота, свежесть, только владелец."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from swarmdeck.wire.errors import ErrorCode, SwarmError

MAX_AGE_SECONDS = 86400  # официальная рекомендация Telegram: auth_date не старше суток


@dataclass(frozen=True)
class TelegramLoginConfig:
    bot_token: str
    owner_tg_id: int

    def __repr__(self) -> str:  # токен бота не попадает в логи
        return f"TelegramLoginConfig(owner_tg_id={self.owner_tg_id})"


def verify_login(data: Mapping[str, str], config: TelegramLoginConfig, *, now: datetime) -> None:
    """Поднимает `unauthenticated` при любом несоответствии; причина наружу не уточняется."""
    fail = SwarmError(ErrorCode.unauthenticated)
    presented = data.get("hash")
    if not isinstance(presented, str) or "id" not in data or "auth_date" not in data:
        raise fail
    check = "\n".join(f"{key}={data[key]}" for key in sorted(data) if key != "hash")
    secret = hashlib.sha256(config.bot_token.encode("utf-8")).digest()
    expected = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(
        expected.encode(), presented.encode("utf-8", errors="replace")
    ):  # байты: не-ASCII в `hash` — отказ, а не TypeError
        raise fail
    try:
        auth_date, user_id = int(data["auth_date"]), int(data["id"])
    except ValueError:
        raise fail from None
    if user_id != config.owner_tg_id or not 0 <= now.timestamp() - auth_date <= MAX_AGE_SECONDS:
        raise fail


def telegram_fingerprint(data: Mapping[str, str]) -> str:
    """Отпечаток принятого входа: один и тот же подписанный набор данных второй раз не принимается (повтор перехваченного входа)."""
    return hashlib.sha256(
        "\n".join(f"{key}={data[key]}" for key in sorted(data)).encode("utf-8")
    ).hexdigest()
