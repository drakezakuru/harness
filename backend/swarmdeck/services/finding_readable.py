"""Читаемое представление находки: сумма с подписью, явные пробелы, способ доступа.

Владелец жаловался, что карточка нечитаема: «Сумма: 125» без пояснения, что это
за сумма; «Карта: unknown» выглядит как ответ, хотя это отсутствие данных.
Здесь собирается человеческая форма — без догадок: чего нет, то названо пробелом.

Правило: **неизвестное не выдаётся за ответ**. Если поле не заполнено, в тексте
будет «не проверено», а не «нет» и не пустое место.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Подписи единиц суммы: что именно дают.
UNIT_LABEL = {
    "usd": "$",
    "credits": "кредитов",
    "tokens": "токенов",
    "requests": "запросов",
}

#: Период действия суммы.
PERIOD_LABEL = {
    "once": "разово",
    "day": "в день",
    "month": "в месяц",
    "year": "в год",
}

#: Область применения.
SCOPE_LABEL = {
    "api": "на API",
    "hosting": "на хостинг",
    "inference": "на inference",
    "training": "на обучение",
    "credits": "на кредиты",
}

#: Способ доступа — как объяснить владельцу.
ACCESS_LABEL = {
    "direct_api": "прямой API (ключ + base_url)",
    "needs_bridge": "нужен мост до OpenAI-совместимого",
    "cli_or_ide": "только CLI/IDE (Claude Code, Cursor)",
    "web_only": "только веб-интерфейс",
    "unknown": "способ не выяснен",
}

#: Поля, отсутствие которых делает оффер неоценимым.
KEY_FIELDS = ("card_requirement", "geo_allow", "eligibility", "expires_at")


def _amount_line(amount: dict[str, Any]) -> str:
    """Одна сумма по-человечески: «$125 кредитов на API, разово»."""
    value = amount.get("amount")
    unit = str(amount.get("unit") or "other")
    period = amount.get("period")
    scope = amount.get("scope")
    label = amount.get("unit_label")

    parts: list[str] = []
    if value is not None:
        prefix = UNIT_LABEL.get(unit, "")
        parts.append(f"{prefix}{value}" if prefix == "$" else f"{value} {prefix or label or unit}".strip())
    if label and unit in ("credits", "other"):
        parts.append(f"({label})")
    if scope and scope != "unknown":
        parts.append(SCOPE_LABEL.get(scope, scope))
    if period and period != "unknown":
        parts.append(PERIOD_LABEL.get(period, period))
    return " ".join(part for part in parts if part) or "сумма не указана"


def amount_text(terms: dict[str, Any]) -> str:
    """Все суммы одной строкой; пусто — честная пометка."""
    amounts = terms.get("amounts") or []
    if not amounts:
        return "сумма не указана в источнике"
    lines = [_amount_line(item) for item in amounts if isinstance(item, dict)]
    return "; ".join(line for line in lines if line) or "сумма не указана в источнике"


def card_text(terms: dict[str, Any]) -> str:
    """Карта: ответ или честный пробел."""
    value = str(terms.get("card_requirement") or "unknown")
    return {
        "none": "карта не нужна",
        "debit": "нужна дебетовая карта",
        "credit": "нужна кредитная карта",
        "vcc": "нужна виртуальная карта",
        "other": "карта нужна, тип не уточнён",
    }.get(value, "не проверено: нужна ли карта")


def access_text(terms: dict[str, Any]) -> str:
    value = str(terms.get("access_method") or "unknown")
    return ACCESS_LABEL.get(value, ACCESS_LABEL["unknown"])


def expiry_text(terms: dict[str, Any]) -> str:
    if terms.get("expires_at"):
        return f"до {terms['expires_at']}"
    if terms.get("promo_term"):
        return f"условие: {terms['promo_term']}"
    return "не проверено: до какого срока"


def eligibility_text(terms: dict[str, Any]) -> str:
    value = terms.get("eligibility")
    return str(value) if value else "не проверено: кто может получить"


def geo_text(terms: dict[str, Any]) -> str:
    allow, deny = terms.get("geo_allow"), terms.get("geo_deny")
    if deny:
        return f"закрыто для: {', '.join(deny)}"
    if allow:
        return f"доступно в: {', '.join(allow) or 'без ограничений'}"
    return "не проверено: гео-ограничения"


@dataclass(frozen=True)
class ReadableFinding:
    """Готовая к показу карточка: текст + поля для сортировки."""

    service: str
    summary: str
    amount: str
    card: str
    access: str
    expiry: str
    eligibility: str
    geo: str
    gaps: list[str] = field(default_factory=list)
    importance: int | None = None
    worth: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "summary": self.summary,
            "amount": self.amount,
            "card": self.card,
            "access": self.access,
            "expiry": self.expiry,
            "eligibility": self.eligibility,
            "geo": self.geo,
            "gaps": list(self.gaps),
            "importance": self.importance,
            "worth": self.worth,
        }

    def as_lines(self) -> list[str]:
        """Текст для бота и ленты: по строке на факт, пробелы в конце."""
        lines = [
            f"**{self.service}**",
            f"Что даёт: {self.summary}",
            f"Сумма: {self.amount}",
            f"Способ доступа: {self.access}",
            f"Карта: {self.card}",
            f"Срок: {self.expiry}",
            f"Кто может: {self.eligibility}",
            f"Гео: {self.geo}",
        ]
        if self.importance is not None:
            lines.append(f"Важность: {self.importance}/5")
        if self.gaps:
            lines.append(f"Не проверено: {', '.join(self.gaps)}")
        return lines


def readable(service: str, terms: dict[str, Any], assessment: dict[str, Any] | None = None) -> ReadableFinding:
    """Собирает карточку из `terms` и `assessment` без догадок.

    Пробелы считаются по фактическому состоянию полей, а не по списку из источника:
    если `card_requirement` уже `none`, это не пробел, а ответ.
    """
    assessment = assessment or {}
    gaps: list[str] = []
    if str(terms.get("card_requirement") or "unknown") == "unknown":
        gaps.append("нужна ли карта")
    # Пустой список `geo_allow` — это ответ «без ограничений», а не пробел.
    if terms.get("geo_allow") is None and terms.get("geo_deny") is None:
        gaps.append("гео-ограничения")
    if not terms.get("eligibility"):
        gaps.append("кто может получить")
    if not terms.get("expires_at") and not terms.get("promo_term"):
        gaps.append("срок действия")
    if str(terms.get("access_method") or "unknown") == "unknown":
        gaps.append("способ доступа")

    summary = str(terms.get("description") or terms.get("service_name") or "описание отсутствует")
    summary = " ".join(summary.split())
    if len(summary) > 220:
        summary = summary[:219].rstrip() + "…"

    importance = assessment.get("importance")
    worth = assessment.get("worth_score")
    return ReadableFinding(
        service=service,
        summary=summary,
        amount=amount_text(terms),
        card=card_text(terms),
        access=access_text(terms),
        expiry=expiry_text(terms),
        eligibility=eligibility_text(terms),
        geo=geo_text(terms),
        gaps=gaps,
        importance=int(importance) if isinstance(importance, (int, float)) else None,
        worth=int(worth) if isinstance(worth, (int, float)) else None,
    )
