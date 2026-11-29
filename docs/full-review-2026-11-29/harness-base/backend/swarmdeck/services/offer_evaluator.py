"""offer-evaluator — стоит ли брать раздачу.

Оценивает оффер по четырём осям, ДО того как браузер пойдёт регистрировать:
1. **что реально дают** — ценность (модели/лимиты/срок) и подтверждена ли она официальной
   страницей оффера, а не пересказом канала;
2. **сколько шагов** — число действий до результата;
3. **подтверждение** — заявленные условия найдены на первоисточнике (не «канал сказал»);
4. **риски** — карта, телефон, личные данные, генерация карт, несовпадение шагов офферу.

Жёсткие правила (не обсуждаются и не настраиваются):
- оффер, для активации которого предлагают «сгенерировать карту», подобрать BIN, взять
  карту из генератора (chkr.cc и подобные) или «карты хавает» — это `payment_fraud`:
  подставной платёжный реквизит ради услуги. Такой оффер отклоняется целиком, независимо
  от ценности: риск для владельца (чарджбэки, блокировка платёжного профиля, уголовная
  ответственность в ряде юрисдикций) несопоставим с триалом. Это не «обход TOS».
- оффер, где шаги не соответствуют заявленному сервису (просят регистрироваться в чужих
  сервисах), — `mismatch`: сначала исправить постановку, не тратить браузер.

Остальное — оценка и рекомендация, решение за владельцем (`needs_owner`) или рой берёт
сам (`worth`), если карта/телефон/личные данные не нужны.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

VERDICTS = ("worth", "skip", "needs_owner")

# Жёсткие маркеры мошенничества с платёжными данными — оффер отклоняется сразу.
_FRAUD_PATTERNS = (
    r"сгенер\w*\s+карт",
    r"генератор\w*\s+карт",
    r"\bбин\b|\bbin\s*\d{6,}",
    r"chkr\.cc|chkr\b",
    r"карт\w*\s+хавает",
    r"виртуал\w*\s+карт\w*\s+(из|на)\s+(генератор|сервис)",
    r"карт\w*\s+из\s+генератор",
)
# Маркеры «нужна карта» (не мошенничество, но решение владельца).
_CARD_PATTERNS = (r"требует\w*\s+карт", r"нужна\s+карт", r"карт\w*\s+обязательн", r"credit card", r"card required")
_PHONE_PATTERNS = (r"номер\w*\s+телефон", r"смс|sms", r"phone verification", r"verify.{0,20}phone")
_PERSONAL_PATTERNS = (r"паспорт|passport", r"документ\w*\s+подтвержд", r"kyc", r"личн\w*\s+данн")

# Признаки того, что ценность подтверждается первоисточником
_OFFICIAL_MARKERS = (r"официальн\w*\s+страниц", r"первоисточник", r"https?://", r"тариф\w*\s+страниц")


@dataclass
class OfferInput:
    """Вход оценщика: оффер в том виде, как он пришёл (канал/карточка) + первоисточник."""

    service: str
    text: str
    official_url: str | None = None
    claimed_value_usd: float | None = None
    claimed_models: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    claims_verified: bool = False  # заявленное подтверждено на официальной странице
    terms_changed: bool = False  # постановка расходится с содержанием оффера


@dataclass
class Assessment:
    verdict: str
    score: int  # 0..100 — «стоит ли возиться»
    risks: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    real_value: str = ""
    effort: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict, "score": self.score, "risks": list(self.risks),
            "reasons": list(self.reasons), "real_value": self.real_value, "effort": self.effort,
        }


def _match_any(patterns: tuple[str, ...], text: str) -> list[str]:
    low = text.lower()
    return [p for p in patterns if re.search(p, low)]


def detect_payment_fraud(text: str) -> bool:
    """Подставной платёжный реквизит (генерация карт/BIN) — жёсткий стоп."""
    return bool(_match_any(_FRAUD_PATTERNS, text))


def extract_value_usd(text: str) -> float | None:
    """Первое долларовое число в тексте ($100, $2.00) — заявленная ценность оффера."""
    m = re.search(r"\$\s*(\d+(?:[.,]\d+)?)", text)
    return float(m.group(1).replace(",", ".")) if m else None


_HOST_RE = re.compile(r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/\S*)?", re.IGNORECASE)
# Вход через сторонний OAuth — не «чужой сервис»: оффер остаётся о своём домене.
_AUTH_HOSTS = ("google", "github", "apple", "microsoft", "microsoftonline")


def _root_domain(host: str) -> str:
    parts = [p for p in host.lower().split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def _hosts(text: str) -> set[str]:
    out: set[str] = set()
    for m in _HOST_RE.finditer(text):
        host = m.group(0).split("://")[-1].split("/")[0].split(":")[0]
        if "." in host:
            out.add(host.lower())
    return out


def mismatch_by_hosts(steps_text: str, official_url: str | None) -> bool:
    """Шаги расходятся с оффером: упоминают чужие домены, а домен самого оффера — ни разу.

    Кейс из практики (2026-10-17): «бесплатный SWE-2 в Devin», а шаги — регистрации в
    Slack/Teams/Dash/HeyBob. Домены OAuth-входа (google/github/…) не считаются чужими.
    Без доменов в шагах или без официального адреса — не судим (False).
    """
    if not official_url:
        return False
    official_hosts = _hosts(official_url)
    if not official_hosts:
        return False
    official = _root_domain(next(iter(official_hosts)))
    step_hosts = {_root_domain(h) for h in _hosts(steps_text)}
    foreign = {h for h in step_hosts if h != official and h.split(".")[0] not in _AUTH_HOSTS}
    return bool(foreign) and official not in step_hosts


def effort_label(steps: int) -> str:
    if steps <= 2:
        return "низкие"
    if steps <= 5:
        return "средние"
    return "высокие"


def score_offer(offer: OfferInput) -> int:
    """0..100: ценность против усилий и рисков. Не «истина», а ориентир для сортировки."""
    score = 50
    if offer.claimed_value_usd:
        score += min(30, int(offer.claimed_value_usd / 10))
    if offer.claimed_models:
        score += min(10, len(offer.claimed_models))
    if offer.claims_verified:
        score += 15
    else:
        score -= 15
    if offer.terms_changed:
        score -= 25
    score -= min(25, len(offer.steps) * 4)
    text = offer.text.lower()
    if _match_any(_CARD_PATTERNS, text):
        score -= 15
    if _match_any(_PHONE_PATTERNS, text):
        score -= 10
    if _match_any(_PERSONAL_PATTERNS, text):
        score -= 15
    return max(0, min(100, score))


def assess(offer: OfferInput) -> Assessment:
    """Полная оценка оффера. Порядок правил важен: жёсткие стопы раньше любых плюсов."""
    text = f"{offer.service}\n{offer.text}\n{' '.join(offer.steps)}"
    risks: list[str] = []
    reasons: list[str] = []

    # 1) Жёсткий стоп: подставные платёжные данные.
    if detect_payment_fraud(text):
        return Assessment(
            verdict="skip", score=0,
            risks=["payment_fraud"],
            reasons=[
                "оффер активируется подставным платёжным реквизитом (генерация карты / BIN): "
                "это мошенничество с платежами, а не обход TOS",
                "риск: чарджбэки, блокировка платёжного профиля, уголовная ответственность; "
                "пачкает весь пул аккаунтов и инфраструктуру",
            ],
            real_value="не оценивается — оффер отклонён по способу активации",
            effort=effort_label(len(offer.steps)),
        )

    # 2) Постановка расходится с оффером — сначала исправить задачу.
    if offer.terms_changed:
        risks.append("mismatch")
        reasons.append("шаги в постановке не соответствуют содержанию оффера (просят чужие сервисы)")
        return Assessment(
            verdict="skip", score=min(10, score_offer(offer)), risks=risks, reasons=reasons,
            real_value="не подтверждено", effort=effort_label(len(offer.steps)),
        )

    # 3) Ценность не подтверждена первоисточником.
    if not offer.claims_verified:
        risks.append("unverified_claims")
        reasons.append("заявленная ценность не подтверждена официальной страницей — только пересказ канала")

    if _match_any(_CARD_PATTERNS, text):
        risks.append("needs_card")
        reasons.append("для активации нужна карта — расходник владельца, решение за ним")
    if _match_any(_PHONE_PATTERNS, text):
        risks.append("needs_phone")
        reasons.append("нужен номер телефона / SMS")
    if _match_any(_PERSONAL_PATTERNS, text):
        risks.append("needs_personal")
        reasons.append("нужны личные данные или документы")

    score = score_offer(offer)
    real_value = []
    if offer.claimed_value_usd:
        real_value.append(f"${offer.claimed_value_usd:g}")
    if offer.claimed_models:
        real_value.append(f"моделей: {len(offer.claimed_models)}")
    real_value_text = ", ".join(real_value) if real_value else "ценность не quantified"

    # 4) Итог: без карты/телефона/личных и с подтверждением — берём сами.
    blocking = {"needs_card", "needs_phone", "needs_personal"} & set(risks)
    if blocking or not offer.claims_verified:
        return Assessment(
            verdict="needs_owner", score=score, risks=risks, reasons=reasons,
            real_value=real_value_text, effort=effort_label(len(offer.steps)),
        )
    reasons.append("ценность подтверждена первоисточником, рисков нет")
    return Assessment(
        verdict="worth", score=score, risks=risks, reasons=reasons,
        real_value=real_value_text, effort=effort_label(len(offer.steps)),
    )


def format_verdict(a: Assessment, service: str) -> str:
    """Одна строка для ведомости/карточки: вердикт + почему."""
    mark = {"worth": "✅ стоит", "needs_owner": "❓ решает владелец", "skip": "❌ пропустить"}[a.verdict]
    why = "; ".join(a.reasons[:2]) if a.reasons else ""
    return f"{service}: {mark} (score {a.score}/100, усилия {a.effort}) — {why}"
