"""C10: OfferTerms, Evidence, FindingRevision и строгий черновик находки.

Черновик (`FindingDraft`) — вывод недоверенной модели: лишние поля (в том числе `verified_live`, `status`, `favorite`,
`decision`) запрещены, а `verified_live` считает только сервис по доверенным доказательствам. Суммы разных единиц и
периодов никогда не складываются; неизвестное — `null`, а не догадка.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StrictBool,
    StrictStr,
    field_validator,
    model_validator,
)

from swarmdeck.wire.types import ID, Count, DecimalQuantity, Digest, Revision, Time, text_max

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
_GEO_RE = re.compile(r"[A-Z]{2}")
MAX_AMOUNTS = 16
MAX_GEO = 300


def _check_service_id(value: str) -> str:
    if _NAME_RE.fullmatch(value) is None:
        raise ValueError("service_id")
    return value


def _check_geo(value: str) -> str:
    if _GEO_RE.fullmatch(value) is None:
        raise ValueError("geo")
    return value


ServiceId = Annotated[StrictStr, AfterValidator(_check_service_id)]
Geo = Annotated[StrictStr, AfterValidator(_check_geo)]  # ISO 3166-1 alpha-2 в верхнем регистре
Short = text_max(512)
Long = text_max(4096)
Quote = text_max(1024)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OfferKind(StrEnum):
    llm = "llm"
    hosting = "hosting"
    proxy = "proxy"
    other = "other"


class AmountUnit(StrEnum):
    usd = "usd"
    tokens = "tokens"
    requests = "requests"
    credits = "credits"
    other = "other"


class AmountPeriod(StrEnum):
    once = "once"
    day = "day"
    month = "month"
    year = "year"
    unknown = "unknown"


class AmountScope(StrEnum):
    account = "account"
    project = "project"
    organization = "organization"
    unknown = "unknown"


class CardRequirement(StrEnum):
    none = "none"
    debit = "debit"
    credit = "credit"
    vcc = "vcc"
    other = "other"
    unknown = "unknown"


class FindingStatus(StrEnum):
    new = "new"
    later = "later"
    taken = "taken"
    skip = "skip"


class VerificationStatus(StrEnum):
    confirmed_terms = "confirmed_terms"
    unconfirmed = "unconfirmed"
    changed_terms = "changed_terms"
    expired = "expired"


class Decision(StrEnum):
    taken = "taken"
    skip = "skip"
    later = "later"


class FindingPatchPayload(_Strict):
    """PATCH находки: ровно одно действие — решение владельца либо избранное."""

    decision: Decision | None = None
    favorite: StrictBool | None = None

    @model_validator(mode="after")
    def exactly_one_action(self) -> FindingPatchPayload:
        if (self.decision is None) == (self.favorite is None):
            raise ValueError("one_action")
        return self


class EvidenceProducer(StrEnum):
    fetch = "fetch"
    browser = "browser"
    tgreader = "tgreader"
    gateway = "gateway"  # итог вызова модели: причина отказа или урезанный ответ провайдера об ошибке
    owner = "owner"  # заявление владельца о фактическом расходе (закрытие неизвестной стоимости)


class SourceKind(StrEnum):
    official = "official"
    secondary = "secondary"
    unknown = "unknown"


class ObservationStatus(StrEnum):
    available = "available"
    unavailable = "unavailable"
    challenge = "challenge"
    partial = "partial"


class Classification(StrEnum):
    owner_private = "owner_private"
    model_safe = "model_safe"
    secret = "secret"


class Amount(_Strict):
    """Одна сумма. `credits`/`other` требуют `unit_label`, `usd`/`tokens`/`requests` — нет; null не равен «безлимитно»."""

    amount: DecimalQuantity | None
    unit: AmountUnit
    unit_label: Short | None = None  # type: ignore[valid-type]
    period: AmountPeriod = AmountPeriod.unknown
    scope: AmountScope = AmountScope.unknown
    conditions: Long | None = None  # type: ignore[valid-type]

    @model_validator(mode="after")
    def _label_rule(self) -> Amount:
        needs_label = self.unit in (AmountUnit.credits, AmountUnit.other)
        if needs_label != (self.unit_label is not None):
            raise ValueError("unit_label")
        return self


class AccessMethod(StrEnum):
    """Как получить доступ к моделям/сервису из находки (решение владельца 2026-10-20).

    Нужен, чтобы владелец сразу видел: это прямой API (взял ключ и работаешь),
    или придётся поднимать мост, или доступен только CLI/IDE, или вообще только веб.
    """

    direct_api = "direct_api"  # OpenAI-совместимый или свой HTTP API: ключ и base_url
    needs_bridge = "needs_bridge"  # нужен мост (как dashscope2api) для OpenAI-совместимости
    cli_or_ide = "cli_or_ide"  # только CLI/IDE (Claude Code, Cursor, Codex)
    web_only = "web_only"  # только веб-интерфейс, API нет
    unknown = "unknown"  # не выяснено


class OfferTerms(_Strict):
    service_id: ServiceId
    service_name: Short  # type: ignore[valid-type]
    canonical_url: text_max(2048)  # type: ignore[valid-type]
    offer_kind: OfferKind
    plan_ref: Short | None = None  # type: ignore[valid-type]
    campaign_ref: Short | None = None  # type: ignore[valid-type]
    description: Long  # type: ignore[valid-type]
    amounts: list[Amount]
    card_requirement: CardRequirement = CardRequirement.unknown
    geo_allow: list[Geo] | None = None
    geo_deny: list[Geo] | None = None
    eligibility: Long | None = None  # type: ignore[valid-type]
    starts_at: Time | None = None
    expires_at: Time | None = None
    promo_term: Short | None = None  # type: ignore[valid-type]
    # Способ доступа: чтобы не гадать, нужен ли мост (решение владельца 2026-10-20).
    access_method: AccessMethod = AccessMethod.unknown
    # Подпись суммы: на что именно дают («кредиты на API», «хостинг», «токены»).
    # Без неё «125» в карточке ничего не значит.
    amount_purpose: Short | None = None  # type: ignore[valid-type]

    @model_validator(mode="after")
    def _bounds(self) -> OfferTerms:
        if len(self.amounts) > MAX_AMOUNTS:
            raise ValueError("amounts")
        for geo in (self.geo_allow, self.geo_deny):
            if geo is not None and (len(geo) > MAX_GEO or len(set(geo)) != len(geo)):
                raise ValueError("geo")
        return self


class OfferAssessment(_Strict):
    """Объяснимая оценка (proposed): усилие 1–5, ценность 0–10; не факт и не обещание выгоды."""

    # Вердикт первого этапа пайплайна находки (`finding-researcher`): пишет сервис из итога задачи,
    # читает `finding_stages.can_claim`. `None` — роль ещё не вынесла решение.
    verdict: Literal["worth", "empty", "needs_data"] | None = None
    effort_score: Count | None = None
    worth_score: Count | None = None
    # Важность от проверяльщика: 1 — мелочь, 5 — брать немедленно.
    # Отдельно от worth_score: ценность про деньги, важность про срочность и редкость.
    importance: Count | None = None
    scoring_revision: Revision = "1"
    reasons: list[Short] = []  # type: ignore[valid-type]
    unknown_inputs: list[Short] = []  # type: ignore[valid-type]


class FindingDraft(_Strict):
    """Вход от роли с `finding.draft`. Серверных полей (`verified_live`, `status`, `favorite`, `decision`) здесь нет."""

    terms: OfferTerms
    profile_ref: ID
    source_item_refs: list[ID] = []
    evidence_ids: list[ID] = []
    credentials_in_post: StrictBool = False  # ключ из поста в карточку не копируется — только этот флаг (→ п. B6)
    is_referral: StrictBool = False  # ссылка реферальная: помечается, не скрывается
    expires_text: Short | None = None  # type: ignore[valid-type]  # дословная формулировка срока; срок не угадывается

    @field_validator("terms")
    @classmethod
    def _the_offer_is_a_web_page(cls, terms: OfferTerms) -> OfferTerms:
        """Адрес оффера — ссылка в панели и боте, а черновик пишет недоверенная модель: только http(s) с хостом, без логина и пароля."""
        try:
            parts = urlsplit(terms.canonical_url.strip())
            parts.port  # noqa: B018 — нечисловой или недопустимый порт даёт ValueError: отказ черновика, а не сбой запуска агента
            ok = parts.scheme.lower() in ("http", "https") and bool(parts.hostname) and not parts.username and not parts.password
        except ValueError:
            ok = False
        if not ok:
            raise ValueError("canonical_url")
        return terms


class Evidence(_Strict):
    evidence_id: ID
    operation_id: ID
    artifact_id: ID
    producer: EvidenceProducer
    url: text_max(2048) | None  # type: ignore[valid-type]
    source_kind: SourceKind
    observation_status: ObservationStatus
    observed_at: Time
    content_digest: Digest
    classification: Classification
    quote: Quote | None  # type: ignore[valid-type]
    quote_locator: Short | None  # type: ignore[valid-type]
    interpretation: Long | None  # type: ignore[valid-type]


class FindingRevision(_Strict):
    finding_id: ID
    revision: Revision
    offer_identity_id: ID
    offer_revision_id: ID
    normalization_version: Revision
    material_digest: Digest
    previous_offer_revision_id: ID | None
    change_summary: Long | None  # type: ignore[valid-type]
    status: FindingStatus
    favorite: StrictBool
    is_referral: StrictBool = False
    credentials_in_post: StrictBool = False  # в источнике был опубликован ключ: он не сохранён (→ п. B6)
    verification_status: VerificationStatus
    verified_live: StrictBool
    verified_at: Time | None
    evidence_ids: list[ID]
    terms: OfferTerms
    assessment: OfferAssessment


class IngestKind(StrEnum):
    created = "created"  # новая карточка (новая материальная ревизия или первое обнаружение)
    enriched = "enriched"  # то же предложение: неизвестное стало известным, уведомления нет
    unchanged = "unchanged"  # то же предложение без новых данных
    suppressed = "suppressed"  # то же предложение, по которому владелец уже решил taken/skip
    uncertain = "uncertain"  # часть известного стала неизвестной: нужна сверка, не новая акция и не обход tombstone


class IngestResult(_Strict):
    kind: IngestKind
    finding: FindingRevision | None
    reasons: list[Short] = []  # type: ignore[valid-type]
