"""Тексты карточек для бота: чистые функции над JSON карточки (одинаково для уведомления и для экрана по кнопке)."""

from __future__ import annotations

from typing import Any

from swarmdeck.bot.render import esc, safe_url

_CARD_RU = {"none": "карта не нужна", "unknown": "карта: неизвестно"}
_PERIOD_RU = {"once": "разово", "day": "в день", "month": "в месяц", "year": "в год", "unknown": ""}
_STATUS_RU = {"new": "новая", "later": "отложена", "taken": "беру сам", "skip": "пропущена"}


_ROUTE_RU = {"auto": "можно получить автоматически", "owner_only": "получить придётся самому", "refused": "остановлено по границе проекта (dontdo)"}
_REASON_RU: dict[str, str] = {}  # канон 2026-10-15: claim автоматический, кодов причин-барьеров нет


def claim_route_line(route: str, reasons: list[str] | tuple[str, ...]) -> str:
    text = f"Получение: {_ROUTE_RU.get(route, route)}"
    if reasons:
        text += f" ({'; '.join(_REASON_RU.get(code, code) for code in reasons)})"
    return esc(text)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def finding_text(card: dict[str, Any], *, prefix: str = "") -> str:
    """Поля находки приходят от агента (до 512 байт каждое, URL до 2048): на экране они обрезаются, чтобы карточка всегда
    укладывалась в лимит Telegram 4096 символов; полные данные — в панели."""
    terms = card["terms"]
    lines = [esc(prefix)] if prefix else []
    lines.append(f"<b>Находка:</b> {esc(_clip(terms['service_name'], 160))}")
    amounts = [
        f"{_clip(str(a['amount']), 40) if a.get('amount') is not None else '?'} {_clip(a.get('unit_label') or a['unit'], 60)} {_PERIOD_RU.get(a.get('period', 'unknown'), '')}".strip()
        for a in terms.get("amounts", [])[:3]
    ]
    if amounts:
        lines.append(esc(", ".join(amounts)))
    lines.append(esc(_CARD_RU.get(terms.get("card_requirement", "unknown"), "нужна карта")))
    if terms.get("expires_at"):
        lines.append(esc(f"до {terms['expires_at']}"))
    link = safe_url(terms.get("canonical_url", ""))
    if link and len(link) > 400:  # обрезанная ссылка вела бы не туда: лучше не показывать
        lines.append("Ссылка слишком длинная: откройте карточку в панели.")
    elif link:
        lines.append(esc(link))
    if card.get("is_referral"):
        lines.append("⚠ Ссылка реферальная: автор получает бонус.")
    if card.get("credentials_in_post"):
        lines.append("⚠ В источнике был опубликован ключ: в карточку не копируется (гигиена секретов).")
    if card.get("verification_status") != "confirmed_terms":
        lines.append("Условия не подтверждены.")
    status = card.get("status", "new")
    if status != "new":
        lines.append(f"Статус: {esc(_STATUS_RU.get(status, status))}.")
    if card.get("favorite"):
        lines.append("★ в избранном")
    return "\n".join(lines)
