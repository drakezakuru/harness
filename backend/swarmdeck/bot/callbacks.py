"""`callback_data`: компактный подписанный токен (≤ 64 байт) — действие, экран, ревизия, срок и цель.

Формат v1 (после base64url без заполнения), 30 байт полезной нагрузки + 8 байт подписи → 51 символ:

    версия(1) действие(1) menu_id(4) ревизия(4) срок(4, минуты от эпохи) цель(16, UUID или нули) | подпись(8)

Подпись — HMAC-SHA256 по нагрузке и `chat_id`, обрезанная до 8 байт: кнопка, вырванная из чата владельца или подделанная,
не проходит. В токене нет ни секретов, ни ссылок, ни текста команды — только минимальный идентификатор (→ п. B8, B39).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time
import uuid
from dataclasses import dataclass
from enum import IntEnum, StrEnum

VERSION = 1
MAX_BYTES = 64  # предел Bot API для callback_data
_TAG = 8
_BODY = struct.Struct(">BBIII16s")  # версия, действие, menu_id, ревизия, срок, цель
_NAMESPACE = uuid.UUID("5ba5d3c0-4d1d-4f0e-9a3f-2f4f7a1c9b11")
_NIL = bytes(16)


class Action(IntEnum):
    """Закрытый список действий кнопок; число — в токене, смысл — в обработчике."""

    noop = 0
    open_menu = 1
    back = 2
    refresh = 3
    task_open = 4
    task_pause = 5
    task_resume = 6
    task_cancel = 7
    task_cancel_branch = 8
    task_retry = 9
    system_stop_ask = 10
    system_stop_confirm = 11
    system_resume = 12
    approval_approve = 13
    approval_reject = 14
    finding_taken = 15
    finding_skip = 16
    finding_later = 17
    finding_favorite = 18
    tasks_list = 19
    findings_list = 20
    usage_view = 21
    finding_open = 22
    profiles_list = 23
    profile_run = 24
    setup_view = 25
    keys_list = 26
    key_toggle = 27
    budget_view = 28
    budget_amount = 29
    budget_enable = 30
    budget_disable = 31
    budget_toggle = 32
    budget_confirm = 33
    task_new = 34
    task_role_researcher = 35
    task_role_finder = 36
    task_role_browser = 37
    task_role_coder = 38
    task_important_yes = 39
    task_important_no = 40
    task_edit_goal = 41
    task_edit_role = 42
    task_edit_important = 43
    task_launch = 44
    task_back = 45
    budget_back = 46
    models_view = 47
    claim_trust_view = 48
    claim_trust_choose_auto = 49
    claim_trust_choose_confirm = 50
    claim_trust_confirm = 51
    claim_trust_back = 52
    bridge_new = 53
    bridge_address = 54
    bridge_create = 55
    bridge_enable_ask = 56
    bridge_enable_confirm = 57
    notifications_view = 58
    notifications_quiet = 59
    notifications_digest = 60
    services_view = 61
    task_answer_0 = 62
    task_answer_1 = 63
    task_answer_2 = 64
    task_answer_3 = 65
    task_answer_text = 66
    official_add = 67
    official_confirm = 68
    telegram_view = 69
    telegram_drafts = 70
    telegram_queue = 71
    telegram_cancel = 72
    telegram_assignments = 73
    telegram_revoke = 74
    telegram_registry = 75
    verify_view = 76
    patches_view = 77
    patch_open = 78
    patch_accept_ask = 79
    patch_accept_confirm = 80
    patch_reject = 81
    telegram_sources = 82
    task_role_recruiter = 83
    keyscan_view = 84
    parsers_view = 85
    # 2b: сессии и согласования. Номера только добавлять в конец: в старых
    # сообщениях лежат уже подписанные токены, переиспользовать число нельзя.
    sessions_list = 86
    session_open = 87
    session_write = 88
    session_send = 89
    session_refresh = 90
    approvals_list = 91


class Rejection(StrEnum):
    malformed = "malformed"
    unknown_version = "unknown_version"
    bad_signature = "bad_signature"  # подделка или кнопка из другого чата — молчим
    unknown_action = "unknown_action"
    expired = "expired"  # «Экран устарел» и новое меню


class CallbackRejected(Exception):
    def __init__(self, reason: Rejection) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class Callback:
    action: Action
    menu_id: int = 0
    revision: int = 0
    expires_at_min: int = 0  # 0 — без срока
    target: uuid.UUID | None = None


def _minutes(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // 60)


def expiry(minutes: int, *, now: float | None = None) -> int:
    """Срок в минутах от эпохи для кнопки, живущей `minutes` минут."""
    if minutes < 1:
        raise ValueError("ttl")
    return _minutes(now) + minutes


def _tag(key: bytes, body: bytes, chat_id: int) -> bytes:
    return hmac.new(key, body + struct.pack(">q", chat_id), hashlib.sha256).digest()[:_TAG]


def encode(callback: Callback, *, key: bytes, chat_id: int) -> str:
    if len(key) < 16:
        raise ValueError("key")
    for value in (callback.menu_id, callback.revision, callback.expires_at_min):
        if not 0 <= value <= 0xFFFFFFFF:
            raise ValueError("range")
    body = _BODY.pack(
        VERSION, int(callback.action), callback.menu_id, callback.revision, callback.expires_at_min,
        _NIL if callback.target is None else callback.target.bytes,
    )
    token = base64.urlsafe_b64encode(body + _tag(key, body, chat_id)).rstrip(b"=").decode("ascii")
    if len(token.encode("ascii")) > MAX_BYTES:  # страховка от будущих правок формата
        raise ValueError("too_long")
    return token


def decode(data: str, *, key: bytes, chat_id: int, now: float | None = None) -> Callback:
    """Разбор и проверка. Любой сбой — `CallbackRejected` с причиной; значение подписи сравнивается за постоянное время."""
    if not isinstance(data, str) or not 1 <= len(data) <= MAX_BYTES or not data.isascii():
        raise CallbackRejected(Rejection.malformed)
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except ValueError:
        raise CallbackRejected(Rejection.malformed) from None
    if len(raw) != _BODY.size + _TAG:
        raise CallbackRejected(Rejection.malformed)
    body, tag = raw[: _BODY.size], raw[_BODY.size :]
    if body[0] != VERSION:
        raise CallbackRejected(Rejection.unknown_version)
    if not hmac.compare_digest(tag, _tag(key, body, chat_id)):
        raise CallbackRejected(Rejection.bad_signature)
    _, action_code, menu_id, revision, expires, target = _BODY.unpack(body)
    try:
        action = Action(action_code)
    except ValueError:
        raise CallbackRejected(Rejection.unknown_action) from None
    if expires and expires < _minutes(now):
        raise CallbackRejected(Rejection.expired)
    return Callback(action, menu_id, revision, expires, None if target == _NIL else uuid.UUID(bytes=target))


def is_current(callback: Callback, *, active_menu_id: int, current_revision: int | None = None) -> bool:
    """Кнопка живая, только если это активный экран и (когда ревизия цели важна) ревизия не ушла вперёд."""
    if callback.menu_id != active_menu_id:
        return False
    return current_revision is None or callback.revision == current_revision


def command_id(chat_id: int, token: str) -> uuid.UUID:
    """Идентификатор команды из самой кнопки: два нажатия (разные `callback_query.id`) дают ту же команду, и бэкенд
    отдаёт сохранённый результат, а не исполняет второй раз (AC08-04)."""
    return uuid.uuid5(_NAMESPACE, f"cb:{chat_id}:{token}")


def update_command_id(update_id: int) -> uuid.UUID:
    """Для текстовых команд: один `update_id` — одна команда (повторная доставка update не исполняется второй раз)."""
    return uuid.uuid5(_NAMESPACE, f"update:{update_id}")
