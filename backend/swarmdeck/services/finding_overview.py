"""Обзор находок для панели: источник, тип, сколько обещает, смог ли агент забрать.

Отвечает на вопросы владельца, которых не было в C10: «из какого источника», «сколько это в деньгах»,
«агент забрал сам или нет» и «что вообще дают — API-ключ, сервис, кредиты». Считается из уже существующих
таблиц: `findings`, `claim_attempts`, `finding_evidence`, `evidence`, `search_profiles`. Ничего не пишет.

Суммы не складываются между разными единицами: `usd_total` — только доллары и кредиты с подписью в долларах.
Токены и запросы показываются отдельно, чтобы «100 токенов» не превращалось в «$100».
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.findings import (
    EvidenceRow,
    FindingEvidenceRow,
    FindingRow,
    OfferRevisionRow,
)
from swarmdeck.core.models.profiles import SearchProfileRow

KIND_LABELS: dict[str, str] = {
    "llm": "API-ключ / LLM",
    "hosting": "Хостинг",
    "proxy": "Прокси",
    "other": "Сервис / другое",
}

CLAIM_LABELS: dict[str, str] = {
    "none": "не пробовали",
    "planned": "запланировано",
    "waiting_owner": "нужно решение владельца",
    "submitted": "отправлено",
    "unknown": "исход неизвестен",
    "succeeded": "забрал сам",
    "failed": "не смог сам",
    "refused": "отказ по границе",
    "skipped": "пропущено",
}

CLAIM_BUCKETS: dict[str, tuple[str, ...]] = {
    "taken": ("succeeded",),
    "failed": ("failed", "unknown", "refused"),
    "pending": ("planned", "submitted", "waiting_owner"),
    "untouched": ("none", "skipped"),
}


@dataclass(frozen=True)
class FindingOverview:
    finding_id: str
    service_name: str
    service_id: str
    offer_kind: str
    offer_kind_label: str
    status: str
    verification_status: str
    worth_score: int | None
    effort_score: int | None
    usd_total: float | None
    amount_units: list[str]
    card_requirement: str
    claim_state: str
    claim_label: str
    claim_route: str
    claim_task_id: str | None
    attempt_note: str | None
    source_host: str | None
    source_kinds: list[str]
    profile_names: list[str]
    evidence_count: int
    canonical_url: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "service_name": self.service_name,
            "service_id": self.service_id,
            "offer_kind": self.offer_kind,
            "offer_kind_label": self.offer_kind_label,
            "status": self.status,
            "verification_status": self.verification_status,
            "worth_score": self.worth_score,
            "effort_score": self.effort_score,
            "usd_total": self.usd_total,
            "amount_units": self.amount_units,
            "card_requirement": self.card_requirement,
            "claim_state": self.claim_state,
            "claim_label": self.claim_label,
            "claim_route": self.claim_route,
            "claim_task_id": self.claim_task_id,
            "attempt_note": self.attempt_note,
            "source_host": self.source_host,
            "source_kinds": self.source_kinds,
            "profile_names": self.profile_names,
            "evidence_count": self.evidence_count,
            "canonical_url": self.canonical_url,
        }


def _host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host or host in {"127.0.0.1", "localhost"}:
        return None
    return host.removeprefix("www.")


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def usd_total(amounts: list[dict[str, Any]]) -> float | None:
    """Сумма в долларах: `usd` и `credits` с подписью, похожей на доллары. Иначе None (не выдумываем курс)."""
    total = Decimal(0)
    seen = False
    for item in amounts or []:
        if not isinstance(item, dict):
            continue
        unit = str(item.get("unit") or "")
        label = str(item.get("unit_label") or "").casefold()
        value = _decimal(item.get("amount"))
        if value is None or value < 0:
            continue
        if unit == "usd" or (unit == "credits" and ("$" in label or "usd" in label or "доллар" in label)):
            total += value
            seen = True
    return float(total) if seen else None


def _units(amounts: list[dict[str, Any]]) -> list[str]:
    seen: list[str] = []
    for item in amounts or []:
        if not isinstance(item, dict):
            continue
        unit = str(item.get("unit") or "")
        label = item.get("unit_label")
        text = f"{unit}:{label}" if label else unit
        if text and text not in seen:
            seen.append(text)
    return seen


def matches(
    item: FindingOverview,
    *,
    offer_kinds: list[str] | None = None,
    claim_bucket: str | None = None,
    source_host: str | None = None,
    has_usd: bool | None = None,
    min_usd: float | None = None,
    card: str | None = None,
    profile_name: str | None = None,
    search: str | None = None,
) -> bool:
    if offer_kinds and item.offer_kind not in offer_kinds:
        return False
    if claim_bucket and item.claim_state not in CLAIM_BUCKETS.get(claim_bucket, ()):
        return False
    if source_host and item.source_host != source_host and source_host not in item.source_kinds:
        return False
    if has_usd is True and item.usd_total is None:
        return False
    if has_usd is False and item.usd_total is not None:
        return False
    if min_usd is not None and (item.usd_total is None or item.usd_total < min_usd):
        return False
    if card and item.card_requirement != card:
        return False
    if profile_name and profile_name not in item.profile_names:
        return False
    if search:
        needle = search.casefold()
        haystack = " ".join([item.service_name, item.service_id, item.canonical_url, " ".join(item.profile_names)]).casefold()
        if needle not in haystack:
            return False
    return True


async def load(session: AsyncSession, *, owner_id: uuid.UUID, limit: int = 400) -> list[FindingOverview]:
    findings = (
        await session.scalars(
            select(FindingRow)
            .where(FindingRow.owner_id == owner_id)
            .order_by(FindingRow.last_seen_at.desc().nullslast(), FindingRow.finding_id)
            .limit(limit)
        )
    ).all()
    if not findings:
        return []
    ids = [row.finding_id for row in findings]
    revisions = {
        row.offer_revision_id: row
        for row in (
            await session.scalars(select(OfferRevisionRow).where(OfferRevisionRow.offer_identity_id.in_(
                select(FindingRow.offer_identity_id).where(FindingRow.finding_id.in_(ids))
            )))
        ).all()
    }
    attempts = {
        row.finding_id: row
        for row in (
            await session.scalars(select(ClaimAttempt).where(ClaimAttempt.finding_id.in_(ids)).order_by(ClaimAttempt.updated_at))
        ).all()
    }
    evidence_rows = (
        await session.execute(
            select(FindingEvidenceRow.finding_id, EvidenceRow.url, EvidenceRow.source_kind)
            .join(EvidenceRow, EvidenceRow.evidence_id == FindingEvidenceRow.evidence_id)
            .where(FindingEvidenceRow.finding_id.in_(ids))
        )
    ).all()
    evidence_by_finding: dict[uuid.UUID, list[tuple[str | None, str]]] = {}
    for finding_id, url, kind in evidence_rows:
        evidence_by_finding.setdefault(finding_id, []).append((url, kind))
    profile_ids = {pid for row in findings for pid in (row.profile_refs or [])}
    profiles = {
        row.profile_id: row.name
        for row in (await session.scalars(select(SearchProfileRow).where(SearchProfileRow.profile_id.in_(profile_ids)))).all()
    } if profile_ids else {}
    result: list[FindingOverview] = []
    for row in findings:
        revision = revisions.get(row.offer_revision_id)
        terms: dict[str, Any] = dict(revision.terms) if revision is not None else {}
        amounts = list(terms.get("amounts") or [])
        attempt = attempts.get(row.finding_id)
        evidence = evidence_by_finding.get(row.finding_id, [])
        hosts = [_host(url) for url, _kind in evidence]
        source_host = next((host for host in hosts if host), None) or _host(terms.get("canonical_url"))
        kinds = sorted({kind for _url, kind in evidence if kind})
        claim_state = "none" if attempt is None else attempt.state
        kind = str(terms.get("offer_kind") or "other")
        result.append(
            FindingOverview(
                finding_id=str(row.finding_id),
                service_name=str(terms.get("service_name") or terms.get("service_id") or "—"),
                service_id=str(terms.get("service_id") or ""),
                offer_kind=kind,
                offer_kind_label=KIND_LABELS.get(kind, "Сервис / другое"),
                status=row.status,
                verification_status=row.verification_status,
                worth_score=None if revision is None else _int((revision.assessment or {}).get("worth_score")),
                effort_score=None if revision is None else _int((revision.assessment or {}).get("effort_score")),
                usd_total=usd_total(amounts),
                amount_units=_units(amounts),
                card_requirement=str(terms.get("card_requirement") or "unknown"),
                claim_state=claim_state,
                claim_label=CLAIM_LABELS.get(claim_state, claim_state),
                claim_route="—" if attempt is None else attempt.route,
                claim_task_id=None if attempt is None or attempt.task_id is None else str(attempt.task_id),
                attempt_note=None if attempt is None else attempt.note,
                source_host=source_host,
                source_kinds=kinds,
                profile_names=sorted({profiles[pid] for pid in (row.profile_refs or []) if pid in profiles}),
                evidence_count=len(evidence),
                canonical_url=str(terms.get("canonical_url") or ""),
            )
        )
    return result


def _int(value: Any) -> int | None:
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def summary(items: list[FindingOverview]) -> dict[str, Any]:
    """Сводка: сколько находок, сколько забрано, сколько денег обещано и забрано, по источникам и типам."""
    by_source: dict[str, dict[str, Any]] = {}
    by_kind: dict[str, dict[str, Any]] = {}
    for item in items:
        for bucket, key in ((by_source, item.source_host or "неизвестно"), (by_kind, item.offer_kind_label)):
            entry = bucket.setdefault(
                key, {"count": 0, "taken": 0, "failed": 0, "expected_usd": 0.0, "taken_usd": 0.0}
            )
            entry["count"] += 1
            if item.claim_state == "succeeded":
                entry["taken"] += 1
                entry["taken_usd"] += item.usd_total or 0.0
            elif item.claim_state in CLAIM_BUCKETS["failed"]:
                entry["failed"] += 1
            entry["expected_usd"] += item.usd_total or 0.0
    return {
        "total": len(items),
        "taken": sum(1 for item in items if item.claim_state == "succeeded"),
        "failed": sum(1 for item in items if item.claim_state in CLAIM_BUCKETS["failed"]),
        "pending": sum(1 for item in items if item.claim_state in CLAIM_BUCKETS["pending"]),
        "untouched": sum(1 for item in items if item.claim_state in CLAIM_BUCKETS["untouched"]),
        "expected_usd": round(sum(item.usd_total or 0.0 for item in items), 2),
        "taken_usd": round(sum(item.usd_total or 0.0 for item in items if item.claim_state == "succeeded"), 2),
        "by_source": dict(sorted(by_source.items(), key=lambda pair: pair[1]["count"], reverse=True)),
        "by_kind": dict(sorted(by_kind.items(), key=lambda pair: pair[1]["count"], reverse=True)),
    }
