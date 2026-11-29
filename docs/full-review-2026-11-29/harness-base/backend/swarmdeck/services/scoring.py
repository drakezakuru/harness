"""C10 / FIND-06: объяснимая оценка предложения — усилие 1–5 и ценность 0–10 (proposed, `scoring_revision` «1»).

Чистая функция: ничего не выдумывает. Неизвестная карта → усилия нет; нет суммы в USD → ценности нет. Суммы разных единиц и
периодов не складываются: берётся одна наибольшая сумма в USD (разовая предпочтительнее периодической). Гео-ограничение
усилие не повышает: обход штатный (прокси/гео — канон 2026-10-15), недоступность видна фильтром по гео.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from decimal import Decimal

from swarmdeck.wire.c10_findings import (
    AmountPeriod,
    AmountUnit,
    CardRequirement,
    OfferAssessment,
    OfferTerms,
)

SHORT_LIFE = timedelta(days=7)
UNVERIFIED_FACTOR = 0.6
SHORT_LIFE_FACTOR = 0.5
NO_CARD_BONUS = 1
# Усилие, которое подставляется, когда карта не выяснена: 3 — как debit/credit/other.
# Это допущение «худшего разумного случая», а не утверждение: в reasons оно названо.
_UNKNOWN_CARD_EFFORT = 3
_EFFORT = {
    CardRequirement.none: 1,
    CardRequirement.debit: 3,
    CardRequirement.credit: 3,
    CardRequirement.other: 3,
    CardRequirement.vcc: 4,
}


def _value_usd(terms: OfferTerms) -> tuple[Decimal | None, str | None]:
    known = [a for a in terms.amounts if a.unit is AmountUnit.usd and a.amount is not None]
    if not known:
        return None, None
    once = [a for a in known if a.period is AmountPeriod.once]
    best = max(once or known, key=lambda a: Decimal(a.amount))  # type: ignore[arg-type]
    note = None if best.period is AmountPeriod.once else f"сумма за период «{best.period.value}», не разовая"
    return Decimal(best.amount), note  # type: ignore[arg-type]


def _round_half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def score(terms: OfferTerms, *, verified: bool, now: datetime) -> OfferAssessment:
    unknown: list[str] = []
    reasons: list[str] = []
    effort: int | None = _EFFORT.get(terms.card_requirement)
    if effort is None:
        unknown.append("card_requirement")
    else:
        reasons.append(f"Усилие {effort}: карта — {terms.card_requirement.value}; SMS/KYC/капча не учтены")
    value, period_note = _value_usd(terms)
    if value is None:
        unknown.append("value_usd")
    worth: int | None = None
    if value is not None:
        # Неизвестная карта раньше обнуляла оценку целиком: 42 из 47 находок оставались без
        # worth_score, и лента не могла их отсортировать по ценности. Сумма при этом известна,
        # поэтому считаем с допущением «худший случай» и явно это называем — оценка остаётся
        # объяснимой, а не пропадает.
        assumed = effort is None
        used_effort = effort if effort is not None else _UNKNOWN_CARD_EFFORT
        points = min(10, _round_half_up(4 * math.log10(1 + float(value))))
        raw = points / used_effort
        if assumed:
            reasons.append(
                f"Ценность: ${value} → {points} баллов, усилие неизвестно — считаем {used_effort} (карта не выяснена)"
            )
        else:
            reasons.append(f"Ценность: ${value} → {points} баллов, делим на усилие {used_effort}")
        if period_note:
            reasons.append(f"Сумма {period_note}")
        if not verified:
            raw *= UNVERIFIED_FACTOR
            reasons.append("Не подтверждено доказательством: ×0.6")
        if terms.expires_at is not None:
            left = datetime.fromisoformat(terms.expires_at.replace("Z", "+00:00")) - now
            if left <= timedelta(0):
                raw = 0
                reasons.append("Срок истёк: 0")
            elif left < SHORT_LIFE:
                raw *= SHORT_LIFE_FACTOR
                reasons.append("Живёт меньше 7 дней: ×0.5")
        if terms.card_requirement is CardRequirement.none:
            raw += NO_CARD_BONUS
            reasons.append("Без карты: +1")
        worth = max(0, min(10, _round_half_up(raw)))
    return OfferAssessment(effort_score=effort, worth_score=worth, reasons=reasons, unknown_inputs=unknown)
