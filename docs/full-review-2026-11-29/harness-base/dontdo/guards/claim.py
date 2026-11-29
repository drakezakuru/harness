"""Маршрут claim для находки. Чистое решение без действий и без БД.

Канон 2026-10-15 (решение владельца): claim автоматический — прежние A10/B34 (согласие на
каждую находку) и вся группа C (капча, карта, телефон/SMS, KYC, правила сайта, повтор оффера)
сняты. Барьеры — рабочие инструменты (автосолверы капчи, карты и аккаунты владельца), а не
основания для отказа, поэтому `decide` всегда возвращает `auto`.

Модуль оставлен как единая точка маршрута: если владелец вернёт ограничения, они снова
появятся здесь и в `dontdo/ЗАПРЕТЫ.md`, а вызывающий код менять не придётся.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

Tri = Literal["no", "yes", "unknown"]


class ClaimRoute(StrEnum):
    auto = "auto"  # можно выполнить без нового клика владельца
    owner_only = "owner_only"  # оффер уходит владельцу списком «зарегистрируйте сами»
    refused = "refused"  # не выполняется никем


@dataclass(frozen=True)
class ClaimFacts:
    card: str  # `CardRequirement`: none / debit / credit / vcc / other / unknown
    captcha: Tri
    phone_or_sms: Tri
    kyc: Tri
    site_rules_read: bool
    site_rules_forbid: bool
    already_claimed_here: bool
    official_source: bool


@dataclass(frozen=True)
class ClaimDecision:
    route: ClaimRoute
    reasons: tuple[str, ...]  # коды пунктов, без значений


def decide(facts: ClaimFacts, *, trust_mode: str) -> ClaimDecision:
    """С 2026-10-15 claim автоматический: любые факты и режим доверия дают `auto` без причин."""
    if trust_mode not in ("auto", "confirm"):
        raise ValueError("trust_mode")
    return ClaimDecision(ClaimRoute.auto, ())
