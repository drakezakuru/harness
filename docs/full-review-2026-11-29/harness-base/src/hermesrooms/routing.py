"""Conjunctive profile routing with additive specificity: DELIVERY-5 of the spec."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


class ProfileRouteRejected(RuntimeError):
    """An explicit route points at a profile this gateway does not serve."""


@dataclass(frozen=True)
class ProfileRoute:
    name: str
    platform: str
    profile: str
    guild_id: Optional[str] = None
    chat_id: Optional[str] = None
    thread_id: Optional[str] = None
    enabled: bool = True
    bot_profile: Optional[str] = None
    user_id: Optional[str] = None

    @property
    def specificity(self) -> int:
        return (
            2 * bool(self.guild_id)
            + 4 * bool(self.chat_id)
            + 8 * bool(self.thread_id)
            + 16 * bool(self.user_id)
        )

    def matches(
        self,
        platform: str,
        *,
        guild_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        thread_id: Optional[str] = None,
        parent_chat_id: Optional[str] = None,
        adapter_profile: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> bool:
        if not self.enabled or self.platform != platform:
            return False
        if _bot_key(self.bot_profile) != _bot_key(adapter_profile):
            return False
        if self.user_id is not None and (not self.user_id.strip() or self.user_id != user_id):
            return False
        if self.thread_id and self.thread_id != thread_id:
            return False
        if self.chat_id and self.chat_id not in (chat_id, parent_chat_id):
            return False
        return not (self.guild_id and self.guild_id != guild_id)


def _bot_key(name: Optional[str]) -> Optional[str]:
    text = str(name or "").strip()
    return None if not text or text == "default" else text


def _coerce_id(value: Any) -> Optional[str]:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    logger.warning("Profile route discriminator %r cannot match reliably", value)
    return str(value)


def parse_routes(
    raw: Optional[list[dict[str, Any]]],
    *,
    validate_profile: Optional[Callable[[str], bool]] = None,
    served_profiles: Optional[set[str]] = None,
) -> list[ProfileRoute]:
    if not raw:
        return []
    routes: list[ProfileRoute] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        platform = str(entry.get("platform") or "")
        profile = str(entry.get("profile") or "")
        if not platform or not profile:
            logger.warning("Skipping profile route %s: missing platform or profile", entry.get("name", ""))
            continue
        if validate_profile is not None and not validate_profile(profile):
            logger.warning("Skipping profile route %s: invalid profile %r", entry.get("name", ""), profile)
            continue
        if served_profiles is not None and profile not in served_profiles:
            raise ProfileRouteRejected(f"explicit route targets unserved profile {profile!r}")
        has_user = "user_id" in entry
        user_id = _coerce_id(entry.get("user_id"))
        if has_user and (user_id is None or not str(user_id).strip()):
            logger.warning("Skipping profile route %s: user_id cannot be empty", entry.get("name", ""))
            continue
        routes.append(
            ProfileRoute(
                name=str(entry.get("name") or ""),
                platform=platform,
                profile=profile,
                guild_id=_coerce_id(entry.get("guild_id")),
                chat_id=_coerce_id(entry.get("chat_id")),
                thread_id=_coerce_id(entry.get("thread_id")),
                user_id=user_id,
                enabled=bool(entry.get("enabled", True)),
                bot_profile=_bot_key(entry.get("bot_profile")),
            )
        )
    routes.sort(key=lambda route: route.specificity, reverse=True)
    return routes


def match_route(
    routes: list[ProfileRoute],
    platform: str,
    *,
    guild_id: Optional[str] = None,
    chat_id: Optional[str] = None,
    thread_id: Optional[str] = None,
    parent_chat_id: Optional[str] = None,
    adapter_profile: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Optional[ProfileRoute]:
    for route in routes:
        if route.matches(
            platform,
            guild_id=guild_id,
            chat_id=chat_id,
            thread_id=thread_id,
            parent_chat_id=parent_chat_id,
            adapter_profile=adapter_profile,
            user_id=user_id,
        ):
            return route
    return None
