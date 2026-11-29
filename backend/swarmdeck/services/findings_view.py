"""C10 / FIND-06: фильтры, «жирные» находки, сводка прохода и безопасный экспорт (CSV, Markdown).

Фильтры — типизированные: «только без карты» не пропускает неизвестное, гео неизвестное не проходит строгий фильтр. «Жирная» —
подтверждённая и выше настроенного порога ценности; пока оценка не посчитана (`worth_score is None`), находка не жирная.
Экспорт не исполняет и не раскрывает лишнего: префиксы формул экранируются, HTML/скрипты не проходят, из ссылки убираются
учётные данные, параметры и фрагмент.
"""

from __future__ import annotations

import csv
import io
from collections import Counter
from collections.abc import Iterable, Sequence
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from swarmdeck.wire.c10_findings import (
    CardRequirement,
    FindingRevision,
    FindingStatus,
    IngestKind,
    IngestResult,
    OfferKind,
    VerificationStatus,
)

HOT_WORTH_THRESHOLD = 7  # proposed (06.1 §5): порог владельца настраивается
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
CSV_COLUMNS = (
    "finding_id", "service", "offer_kind", "amounts", "card_requirement", "geo_allow", "geo_deny", "expires_at",
    "verification_status", "verified_at", "status", "favorite", "url",
)


class FindingFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    offer_kinds: list[OfferKind] | None = None
    statuses: list[FindingStatus] | None = None
    only_no_card: StrictBool = False  # card_requirement строго `none`; `unknown` не проходит
    verified_only: StrictBool = False  # только confirmed_terms с доказательством
    hide_expired: StrictBool = True
    geo_country: StrictStr | None = Field(default=None, pattern=r"^[A-Z]{2}$")


def _geo_ok(card: FindingRevision, country: str) -> bool:
    terms = card.terms
    if terms.geo_deny is not None and country in terms.geo_deny:
        return False
    if terms.geo_allow is None:
        return False  # неизвестное гео строгий фильтр не пропускает
    return terms.geo_allow == [] or country in terms.geo_allow  # [] — «нет ограничения» только по доказательству


def matches(card: FindingRevision, flt: FindingFilter) -> bool:
    if flt.offer_kinds is not None and card.terms.offer_kind not in flt.offer_kinds:
        return False
    if flt.statuses is not None and card.status not in flt.statuses:
        return False
    if flt.only_no_card and card.terms.card_requirement is not CardRequirement.none:
        return False
    if flt.verified_only and not card.verified_live:
        return False
    if flt.hide_expired and card.verification_status is VerificationStatus.expired:
        return False
    return flt.geo_country is None or _geo_ok(card, flt.geo_country)


def filter_findings(cards: Iterable[FindingRevision], flt: FindingFilter | None = None) -> list[FindingRevision]:
    chosen = flt or FindingFilter()
    return [card for card in cards if matches(card, chosen)]


def is_hot(card: FindingRevision, *, threshold: int = HOT_WORTH_THRESHOLD) -> bool:
    """Подтверждённая и с посчитанной ценностью не ниже порога; непосчитанная оценка — не «жирная»."""
    worth = card.assessment.worth_score
    return card.verified_live and worth is not None and worth >= threshold


def summarize_run(results: Sequence[IngestResult]) -> dict[str, int]:
    """Итог прохода: сколько новых, дополненных, подавленных (уже решённых), неясных; плюс сколько из новых не подтверждено."""
    kinds = Counter(result.kind.value for result in results)
    unconfirmed = sum(
        1
        for result in results
        if result.kind is IngestKind.created and result.finding is not None and not result.finding.verified_live
    )
    return {
        "new": kinds[IngestKind.created.value],
        "updated": kinds[IngestKind.enriched.value],
        "unchanged": kinds[IngestKind.unchanged.value],
        "suppressed": kinds[IngestKind.suppressed.value],
        "uncertain": kinds[IngestKind.uncertain.value],
        "new_unconfirmed": unconfirmed,
    }


# ---- экспорт -------------------------------------------------------------------------------------------


def public_url(url: str) -> str:
    """Ссылка для экспорта: только http(s), без учётных данных, параметров и фрагмента (они могут быть приватными)."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _amount_text(card: FindingRevision) -> str:
    parts = []
    for amount in card.terms.amounts:
        value = "?" if amount.amount is None else amount.amount
        unit = amount.unit_label or amount.unit.value
        parts.append(f"{value} {unit} {amount.period.value}".strip())
    return "; ".join(parts)  # каждая сумма отдельно — без сложения разных единиц и периодов


def _list_text(values: list[str] | None) -> str:
    return "?" if values is None else (",".join(values) or "без ограничений")


def csv_cell(value: str) -> str:
    """Экранирование против формул: ячейка, начинающаяся с `=`, `+`, `-`, `@` (и tab/CR), получает ведущий апостроф."""
    return "'" + value if value.startswith(_FORMULA_PREFIXES) else value


def _row(card: FindingRevision) -> list[str]:
    terms = card.terms
    values = [
        card.finding_id, terms.service_name, terms.offer_kind.value, _amount_text(card), terms.card_requirement.value,
        _list_text(terms.geo_allow), _list_text(terms.geo_deny), terms.expires_at or "?", card.verification_status.value,
        card.verified_at or "", card.status.value, "yes" if card.favorite else "no", public_url(terms.canonical_url),
    ]
    return [csv_cell(value) for value in values]


def to_csv(cards: Iterable[FindingRevision]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(CSV_COLUMNS)
    for card in cards:
        writer.writerow(_row(card))
    return out.getvalue()


def md_escape(value: str) -> str:
    """Markdown/HTML-безопасный текст: ни разметки, ни HTML, ни переводов строки внутри ячейки таблицы."""
    escaped = value.replace("\\", "\\\\")
    for char in ("`", "*", "_", "[", "]", "|", "#", "!"):
        escaped = escaped.replace(char, "\\" + char)
    escaped = escaped.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return " ".join(escaped.split())


def to_markdown(cards: Iterable[FindingRevision]) -> str:
    header = "| Сервис | Вид | Суммы | Карта | Проверка | Статус | Ссылка |\n|---|---|---|---|---|---|---|\n"
    rows = []
    for card in cards:
        terms = card.terms
        link = md_escape(public_url(terms.canonical_url))  # ссылка текстом, без активной разметки
        rows.append(
            "| " + " | ".join(
                md_escape(item)
                for item in (
                    terms.service_name, terms.offer_kind.value, _amount_text(card), terms.card_requirement.value,
                    card.verification_status.value, card.status.value,
                )
            ) + f" | {link} |"
        )
    return header + "\n".join(rows) + ("\n" if rows else "")
