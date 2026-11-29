"""Inbound authorization and bot-loop guard: DELIVERY-4 of the verified spec."""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Mapping, Optional

GROUP_CHAT_TYPES = frozenset({"group", "forum", "channel"})
TRUTHY = frozenset({"true", "1", "yes"})


def coerce_allow_set(raw: Any) -> set[str]:
    """YAML list, JSON list literal string, or comma-separated scalar -> set of strings."""
    if raw is None:
        return set()
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                decoded = json.loads(text)
            except ValueError:
                decoded = None
            if isinstance(decoded, list):
                return {str(part).strip() for part in decoded if str(part).strip()}
        return {part.strip() for part in text.split(",") if part.strip()}
    if isinstance(raw, (list, tuple, set, frozenset)):
        return {str(part).strip() for part in raw if str(part).strip()}
    return {part.strip() for part in str(raw).split(",") if part.strip()}


def allows(allowed: set[str], candidate: Optional[str]) -> bool:
    return "*" in allowed or candidate in allowed


def env_truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in TRUTHY


class BotLoopGuard:
    """One budget per conversation: N bot messages per window, then cooldown."""

    def __init__(
        self,
        *,
        budget: int = 2,
        window_seconds: float = 60.0,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if budget < 1:
            raise ValueError("budget must be >= 1")
        self.budget = budget
        self.window_seconds = window_seconds
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._events: dict[tuple, list[float]] = {}
        self._cooldown_until: dict[tuple, float] = {}

    def blocked(self, conversation: tuple) -> bool:
        return self._clock() < self._cooldown_until.get(conversation, 0.0)

    def admit(self, conversation: tuple) -> tuple[bool, str]:
        now = self._clock()
        if now < self._cooldown_until.get(conversation, 0.0):
            return False, "cooling_down"
        events = [stamp for stamp in self._events.get(conversation, []) if now - stamp < self.window_seconds]
        if len(events) >= self.budget:
            self._events[conversation] = events
            self._cooldown_until[conversation] = now + self.cooldown_seconds
            return False, "tripped"
        events.append(now)
        self._events[conversation] = events
        return True, "admitted"


class Authorization:
    """Default-deny authorization in the documented decision order."""

    def __init__(
        self,
        *,
        allowlists: Optional[Mapping[str, Any]] = None,
        group_allowed_chats: Optional[Any] = None,
        allow_all: bool = False,
        trusted_inbound: bool = False,
        role_authorized: bool = False,
        pairing: Optional[Callable[[str, str], bool]] = None,
        bot_guard: Optional[BotLoopGuard] = None,
        unauthorized_dm_behavior: Optional[str] = None,
    ) -> None:
        self.allowlists = dict(allowlists or {})
        self.group_allowed_chats = coerce_allow_set(group_allowed_chats)
        self.allow_all = allow_all
        self.trusted_inbound = trusted_inbound
        self.role_authorized = role_authorized
        self.pairing = pairing
        self.bot_guard = bot_guard or BotLoopGuard()
        self.unauthorized_dm_behavior_override = unauthorized_dm_behavior

    def _allowlist_ids(self, platform: str) -> set[str]:
        ids = coerce_allow_set(self.allowlists.get(platform))
        ids |= coerce_allow_set(self.allowlists.get("GATEWAY_ALLOWED_USERS"))
        return ids

    def _principal_authorized(self, source: Mapping[str, Any]) -> bool:
        if self.trusted_inbound or bool(source.get("trusted_inbound")):
            return True
        platform = str(source.get("platform") or "")
        chat_type = str(source.get("chat_type") or "")
        chat_id = str(source.get("chat_id") or "")
        user_id = str(source.get("user_id") or "")
        if chat_type in GROUP_CHAT_TYPES and chat_id and allows(self.group_allowed_chats, chat_id):
            return True
        if not user_id:
            return False
        if self.allow_all or env_truthy(self.allowlists.get(f"{platform.upper()}_ALLOW_ALL_USERS")):
            return True
        if self.role_authorized or bool(source.get("role_authorized")):
            return True
        if self.pairing is not None and self.pairing(platform, user_id):
            return True
        if allows(self._allowlist_ids(platform), user_id):
            return True
        if bool(source.get("allow_bots")) and bool(source.get("is_bot")):
            return True
        return env_truthy(self.allowlists.get("GATEWAY_ALLOW_ALL_USERS"))

    def is_authorized(self, source: Mapping[str, Any]) -> bool:
        """Allowlist verdict, then bot-loop guard for bot-authored traffic."""
        if not self._principal_authorized(source):
            return False
        if not bool(source.get("is_bot")):
            return True
        conversation = (
            str(source.get("profile") or ""),
            str(source.get("platform") or ""),
            str(source.get("chat_id") or ""),
        )
        if self.bot_guard.blocked(conversation):
            return False
        accepted, _state = self.bot_guard.admit(conversation)
        return accepted

    def unauthorized_dm_behavior(self, platform: str = "telegram") -> str:
        """pair / ignore / decline; allowlists and Email default to silent ignore."""
        if self.unauthorized_dm_behavior_override:
            return self.unauthorized_dm_behavior_override
        if platform == "email":
            return "ignore"
        if self._allowlist_ids(platform) or self.group_allowed_chats:
            return "ignore"
        return "pair"
