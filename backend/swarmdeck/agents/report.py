"""Э3a: шаблон итогового отчёта researcher/finder. Неполный отчёт отклоняется, а не принимается «как есть»."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

REPORT_CAPABILITY = "report.template"
MAX_SUMMARY_BYTES = 15_000
_CARD = {"yes": "да", "no": "нет", "unknown": "не удалось выяснить"}
_NUMBER = re.compile(r"\d[\d.,]*")
_CARD_WORDS = re.compile(r"card|карт|payment|billing|checkout|invoice|stripe|оплат|платеж|платёж", re.IGNORECASE)
_NUMBERING = re.compile(r"^\s*\d+[.)]\s*")  # модель часто нумерует шаги сама


class ReportError(ValueError):
    """Отчёт не соответствует шаблону; текст безопасен для возврата модели."""


def _text(value: Any, name: str, limit: int = 600) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ReportError(f"{name}: нужна непустая строка до {limit} символов")
    return value.strip()


def _opt(value: Any, name: str, limit: int = 200) -> str | None:
    return None if value is None else _text(value, name, limit)


def _url(value: Any, name: str) -> str:
    text = _text(value, name, 500)
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ReportError(f"{name}: нужна ссылка http(s)")
    return text


def _urls(value: Any, name: str, *, limit: int = 10) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise ReportError(f"{name}: список ссылок (до {limit})")
    return [_url(v, name) for v in value]


def _check_extra(data: dict[str, Any], allowed: set[str], name: str) -> None:
    if set(data) - allowed:
        raise ReportError(f"{name}: лишние поля")


def _condition(raw: Any, index: int) -> dict[str, Any]:
    name = f"conditions[{index}]"
    if not isinstance(raw, dict):
        raise ReportError(f"{name}: нужен объект")
    _check_extra(raw, {"item", "amount", "unit", "period", "valid_until", "card_required", "region", "url", "quote"}, name)
    card = raw.get("card_required")
    if card not in _CARD:
        raise ReportError(f"{name}.card_required: yes, no или unknown")
    quote = _opt(raw.get("quote"), f"{name}.quote", 1000)
    row = {
        "item": _text(raw.get("item"), f"{name}.item", 200),
        "amount": _opt(raw.get("amount"), f"{name}.amount"),
        "unit": _opt(raw.get("unit"), f"{name}.unit"),
        "period": _opt(raw.get("period"), f"{name}.period"),
        "valid_until": _opt(raw.get("valid_until"), f"{name}.valid_until"),
        "card_required": card,
        "region": _opt(raw.get("region"), f"{name}.region"),
        "url": _url(raw.get("url"), f"{name}.url"),
        "quote": quote,
    }
    if quote is None:
        filled = [k for k in ("amount", "unit", "period", "valid_until", "region") if row[k] is not None]
        if filled or card != "unknown":
            raise ReportError(f"{name}: без дословной цитаты значения {filled or ['card_required']} должны быть null/unknown")
    else:
        if card in ("yes", "no") and _CARD_WORDS.search(quote) is None:
            raise ReportError(f"{name}: card_required={card} без цитаты про карту/оплату — процитируй именно это место страницы или поставь unknown")
        for number in _NUMBER.findall(row["amount"] or ""):
            if number.strip(".,") not in quote:
                raise ReportError(f"{name}: число {number} из amount не найдено в цитате")
    return row


def _norm(text: str) -> str:
    """Для сверки цитат: регистр, пробелы и типографские кавычки/тире не считаются различием."""
    text = text.replace("\u00a0", " ").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    return " ".join(text.casefold().split())


def page_key(url: str) -> str:
    return urlsplit(url).geturl().split("#", 1)[0].rstrip("/")


def quote_in_pages(quote: str, url: str, pages: dict[str, str]) -> bool | None:
    """Есть ли цитата в тексте страницы, которую агент действительно открывал. `None` — этой страницы нет среди открытых
    (прочитана подзадачей, до перезапуска или сжата из истории): проверить нечем, решает ревьюер. Многоточие делит цитату на части."""
    text = pages.get(page_key(url))
    if text is None:
        return None
    haystack = _norm(text + "\n" + pages.get("__browser__", ""))
    parts = [p for p in re.split(r"\s*(?:…|\.\.\.)\s*", quote) if len(_norm(p)) >= 12]
    return all(_norm(part) in haystack for part in (parts or [quote]))


def validate_report(raw: Any, pages: dict[str, str] | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ReportError("нужен объект report: what, steps, conditions, unknown, sources")
    _check_extra(raw, {"what", "steps", "steps_not_found", "conditions", "unknown", "sources"}, "report")
    what = _text(raw.get("what"), "what", 400)
    steps = raw.get("steps")
    not_found = _opt(raw.get("steps_not_found"), "steps_not_found", 600)
    if steps is None:
        if not_found is None:
            raise ReportError("steps: нужны нумерованные шаги либо steps_not_found с тем, что открыть, чтобы их узнать")
        steps = []
    elif not isinstance(steps, list) or not steps or len(steps) > 30 or not all(isinstance(s, str) and s.strip() and len(s) <= 400 for s in steps):
        raise ReportError("steps: список непустых шагов (до 30) или null")
    raw_conditions = raw.get("conditions")
    if not isinstance(raw_conditions, list) or len(raw_conditions) > 20:
        raise ReportError("conditions: список (до 20), может быть пустым только с записью в unknown")
    conditions = [_condition(c, i) for i, c in enumerate(raw_conditions)]
    for i, row in enumerate(conditions):
        if pages and row["quote"] and quote_in_pages(row["quote"], row["url"], pages) is False:
            raise ReportError(
                f"conditions[{i}].quote: такого текста нет на открытой странице {row['url']} — скопируй фразу со страницы дословно "
                "(или поставь quote=null, а значение и карту — unknown)"
            )
    raw_unknown = raw.get("unknown")
    if not isinstance(raw_unknown, list) or len(raw_unknown) > 20:
        raise ReportError("unknown: список (до 20), пустой список допустим")
    unknown = []
    for i, item in enumerate(raw_unknown):
        if not isinstance(item, dict):
            raise ReportError(f"unknown[{i}]: нужен объект")
        _check_extra(item, {"what", "why", "tried"}, f"unknown[{i}]")
        tried = _urls(item.get("tried"), f"unknown[{i}].tried")
        if not tried:
            raise ReportError(f"unknown[{i}].tried: перечисли страницы, которые уже открыл (официальную страницу тарифов/лимитов — сначала)")
        unknown.append({"what": _text(item.get("what"), f"unknown[{i}].what", 300), "why": _text(item.get("why"), f"unknown[{i}].why", 300), "tried": tried})
    sources = raw.get("sources")
    if not isinstance(sources, dict):
        raise ReportError("sources: объект official и other")
    _check_extra(sources, {"official", "other"}, "sources")
    official, other = _urls(sources.get("official"), "sources.official"), _urls(sources.get("other"), "sources.other")
    if not conditions and not unknown:
        raise ReportError("conditions пуст: объясни в unknown, что не удалось выяснить и что уже открыл")
    if any(c["card_required"] == "unknown" for c in conditions) and not unknown:
        raise ReportError("card_required=unknown допустимо только после попытки открыть официальную страницу: опиши её в unknown.tried")
    if not official and (unknown or any(c["card_required"] == "unknown" for c in conditions)):
        raise ReportError("sources.official пуст: «не удалось выяснить» допустимо только после попытки открыть официальную страницу")
    return {"what": what, "steps": list(steps), "steps_not_found": not_found, "conditions": conditions, "unknown": unknown,
            "sources": {"official": official, "other": other}}


def render_report(report: dict[str, Any]) -> str:
    lines = [f"Что это: {report['what']}", "", "Что сделать, чтобы получить:"]
    if report["steps"]:
        lines += [f"{i}. {_NUMBERING.sub('', s)}" for i, s in enumerate(report["steps"], 1)]
    else:
        lines.append(f"Шаги не найдены. Чтобы узнать, открыть: {report['steps_not_found']}")
    lines += ["", "Условия:"]
    for c in report["conditions"]:
        parts = [f"{k}: {c[k]}" for k in ("amount", "unit", "period", "valid_until", "region") if c[k] is not None]
        lines.append(f"- {c['item']} — {'; '.join(parts) or ('см. цитату' if c['quote'] else 'значения не подтверждены')}; карта: {_CARD[c['card_required']]}; {c['url']}")
        if c["quote"]:
            lines.append(f"  «{c['quote']}»")
    if not report["conditions"]:
        lines.append("- не подтверждены")
    lines += ["", "Чего не удалось выяснить:"]
    lines += [f"- {u['what']}: {u['why']} (открывал: {', '.join(u['tried'])})" for u in report["unknown"]] or ["- ничего"]
    lines += ["", "Источники, официальные: " + (", ".join(report["sources"]["official"]) or "нет"),
              "Источники, сторонние: " + (", ".join(report["sources"]["other"]) or "нет")]
    return "\n".join(lines)


REVIEW_CAPABILITY = "review.template"
VERDICTS = {"accept": "принять", "rework": "доработать", "reject": "отклонить"}
_VERDICT_BY_RU = {ru: key for key, ru in VERDICTS.items()}
_VERDICT_LINE = re.compile(r"^ВЕРДИКТ: (принять|доработать|отклонить)\s*$", re.MULTILINE)


def validate_review(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ReportError("нужен объект review: verdict (accept|rework|reject) и remarks")
    _check_extra(raw, {"verdict", "remarks"}, "review")
    verdict = raw.get("verdict")
    if verdict not in VERDICTS:
        raise ReportError("verdict: accept, rework или reject")
    remarks = raw.get("remarks", [])
    if not isinstance(remarks, list) or len(remarks) > 10 or not all(isinstance(r, str) and r.strip() and len(r) <= 500 for r in remarks):
        raise ReportError("remarks: до 10 непустых строк (до 500 символов)")
    if verdict != "accept" and not remarks:
        raise ReportError("rework/reject требуют remarks: что именно не так")
    return {"verdict": verdict, "remarks": [r.strip() for r in remarks]}


def render_review(review: dict[str, Any]) -> str:
    lines = [f"ВЕРДИКТ: {VERDICTS[review['verdict']]}"]
    if review["remarks"]:
        lines += ["Замечания:", *[f"- {r}" for r in review["remarks"]]]
    return "\n".join(lines)


def parse_verdict(summary: str) -> tuple[str, list[str]] | None:
    """Вердикт из итога задачи-ревью; `None`, если итог не по шаблону (такой вердикт не принимается на веру)."""
    match = _VERDICT_LINE.search(summary or "")
    if match is None:
        return None
    rest = summary[match.end():]
    remarks = [line[2:].strip() for line in rest.splitlines() if line.startswith("- ") and line[2:].strip()]
    return _VERDICT_BY_RU[match.group(1)], remarks
