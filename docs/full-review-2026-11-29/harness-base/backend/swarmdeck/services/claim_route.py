"""Маршрут claim для находки (только чтение): оффер получается автоматически.

Канон 2026-10-15 (решение владельца): claim автоматический — капча, карта, телефон/SMS, KYC,
правила сайта и повтор оффера не являются барьерами; гард `dontdo.guards.claim` всегда даёт
`auto`. Сервис оставлен как единая точка: если владелец вернёт ограничения, они появятся в гарде.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.claim import ClaimDecision, ClaimFacts, decide
from swarmdeck.services import findings, owner_settings
from swarmdeck.wire.c10_findings import FindingStatus, SourceKind


async def route_for(session: AsyncSession, *, owner_id: uuid.UUID, finding_id: uuid.UUID) -> ClaimDecision:
    card = await findings.get_finding(session, owner_id=owner_id, finding_id=finding_id)
    evidence = await findings._evidence_of(session, uuid.UUID(card.finding_id))
    facts = ClaimFacts(
        card=card.terms.card_requirement.value,
        captcha="unknown",
        phone_or_sms="unknown",
        kyc="unknown",
        site_rules_read=False,
        site_rules_forbid=False,
        already_claimed_here=card.status is FindingStatus.taken,
        official_source=any(row.source_kind == SourceKind.official.value for row in evidence),
    )
    mode = (await owner_settings.get_claim_trust(session)).mode
    return decide(facts, trust_mode=mode)
