"""Allowlist чатов/пользователей для роутинга провайдеров (L9-HERMES-PROVIDERS).

Миксин добавляет проверку допуска к scoped-реестру (`hermes_providers`) и не заменяет
существующие проверки: Telegram-доступ по-прежнему решает `swarmdeck.bot.access.authorize`
(владелец в личном чате, группы — отказ, чужие — молчание). Allowlist — дополнительное
сужение, а не расширение: пустой список запрещает всё (fail-closed), «пустой = все»
не бывает. Секреты и значения id в ошибки не попадают — только код причины.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


class AuthzError(PermissionError):
    """Доступ запрещён; `reason` — машинный код причины без пользовательских значений."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _ids(values: Iterable[int]) -> frozenset[int]:
    out: set[int] = set()
    for value in values:
        if type(value) is not int:
            raise AuthzError("invalid_allowlist")
        out.add(value)
    return frozenset(out)


@dataclass(frozen=True)
class Allowlist:
    """Разрешённые чаты и пользователи. Пустые множества — запрет, а не «все разрешены»."""

    chat_ids: frozenset[int] = frozenset()
    user_ids: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "chat_ids", _ids(self.chat_ids))
        object.__setattr__(self, "user_ids", _ids(self.user_ids))

    @classmethod
    def from_ids(cls, *, chat_ids: Iterable[int] = (), user_ids: Iterable[int] = ()) -> Allowlist:
        return cls(chat_ids=_ids(chat_ids), user_ids=_ids(user_ids))

    def allows_chat(self, chat_id: int | None) -> bool:
        return chat_id is not None and type(chat_id) is int and chat_id in self.chat_ids

    def allows_user(self, user_id: int | None) -> bool:
        return user_id is not None and type(user_id) is int and user_id in self.user_ids


class AuthzMixin:
    """Примесь для сервисов, роутящих запросы к провайдерам от имени чата/пользователя.

    Наследник обязан предоставить `allowlist` (по умолчанию — пустой, всё запрещено).
    `check_allowlist` требует обе идентичности и членство в обоих списках; отказ —
    `AuthzError`, молчаливого пропуска нет.
    """

    _allowlist: Allowlist = Allowlist()

    @property
    def allowlist(self) -> Allowlist:
        return self._allowlist

    def check_allowlist(self, *, chat_id: int | None, user_id: int | None) -> None:
        if chat_id is None or user_id is None:
            raise AuthzError("identity_required")
        if not self.allowlist.allows_chat(chat_id):
            raise AuthzError("chat_not_allowed")
        if not self.allowlist.allows_user(user_id):
            raise AuthzError("user_not_allowed")
