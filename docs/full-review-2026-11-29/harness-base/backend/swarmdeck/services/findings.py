"""C10: находки (FIND-01/03/04/05) — приём черновиков, дедуп по материальным условиям, решения и сроки хранения.

Главные правила:
* черновик — вывод недоверенной модели; `verified_live` и `confirmed_terms` считает только сервис по доверенным
  доказательствам (producer fetch/browser/tgreader, официальный источник, свежее наблюдение, тот же сайт);
* карточка — одна на (владелец, материальная ревизия); сумма с другой единицей или периодом — другая сумма, суммирования нет;
* «неизвестное стало известным» — обогащение, а не новая акция; «известное стало неизвестным» — `uncertain`: ни новой
  карточки, ни обхода решения владельца;
* решения taken/skip хранятся отдельно (владелец + ревизия) и переживают удаление карточки;
* обычные карточки живут 30 дней от создания ревизии, избранные вместе с доказательствами — пока владелец не снимет.
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import ValidationError
from sqlalchemy import delete, exists, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.artifacts import ArtifactRow
from swarmdeck.core.models.core import ExternalOperation
from swarmdeck.core.models.findings import (
    EvidenceRow,
    FindingEvidenceRow,
    FindingRow,
    OfferDecisionRow,
    OfferIdentityRow,
    OfferRevisionRow,
)
from swarmdeck.services import artifacts as artifact_service
from swarmdeck.services import events, official_domains, scoring
from swarmdeck.services.common import database_errors, db_now, invalid, revision_of, uuid_of
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.c10_findings import (
    CardRequirement,
    Decision,
    Evidence,
    EvidenceProducer,
    FindingDraft,
    FindingRevision,
    FindingStatus,
    IngestKind,
    IngestResult,
    ObservationStatus,
    OfferAssessment,
    OfferTerms,
    SourceKind,
    VerificationStatus,
)
from swarmdeck.wire.canonical import canonical_json
from swarmdeck.wire.errors import (
    ErrorCode,
    FieldError,
    SwarmError,
    error_from_guard,
    error_from_validation,
)
from swarmdeck.wire.types import format_time, int_to_rev, parse_time

log = logging.getLogger("swarmdeck.findings")

NORMALIZATION_VERSION = 2  # 2: NFC перед casefold
FRESHNESS = timedelta(days=7)  # proposed: насколько свежим должно быть наблюдение для confirmed_terms
RETENTION = timedelta(days=30)  # обычная карточка; якорь — создание материальной ревизии, а не повторное обнаружение
_CLOCK_SKEW = timedelta(minutes=5)
_TRACKING = ("utm_",)
_TRACKING_EXACT = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "yclid"})
_UNKNOWN = (None, "unknown")
_SCALARS = ("card_requirement", "geo_allow", "geo_deny", "eligibility", "starts_at", "expires_at", "promo_term")


# ---- нормализация -----------------------------------------------------------------------------------


def canonical_url(url: str) -> str:
    """Схема и хост в нижнем регистре, без фрагмента и счётчиков (проверенный allowlist); параметры, меняющие смысл, остаются."""
    parts = urlsplit(url.strip())
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING) and k.lower() not in _TRACKING_EXACT
    )
    host = (parts.hostname or "").lower()
    netloc = host if parts.port in (None, 80, 443) else f"{host}:{parts.port}"
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, urlencode(query), ""))


_REFERRAL_PARAMS = frozenset(
    {"ref", "refcode", "ref_code", "referral", "referral_code", "referrer", "invite", "invite_code", "invitation", "inviter",
     "aff", "aff_id", "affid", "affiliate", "affiliate_id"}
)
_REFERRAL_SEGMENTS = frozenset({"invite", "invites", "ref", "refer", "referral", "referrals"})
_NOT_A_CODE = frozenset({"terms", "program", "programs", "faq", "rules", "about", "help", "info", "details", "conditions", "policy", "how-it-works"})
_CODE = re.compile(r"[A-Za-z0-9_-]{4,64}")


def looks_referral(url: str) -> bool:
    """Реферальный адрес по самому адресу: личный код в параметре (`?ref=…`, `?invite=…`) или сразу после сегмента `/invite/`, `/ref/`.
    Страница программы без кода (`/referral`, `/referral/terms`) не считается. Сервер только добавляет метку: снять её модель не может."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if any(key.lower() in _REFERRAL_PARAMS and value.strip() for key, value in parse_qsl(parts.query, keep_blank_values=True)):
        return True
    segments = [s for s in parts.path.split("/") if s]
    return any(
        segment.lower() in _REFERRAL_SEGMENTS and i + 1 < len(segments)
        and _CODE.fullmatch(segments[i + 1]) is not None and segments[i + 1].lower() not in _NOT_A_CODE
        for i, segment in enumerate(segments)
    )


def _text_key(value: str | None) -> str | None:
    if value is None:
        return None
    collapsed = " ".join(unicodedata.normalize("NFC", value).split()).casefold()  # «é» одним знаком и с акцентом — одно и то же
    return collapsed or None


def _decimal_key(value: str | None) -> str | None:
    if value is None:
        return None
    return format(Decimal(value).normalize(), "f")


def normalize_terms(terms: OfferTerms, *, has_trusted_evidence: bool) -> dict[str, Any]:
    """Нормализованные условия (JSON). `none` по карте и `[]` по гео без доказательства — это неизвестное, а не факт."""
    data = terms.model_dump(mode="json")
    data["canonical_url"] = canonical_url(terms.canonical_url)
    if terms.card_requirement is CardRequirement.none and not has_trusted_evidence:
        data["card_requirement"] = CardRequirement.unknown.value
    if terms.geo_allow == [] and not has_trusted_evidence:
        data["geo_allow"] = None
    data["amounts"] = sorted(
        data["amounts"],
        key=lambda a: (a["unit"], a["unit_label"] or "", a["period"], a["scope"], a["amount"] or ""),
    )
    return data


def material_projection(normalized: Mapping[str, Any]) -> dict[str, Any]:
    """Только материальные ключи: суммы (единица, период, область), карта, гео, допуск, сроки, акция. Не URL и не описание."""
    return {
        "amounts": [
            {
                "amount": _decimal_key(a["amount"]),
                "unit": a["unit"],
                "unit_label": _text_key(a["unit_label"]),
                "period": a["period"],
                "scope": a["scope"],
            }
            for a in normalized["amounts"]
        ],
        "card_requirement": normalized["card_requirement"],
        "geo_allow": None if normalized["geo_allow"] is None else sorted(normalized["geo_allow"]),
        "geo_deny": None if normalized["geo_deny"] is None else sorted(normalized["geo_deny"]),
        "eligibility": _text_key(normalized["eligibility"]),
        "starts_at": normalized["starts_at"],
        "expires_at": normalized["expires_at"],
        "promo_term": _text_key(normalized["promo_term"]),
    }


def material_digest(projection: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(projection)).hexdigest()


@dataclass(frozen=True)
class Comparison:
    kind: str  # same | enriched | material_change | uncertain
    changed: tuple[str, ...] = ()
    lost: tuple[str, ...] = ()
    gained: tuple[str, ...] = ()


def _amount_key(amount: Mapping[str, Any]) -> tuple[str, str | None]:
    return amount["unit"], amount["unit_label"]


def compare_terms(old: Mapping[str, Any], new: Mapping[str, Any]) -> Comparison:
    """same | enriched | material_change | uncertain по проекциям. Отсутствующее и `unknown` — неизвестное."""
    changed: list[str] = []
    lost: list[str] = []
    gained: list[str] = []

    def scalar(name: str, before: Any, after: Any) -> None:
        if before == after:
            return
        if before in _UNKNOWN:
            gained.append(name)
        elif after in _UNKNOWN:
            lost.append(name)
        else:
            changed.append(name)

    for name in _SCALARS:
        scalar(name, old[name], new[name])

    old_by: dict[tuple[str, str | None], list[Mapping[str, Any]]] = {}
    new_by: dict[tuple[str, str | None], list[Mapping[str, Any]]] = {}
    for amount in old["amounts"]:
        old_by.setdefault(_amount_key(amount), []).append(amount)
    for amount in new["amounts"]:
        new_by.setdefault(_amount_key(amount), []).append(amount)
    for key in sorted(set(old_by) | set(new_by), key=str):
        before, after = old_by.get(key, []), new_by.get(key, [])
        label = f"amounts:{key[0]}"
        if before == after:
            continue
        if not before:
            gained.append(label)
        elif not after:
            lost.append(label)
        elif len(before) == len(after) == 1:
            for sub in ("amount", "period", "scope"):
                scalar(f"{label}.{sub}", before[0][sub], after[0][sub])
        else:
            changed.append(label)  # несколько сумм одной единицы: другой набор — материальная правка

    if changed:
        return Comparison("material_change", tuple(changed), tuple(lost), tuple(gained))
    if lost:
        return Comparison("uncertain", (), tuple(lost), tuple(gained))
    if gained:
        return Comparison("enriched", (), (), tuple(gained))
    return Comparison("same")


def _merge_known(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Дополнить неизвестные поля известными; известное не перезаписывается."""
    merged = dict(old)
    for name in _SCALARS:
        if merged.get(name) in _UNKNOWN and new[name] not in _UNKNOWN:
            merged[name] = new[name]
    amounts = [dict(a) for a in old["amounts"]]
    present = {_amount_key(a) for a in amounts}
    for amount in amounts:
        match = next((n for n in new["amounts"] if _amount_key(n) == _amount_key(amount)), None)
        if match is not None:
            for field in ("amount", "period", "scope", "conditions"):
                if amount.get(field) in _UNKNOWN and match.get(field) not in _UNKNOWN:
                    amount[field] = match[field]
    amounts += [dict(n) for n in new["amounts"] if _amount_key(n) not in present]
    merged["amounts"] = amounts
    return merged


def _enrich(revision: OfferRevisionRow, normalized: Mapping[str, Any]) -> bool:
    """Дополняет условия ревизии известным из нового черновика; True — что-то действительно добавилось (ревизия карточки растёт)."""
    merged = _merge_known(revision.terms, normalized)
    if merged == revision.terms:
        return False
    revision.terms = merged
    assessment = _assessment(merged)
    assessment["reasons"] = revision.assessment.get("reasons", [])
    if "verdict" in revision.assessment:  # вердикт проверяльщика — не свойство условий: дополнение их не сбрасывает
        assessment["verdict"] = revision.assessment["verdict"]
    revision.assessment = assessment
    return True


def _summary(comparison: Comparison) -> str:
    parts = [f"изменено: {', '.join(comparison.changed)}"]
    if comparison.lost:
        parts.append(f"стало неизвестным: {', '.join(comparison.lost)}")
    if comparison.gained:
        parts.append(f"стало известным: {', '.join(comparison.gained)}")
    return "; ".join(parts)


# ---- доказательства и проверка ----------------------------------------------------------------------


def _evidence_dto(row: EvidenceRow) -> Evidence:
    return Evidence(
        evidence_id=str(row.evidence_id),
        operation_id=str(row.operation_id),
        artifact_id=str(row.artifact_id),
        producer=EvidenceProducer(row.producer),
        url=row.url,
        source_kind=SourceKind(row.source_kind),
        observation_status=ObservationStatus(row.observation_status),
        observed_at=format_time(row.observed_at),
        content_digest=row.content_digest,
        classification=row.classification,  # type: ignore[arg-type]
        quote=row.quote,
        quote_locator=row.quote_locator,
        interpretation=row.interpretation,
    )


@database_errors
async def record_evidence(
    session: AsyncSession,
    *,
    operation_id: uuid.UUID | str,
    artifact_id: uuid.UUID | str,
    producer: EvidenceProducer | str,
    source_kind: SourceKind | str,
    observation_status: ObservationStatus | str,
    observed_at: datetime,
    url: str | None = None,
    quote: str | None = None,
    quote_locator: str | None = None,
    interpretation: str | None = None,
    credentials_redacted: bool = False,
) -> Evidence:
    """Запись наблюдения доверенным слоем (fetch/browser/tgreader), не моделью. Хеш и класс берутся у артефакта, а не от
    вызывающего; содержимое класса `secret` в обычную запись не копируется."""
    try:
        operation_uuid, artifact_uuid = uuid_of(operation_id), uuid_of(artifact_id)
        checked = (
            EvidenceProducer(producer), SourceKind(source_kind), ObservationStatus(observation_status),
        )
        if observed_at.tzinfo is None:
            raise ValueError("naive")
        assert_no_secrets([url, quote, quote_locator, interpretation])
        if quote is not None and len(quote.encode()) > 1024:
            raise ValueError("quote")
    except (ValidationError, ValueError) as exc:
        raise invalid() from exc
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    operation = await session.get(ExternalOperation, operation_uuid)
    artifact = await session.get(ArtifactRow, artifact_uuid)
    if operation is None or artifact is None or artifact.state != "available":
        raise SwarmError(ErrorCode.not_found)
    if operation.result_artifact_id != artifact.artifact_id:
        raise invalid()  # артефакт должен быть результатом ЭТОЙ операции, а не произвольным файлом владельца
    if artifact.classification == "secret" and (quote is not None or interpretation is not None):
        raise invalid()
    row = EvidenceRow(
        evidence_id=uuid.uuid4(), operation_id=operation.operation_id, artifact_id=artifact.artifact_id,
        producer=checked[0].value, url=url, source_kind=checked[1].value, observation_status=checked[2].value,
        observed_at=observed_at, content_digest=artifact.content_digest, classification=artifact.classification,
        quote=quote, quote_locator=quote_locator, interpretation=interpretation, credentials_redacted=credentials_redacted,
    )
    session.add(row)
    await session.flush()
    return _evidence_dto(row)


def _same_site(evidence_url: str | None, offer_url: str) -> bool:
    if not evidence_url:
        return False
    a = (urlsplit(evidence_url).hostname or "").lower().removeprefix("www.")
    b = (urlsplit(offer_url).hostname or "").lower().removeprefix("www.")
    return bool(a) and bool(b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


async def _offer_official(session: AsyncSession, canonical: str) -> bool:
    """Адрес самого предложения тоже должен быть в списке официальных доменов владельца: страница родительского домена не
    подтверждает предложение на поддомене, которого владелец в список не вносил (для всего поддерева есть запись `*.домен`)."""
    return await official_domains.classify(session, canonical) is SourceKind.official


def verify(
    terms: Mapping[str, Any], evidence: Sequence[EvidenceRow], *, now: datetime, offer_official: bool
) -> tuple[VerificationStatus, datetime | None]:
    """confirmed_terms — только по доверенному, официальному, свежему и доступному наблюдению того же сайта, если и адрес
    самого предложения официальный (`offer_official`, см. `_offer_official`). Подтверждает условия на указанное время, а не
    выдачу кредита."""
    expires = terms.get("expires_at")
    if expires is not None and parse_time(expires) <= now:
        return VerificationStatus.expired, None
    if not offer_official:
        return VerificationStatus.unconfirmed, None
    good = [
        e
        for e in evidence
        if e.observation_status == ObservationStatus.available.value
        and e.source_kind == SourceKind.official.value
        and e.classification != "secret"
        and _same_site(e.url, terms["canonical_url"])
        and now - FRESHNESS <= e.observed_at <= now + _CLOCK_SKEW
    ]
    if not good:
        return VerificationStatus.unconfirmed, None
    return VerificationStatus.confirmed_terms, max(e.observed_at for e in good)


# ---- хранение и чтение ------------------------------------------------------------------------------


def _assessment(normalized: Mapping[str, Any], *, expires_text: str | None = None) -> dict[str, Any]:
    """Оценки (усилие/ценность) не выдумываются: `null` и список неизвестных входов. Срок из текста — дословно, а не как дата."""
    unknown = [name for name in ("card_requirement", "geo_allow", "eligibility", "expires_at") if normalized[name] in _UNKNOWN]
    reasons = [] if expires_text is None else [f"Срок по тексту источника (дословно): {' '.join(expires_text.split())}"]
    return OfferAssessment(unknown_inputs=unknown, reasons=reasons).model_dump(mode="json")


async def _evidence_of(session: AsyncSession, finding_id: uuid.UUID) -> list[EvidenceRow]:
    return list(
        await session.scalars(
            select(EvidenceRow)
            .join(FindingEvidenceRow, FindingEvidenceRow.evidence_id == EvidenceRow.evidence_id)
            .where(FindingEvidenceRow.finding_id == finding_id)
            .order_by(EvidenceRow.observed_at, EvidenceRow.evidence_id)
        )
    )


async def _dto(session: AsyncSession, finding: FindingRow) -> FindingRevision:
    revision = await session.get(OfferRevisionRow, finding.offer_revision_id, populate_existing=True)
    assert revision is not None
    evidence = await _evidence_of(session, finding.finding_id)
    status = VerificationStatus(finding.verification_status)
    now = await db_now(session)
    if status is VerificationStatus.confirmed_terms and (finding.verified_at is None or now - finding.verified_at > FRESHNESS):
        status = VerificationStatus.unconfirmed  # подтверждение не бессрочно: протухшее показывается как неподтверждённое
    expires = revision.terms.get("expires_at")
    if expires is not None and parse_time(expires) <= now:
        status = VerificationStatus.expired  # срок акции вышел после подтверждения: «живой» карточка быть не может
    terms = OfferTerms.model_validate(revision.terms)
    verified = status is VerificationStatus.confirmed_terms and bool(evidence)
    computed = scoring.score(terms, verified=verified, now=now)
    stored = OfferAssessment.model_validate(revision.assessment)
    assessment = stored.model_copy(
        update={
            "effort_score": computed.effort_score,
            "worth_score": computed.worth_score,
            "reasons": [*computed.reasons, *stored.reasons],
            "unknown_inputs": list(dict.fromkeys([*stored.unknown_inputs, *computed.unknown_inputs])),
        }
    )
    return FindingRevision(
        finding_id=str(finding.finding_id),
        revision=int_to_rev(finding.revision),
        offer_identity_id=str(finding.offer_identity_id),
        offer_revision_id=str(finding.offer_revision_id),
        normalization_version=int_to_rev(revision.normalization_version),
        material_digest=revision.material_digest,
        previous_offer_revision_id=(
            None if revision.previous_offer_revision_id is None else str(revision.previous_offer_revision_id)
        ),
        change_summary=revision.change_summary,
        status=FindingStatus(finding.status),
        favorite=finding.favorite,
        is_referral=finding.is_referral,
        credentials_in_post=finding.credentials_in_post,
        verification_status=status,
        verified_live=verified,
        verified_at=None if finding.verified_at is None else format_time(finding.verified_at),
        evidence_ids=[str(e.evidence_id) for e in evidence],
        terms=terms,
        assessment=assessment,
    )


async def _emit_changed(session: AsyncSession, finding: FindingRow) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=EventType.finding_changed.value,
            entity_type=EntityType.finding.value,
            entity_id=finding.finding_id,
            entity_revision=finding.revision,
            correlation_id=uuid.uuid4(),
            payload={"invalidate": True, "reason": "changed"},
        ),
    )


async def _lock_finding(session: AsyncSession, owner_id: uuid.UUID, finding_id: uuid.UUID | str) -> FindingRow:
    row = await session.scalar(
        select(FindingRow)
        .where(FindingRow.finding_id == uuid_of(finding_id), FindingRow.owner_id == owner_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)  # чужая и отсутствующая карточки неразличимы
    return row


def _check_revision(row: FindingRow, expected: str) -> None:
    if row.revision != revision_of(expected):
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))


@database_errors
async def get_finding(
    session: AsyncSession, *, owner_id: uuid.UUID | str, finding_id: uuid.UUID | str
) -> FindingRevision:
    row = await session.scalar(
        select(FindingRow)
        .where(FindingRow.finding_id == uuid_of(finding_id), FindingRow.owner_id == uuid_of(owner_id))
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return await _dto(session, row)


@database_errors
async def list_findings(
    session: AsyncSession, *, owner_id: uuid.UUID | str, status: FindingStatus | None = None, limit: int = 50
) -> list[FindingRevision]:
    stmt = select(FindingRow).where(FindingRow.owner_id == uuid_of(owner_id))
    if status is not None:
        stmt = stmt.where(FindingRow.status == status.value)
    stmt = stmt.order_by(FindingRow.created_at.desc(), FindingRow.finding_id).limit(max(1, min(limit, 200)))
    rows = await session.scalars(stmt.execution_options(populate_existing=True))
    return [await _dto(session, row) for row in rows]


# ---- приём черновика --------------------------------------------------------------------------------


async def _load_evidence(
    session: AsyncSession, owner_id: uuid.UUID, task_id: uuid.UUID, ids: Sequence[str]
) -> list[EvidenceRow]:
    """Доказательства записаны доверенным слоем для ЭТОЙ задачи и этого владельца: чужие неотличимы от отсутствующих."""
    if not ids:
        return []
    wanted = {uuid.UUID(value) for value in ids}
    rows = list(
        (
            await session.execute(
                select(EvidenceRow)
                .join(ExternalOperation, ExternalOperation.operation_id == EvidenceRow.operation_id)
                .join(ArtifactRow, ArtifactRow.artifact_id == EvidenceRow.artifact_id)
                .where(
                    EvidenceRow.evidence_id.in_(wanted),
                    ExternalOperation.task_id == task_id,
                    ArtifactRow.owner_id == owner_id,
                )
            )
        ).scalars()
    )
    if {row.evidence_id for row in rows} != wanted:
        raise SwarmError(ErrorCode.not_found)
    return rows


async def _identity(session: AsyncSession, normalized: Mapping[str, Any]) -> OfferIdentityRow:
    key = {
        "service_id": normalized["service_id"],
        "offer_kind": normalized["offer_kind"],
        "plan_ref": normalized["plan_ref"] or "",
        "campaign_ref": normalized["campaign_ref"] or "",
        "normalization_version": NORMALIZATION_VERSION,
    }
    # два профиля, нашедших одно предложение, идут по одному: ревизия и первое уведомление — одни. Блокировка — по ключу
    # идентичности (advisory, до конца транзакции): строке идентичности права UPDATE у runtime не нужны
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("offer:" + "|".join(map(str, key.values())), 0))))
    await session.execute(
        pg_insert(OfferIdentityRow).values(offer_identity_id=uuid.uuid4(), **key).on_conflict_do_nothing()
    )
    row = await session.scalar(
        select(OfferIdentityRow)
        .where(*[getattr(OfferIdentityRow, name) == value for name, value in key.items()])
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _link_evidence(session: AsyncSession, finding: FindingRow, evidence: Sequence[EvidenceRow]) -> bool:
    existing = set(
        await session.scalars(
            select(FindingEvidenceRow.evidence_id).where(FindingEvidenceRow.finding_id == finding.finding_id)
        )
    )
    added = False
    for row in evidence:
        if row.evidence_id not in existing:
            session.add(FindingEvidenceRow(finding_id=finding.finding_id, evidence_id=row.evidence_id))
            added = True
    if added:
        await session.flush()
    return added


@database_errors
async def ingest_finding(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    task_id: uuid.UUID | str,
    draft: FindingDraft | Mapping[str, Any],
) -> IngestResult:
    """Принять черновик. Результат: created / enriched / unchanged / suppressed / uncertain (см. `IngestKind`)."""
    owner, task = uuid_of(owner_id), uuid_of(task_id)
    if not isinstance(draft, FindingDraft):
        try:
            draft = FindingDraft.model_validate(draft)
        except ValidationError as exc:
            raise error_from_validation(exc) from exc
    try:
        assert_no_secrets(draft.model_dump(mode="json"))  # ключ из поста в карточку не копируется (→ п. B6)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    evidence = await _load_evidence(session, owner, task, draft.evidence_ids)
    # признаки, которые назначает сервер: модель может их только поднять, но не снять
    draft = draft.model_copy(update={
        "is_referral": draft.is_referral or looks_referral(draft.terms.canonical_url),
        "credentials_in_post": draft.credentials_in_post or any(row.credentials_redacted for row in evidence),
    })
    now = await db_now(session)
    offer_url = canonical_url(draft.terms.canonical_url)
    site_proof = verify(
        {"canonical_url": offer_url, "expires_at": None}, evidence, now=now, offer_official=await _offer_official(session, offer_url)
    )[0]
    normalized = normalize_terms(draft.terms, has_trusted_evidence=site_proof is VerificationStatus.confirmed_terms)
    projection = material_projection(normalized)
    digest = material_digest(projection)
    identity = await _identity(session, normalized)
    revisions = list(
        await session.scalars(
            select(OfferRevisionRow)
            .where(OfferRevisionRow.offer_identity_id == identity.offer_identity_id)
            .order_by(OfferRevisionRow.created_at.desc(), OfferRevisionRow.offer_revision_id)
            .execution_options(populate_existing=True)
        )
    )
    same = next((r for r in revisions if r.material_digest == digest), None)
    if same is not None:
        lost = compare_terms(material_projection(same.terms), projection)
        if lost.kind == "uncertain":  # ревизию уже дополнили, а этот черновик беднее: известное стало бы неизвестным
            card = await session.scalar(
                select(FindingRow)
                .where(FindingRow.owner_id == owner, FindingRow.offer_revision_id == same.offer_revision_id)
                .execution_options(populate_existing=True)
            )
            return IngestResult(
                kind=IngestKind.uncertain,
                finding=None if card is None else await _dto(session, card),
                reasons=[f"стало неизвестным: {name}" for name in lost.lost],
            )
        return await _seen_again(session, owner, draft, same, evidence, now, enriched=_enrich(same, normalized))

    latest = revisions[0] if revisions else None
    if latest is None:
        return await _create(session, owner, identity, normalized, digest, None, None, draft, evidence, now)

    comparison = compare_terms(material_projection(latest.terms), projection)
    if comparison.kind == "material_change":
        return await _create(
            session, owner, identity, normalized, digest, latest, _summary(comparison), draft, evidence, now
        )
    if comparison.kind == "uncertain":
        card = await session.scalar(
            select(FindingRow)
            .where(FindingRow.owner_id == owner, FindingRow.offer_revision_id == latest.offer_revision_id)
            .execution_options(populate_existing=True)
        )
        reasons = [f"стало неизвестным: {name}" for name in comparison.lost]
        return IngestResult(
            kind=IngestKind.uncertain, finding=None if card is None else await _dto(session, card), reasons=reasons
        )
    # same: материально то же, но неизвестные мелочи (например, `conditions` суммы) могли стать известными; enriched — крупнее
    return await _seen_again(session, owner, draft, latest, evidence, now, enriched=_enrich(latest, normalized))


async def _new_card(
    session: AsyncSession,
    owner: uuid.UUID,
    revision: OfferRevisionRow,
    draft: FindingDraft,
    evidence: Sequence[EvidenceRow],
    now: datetime,
) -> FindingRow:
    status, verified_at = verify(
        revision.terms, evidence, now=now, offer_official=await _offer_official(session, revision.terms["canonical_url"])
    )
    finding = FindingRow(
        finding_id=uuid.uuid4(),
        revision=1,
        owner_id=owner,
        offer_identity_id=revision.offer_identity_id,
        offer_revision_id=revision.offer_revision_id,
        status=FindingStatus.new.value,
        favorite=False,
        is_referral=draft.is_referral,
        credentials_in_post=draft.credentials_in_post,
        verification_status=status.value,
        verified_at=verified_at,
        profile_refs=[uuid.UUID(draft.profile_ref)],
    )
    session.add(finding)
    await session.flush()
    await _link_evidence(session, finding, evidence)
    await _emit_changed(session, finding)
    return finding


async def _create(
    session: AsyncSession,
    owner: uuid.UUID,
    identity: OfferIdentityRow,
    normalized: dict[str, Any],
    digest: str,
    previous: OfferRevisionRow | None,
    summary: str | None,
    draft: FindingDraft,
    evidence: Sequence[EvidenceRow],
    now: datetime,
) -> IngestResult:
    revision = OfferRevisionRow(
        offer_revision_id=uuid.uuid4(),
        offer_identity_id=identity.offer_identity_id,
        normalization_version=NORMALIZATION_VERSION,
        material_digest=digest,
        previous_offer_revision_id=None if previous is None else previous.offer_revision_id,
        change_summary=summary,
        terms=normalized,
        assessment=_assessment(normalized, expires_text=draft.expires_text),
    )
    session.add(revision)
    await session.flush()
    finding = await _new_card(session, owner, revision, draft, evidence, now)
    if previous is not None:  # прежняя карточка: условия изменились, историческая цитата не переписывается
        old = await session.scalar(
            select(FindingRow)
            .where(FindingRow.owner_id == owner, FindingRow.offer_revision_id == previous.offer_revision_id)
            .with_for_update()
        )
        if old is not None and old.verification_status != VerificationStatus.changed_terms.value:
            old.verification_status = VerificationStatus.changed_terms.value
            old.revision += 1
            await session.flush()
    return IngestResult(kind=IngestKind.created, finding=await _dto(session, finding))


async def _seen_again(
    session: AsyncSession,
    owner: uuid.UUID,
    draft: FindingDraft,
    revision: OfferRevisionRow,
    evidence: Sequence[EvidenceRow],
    now: datetime,
    *,
    enriched: bool = False,
) -> IngestResult:
    decision = await session.get(OfferDecisionRow, (owner, revision.offer_revision_id))
    finding = await session.scalar(
        select(FindingRow)
        .where(FindingRow.owner_id == owner, FindingRow.offer_revision_id == revision.offer_revision_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if decision is not None:  # taken/skip: повторно не показываем и карточку ради этого не восстанавливаем
        if finding is not None:
            finding.last_seen_at = now
        return IngestResult(
            kind=IngestKind.suppressed, finding=None if finding is None else await _dto(session, finding)
        )
    if finding is None:  # карточку уже удалил срок хранения, решения нет — предложение снова актуально
        # решение владельца и очистка могли пройти между первым чтением и этим: tombstone перечитывается заново
        if await session.get(OfferDecisionRow, (owner, revision.offer_revision_id), populate_existing=True) is not None:
            return IngestResult(kind=IngestKind.suppressed, finding=None)
        card = await _new_card(session, owner, revision, draft, evidence, now)
        return IngestResult(kind=IngestKind.created, finding=await _dto(session, card))

    changed = enriched
    profile = uuid.UUID(draft.profile_ref)
    if profile not in finding.profile_refs:
        finding.profile_refs = [*finding.profile_refs, profile]  # два профиля — одна карточка, оба в ссылках
        changed = True
    if draft.is_referral and not finding.is_referral:
        finding.is_referral, changed = True, True  # хотя бы один источник дал реферальную ссылку — карточка предупреждает
    if draft.credentials_in_post and not finding.credentials_in_post:
        finding.credentials_in_post, changed = True, True  # в каком-то из источников был ключ: флаг поднимается и не снимается
    if await _link_evidence(session, finding, evidence):
        changed = True
    status, verified_at = verify(
        revision.terms, await _evidence_of(session, finding.finding_id), now=now,
        offer_official=await _offer_official(session, revision.terms["canonical_url"]),
    )
    verification_moved = status.value != finding.verification_status
    stale_before = finding.verified_at is None or now - finding.verified_at > FRESHNESS
    refreshed = not verification_moved and verified_at is not None and (finding.verified_at is None or verified_at > finding.verified_at)
    if verification_moved or refreshed:  # статус тот же, но свежее доказательство продлевает подтверждение (иначе устаревшая карточка не оживала бы)
        finding.verification_status, finding.verified_at = status.value, verified_at
        changed = True
    finding.last_seen_at = now
    if changed:
        finding.revision += 1
    await session.flush()
    if verification_moved or (refreshed and stale_before):
        await _emit_changed(session, finding)  # без видимой смены проверки — тихое дополнение, второго уведомления нет
    return IngestResult(
        kind=IngestKind.enriched if changed else IngestKind.unchanged, finding=await _dto(session, finding)
    )


# ---- решения владельца, избранное, обновления --------------------------------------------------------


@database_errors
async def decide(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    finding_id: uuid.UUID | str,
    expected_revision: str,
    decision: Decision | str,
    command_id: uuid.UUID | str | None = None,
) -> FindingRevision:
    """taken/skip записываются отдельно и переживают удаление карточки; later — только статус (снимает прежнее решение)."""
    try:
        chosen = Decision(decision)
    except ValueError as exc:
        raise invalid() from exc
    owner = uuid_of(owner_id)
    row = await _lock_finding(session, owner, finding_id)
    _check_revision(row, expected_revision)
    target = FindingStatus(chosen.value)
    if row.status == target.value:
        return await _dto(session, row)
    if chosen in (Decision.taken, Decision.skip):
        await session.execute(
            pg_insert(OfferDecisionRow)
            .values(
                owner_id=owner,
                offer_revision_id=row.offer_revision_id,
                decision=chosen.value,
                command_id=None if command_id is None else uuid_of(command_id),
            )
            .on_conflict_do_update(
                index_elements=[OfferDecisionRow.owner_id, OfferDecisionRow.offer_revision_id],
                set_={"decision": chosen.value, "decided_at": func.now()},
            )
        )
    else:
        await session.execute(
            delete(OfferDecisionRow).where(
                OfferDecisionRow.owner_id == owner, OfferDecisionRow.offer_revision_id == row.offer_revision_id
            )
        )
    row.status = target.value
    row.revision += 1
    await session.flush()
    await _emit_changed(session, row)
    return await _dto(session, row)


@database_errors
async def set_favorite(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    finding_id: uuid.UUID | str,
    expected_revision: str,
    favorite: bool,
) -> FindingRevision:
    """Избранное закрепляет исходные доказательства. Нет оригинала — честный отказ, а не «сохранено»."""
    if type(favorite) is not bool:
        raise invalid()
    owner = uuid_of(owner_id)
    row = await _lock_finding(session, owner, finding_id)
    _check_revision(row, expected_revision)
    if row.favorite == favorite:
        return await _dto(session, row)
    artifact_ids = sorted({e.artifact_id for e in await _evidence_of(session, row.finding_id)})
    try:
        async with session.begin_nested():  # все закрепления или ни одного
            for artifact_id in artifact_ids:
                if favorite:
                    await artifact_service.pin_artifact(
                        session, owner_id=owner, artifact_id=artifact_id, kind="favorite", ref_id=row.finding_id
                    )
                else:
                    try:
                        await artifact_service.unpin_artifact(
                            session, owner_id=owner, artifact_id=artifact_id, kind="favorite", ref_id=row.finding_id
                        )
                    except SwarmError as exc:
                        if exc.code is not ErrorCode.not_found:
                            raise
    except SwarmError as exc:
        if exc.code is ErrorCode.not_found and favorite:
            raise SwarmError(
                ErrorCode.state_conflict, field_errors=[FieldError(field="evidence", code="evidence_missing")]
            ) from None
        raise
    row.favorite = favorite
    row.revision += 1
    await session.flush()
    await _emit_changed(session, row)
    return await _dto(session, row)


def _checked_update(kind: VerificationStatus | str, note: str) -> VerificationStatus:
    try:
        status = VerificationStatus(kind)
    except ValueError as exc:
        raise invalid() from exc
    if status not in (VerificationStatus.expired, VerificationStatus.changed_terms) or not note.strip():
        raise invalid()
    try:
        assert_no_secrets(note)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    return status


@database_errors
async def apply_update(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    finding_id: uuid.UUID | str,
    expected_revision: str,
    kind: VerificationStatus | str,
    note: str,
) -> FindingRevision:
    """UPD-пост («закончилось», «пофиксили»): карточка получает `expired`/`changed_terms` с дословной пометкой, новой активной
    карточки не создаётся, доверенным подтверждением это не становится."""
    status = _checked_update(kind, note)
    owner = uuid_of(owner_id)
    row = await _lock_finding(session, owner, finding_id)
    _check_revision(row, expected_revision)
    revision = await session.get(OfferRevisionRow, row.offer_revision_id, populate_existing=True)
    assert revision is not None
    assessment = OfferAssessment.model_validate(revision.assessment)
    reasons = [*assessment.reasons, f"Пометка из источника: {' '.join(note.split())}"[:512]]
    revision.assessment = assessment.model_copy(update={"reasons": reasons}).model_dump(mode="json")
    row.verification_status = status.value
    row.revision += 1
    await session.flush()
    await _emit_changed(session, row)
    return await _dto(session, row)


@dataclass(frozen=True)
class UpdateOutcome:
    kind: str  # applied | no_match | ambiguous
    finding: FindingRevision | None = None


@database_errors
async def apply_source_update(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    task_id: uuid.UUID | str,
    service_id: str,
    offer_kind: str,
    plan_ref: str | None,
    campaign_ref: str | None,
    kind: VerificationStatus | str,
    note: str,
    evidence_ids: Sequence[str],
) -> UpdateOutcome:
    """UPD-пост от агента: находит карточку по предложению и ставит `expired`/`changed_terms` через `apply_update`.

    Новой карточки не создаётся. Нужно доказательство из fetch этой задачи (откуда пометка). Если план/кампания не названы
    и под сервис подходит больше одной карточки — ничего не меняется (`ambiguous`): «закончилось» нельзя навесить на все.
    """
    owner, task = uuid_of(owner_id), uuid_of(task_id)
    _checked_update(kind, note)
    if not evidence_ids or len(evidence_ids) > 10:
        raise invalid()
    await _load_evidence(session, owner, task, evidence_ids)
    wanted = {"service_id": service_id, "offer_kind": offer_kind}
    if plan_ref:
        wanted["plan_ref"] = plan_ref
    if campaign_ref:
        wanted["campaign_ref"] = campaign_ref
    query = (
        select(FindingRow, OfferIdentityRow)
        .join(OfferIdentityRow, OfferIdentityRow.offer_identity_id == FindingRow.offer_identity_id)
        .where(FindingRow.owner_id == owner, OfferIdentityRow.normalization_version == NORMALIZATION_VERSION)
        .where(*[getattr(OfferIdentityRow, name) == value for name, value in wanted.items()])
        .order_by(FindingRow.created_at.desc())
    )
    rows = (await session.execute(query)).all()
    latest: dict[uuid.UUID, FindingRow] = {}
    for card, identity in rows:  # по одной (последней) карточке на предложение
        latest.setdefault(identity.offer_identity_id, card)
    if not latest:
        return UpdateOutcome("no_match")
    if len(latest) > 1:
        return UpdateOutcome("ambiguous")
    card = next(iter(latest.values()))
    updated = await apply_update(
        session, owner_id=owner, finding_id=card.finding_id, expected_revision=int_to_rev(card.revision), kind=kind, note=note
    )
    return UpdateOutcome("applied", updated)


# ---- срок хранения ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class PurgeReport:
    findings: int
    evidence: int


@database_errors
async def purge_expired(
    session: AsyncSession, *, now: datetime | None = None, retention: timedelta = RETENTION, limit: int = 500
) -> PurgeReport:
    """Удаляет обычные карточки старше срока (от создания ревизии, не от повторного обнаружения) и только их непривязанные
    доказательства. Избранные, решения taken/skip, ревизии и идентичности остаются: решение хранится отдельно от карточки."""
    moment = now or datetime.now(UTC)
    cutoff = moment - retention
    candidates = list(
        await session.scalars(
            select(FindingRow.finding_id)
            .where(FindingRow.favorite.is_(False), FindingRow.created_at < cutoff)
            .order_by(FindingRow.created_at)
            .limit(limit)
        )
    )
    if not candidates:
        return PurgeReport(0, 0)
    evidence_ids = set(
        await session.scalars(select(FindingEvidenceRow.evidence_id).where(FindingEvidenceRow.finding_id.in_(candidates)))
    )
    # условие повторяется в самом DELETE: карточка, ставшая избранной (или обновлённая владельцем), пока мы ждали её блокировку,
    # удаляется только если и теперь подходит; связи удаляет каскад внешнего ключа
    deleted = (
        await session.execute(
            delete(FindingRow)
            .where(FindingRow.finding_id.in_(candidates), FindingRow.favorite.is_(False), FindingRow.created_at < cutoff)
            .returning(FindingRow.finding_id)
        )
    ).all()
    removed = 0
    if evidence_ids:
        orphan = delete(EvidenceRow).where(
            EvidenceRow.evidence_id.in_(evidence_ids),
            ~exists().where(FindingEvidenceRow.evidence_id == EvidenceRow.evidence_id),
        )
        removed = (await session.execute(orphan)).rowcount or 0
    return PurgeReport(len(deleted), int(removed))
