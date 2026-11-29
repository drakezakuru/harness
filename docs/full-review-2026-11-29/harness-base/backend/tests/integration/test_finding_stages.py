"""Гейты трёх этапов находки: проверить → забрать → сверить."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import finding_stages as stages

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0xF2)
# ck_offer_revisions_digest: строгий формат sha256:<64 hex>.
DIGEST = "sha256:" + "0" * 64


async def _finding(
    sessionmaker,
    *,
    status: str = "new",
    verification: str = "unconfirmed",
    verdict: str | None = None,
    verified: bool = False,
) -> uuid.UUID:
    """Находка с оффером и оценкой; `verdict` кладётся в assessment."""
    finding_id = uuid.uuid4()
    identity_id = uuid.uuid4()
    revision_id = uuid.uuid4()
    assessment = "{}" if verdict is None else f'{{"verdict": "{verdict}"}}'
    async with transaction(sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO offer_identities "
                "(offer_identity_id, service_id, offer_kind, plan_ref, campaign_ref, normalization_version) "
                "VALUES (:i, 'svc', 'llm', '', '', 1)"
            ),
            {"i": identity_id},
        )
        await session.execute(
            text(
                "INSERT INTO offer_revisions "
                "(offer_revision_id, offer_identity_id, normalization_version, material_digest, terms, assessment) "
                "VALUES (:r, :i, 1, :d, '{}'::jsonb, CAST(:a AS jsonb))"
            ),
            {"r": revision_id, "i": identity_id, "a": assessment, "d": DIGEST},
        )
        await session.execute(
            text(
                "INSERT INTO findings "
                "(finding_id, owner_id, offer_identity_id, offer_revision_id, status, verification_status, verified_at) "
                "VALUES (:f, :o, :i, :r, :s, :v, "
                + ("now()" if verified else "NULL")
                + ")"
            ),
            {
                "f": finding_id,
                "o": OWNER,
                "i": identity_id,
                "r": revision_id,
                "s": status,
                "v": verification,
            },
        )
    return finding_id


async def test_research_allowed_for_new_finding(sessionmaker):
    fid = await _finding(sessionmaker)
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.research, fid)
    assert gate.allowed


async def test_research_blocked_when_already_confirmed(sessionmaker):
    # ck_findings_verified: confirmed_terms требует verified_at — схема сама требует
    # отметку времени у подтверждённых условий.
    fid = await _finding(sessionmaker, verification="confirmed_terms", verified=True)
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.research, fid)
    assert not gate.allowed and gate.missing == "already_researched"


async def test_claim_blocked_without_verdict(sessionmaker):
    """Главный гейт: без вердикта проверяльщика забиратель не идёт."""
    fid = await _finding(sessionmaker)
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.claim, fid)
    assert not gate.allowed and gate.missing == "research"


async def test_claim_allowed_for_worth_verdict(sessionmaker):
    fid = await _finding(sessionmaker, verdict="worth")
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.claim, fid)
    assert gate.allowed


async def test_claim_blocked_for_empty_verdict(sessionmaker):
    fid = await _finding(sessionmaker, verdict="empty")
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.claim, fid)
    assert not gate.allowed and "пустышк" in (gate.reason or "")


async def test_claim_blocked_for_needs_data(sessionmaker):
    fid = await _finding(sessionmaker, verdict="needs_data")
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.claim, fid)
    assert not gate.allowed and gate.missing == "verdict"


async def test_claim_blocked_when_already_taken(sessionmaker):
    fid = await _finding(sessionmaker, verdict="worth", status="taken")
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.claim, fid)
    assert not gate.allowed and gate.missing == "already_taken"


async def test_audit_blocked_before_claim(sessionmaker):
    fid = await _finding(sessionmaker, verdict="worth", status="new")
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.audit, fid)
    assert not gate.allowed and gate.missing == "claim"


async def test_audit_allowed_after_taken(sessionmaker):
    fid = await _finding(sessionmaker, verdict="worth", status="taken")
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.audit, fid)
    assert gate.allowed


async def test_audit_blocked_when_already_verified(sessionmaker):
    fid = await _finding(sessionmaker, verdict="worth", status="taken", verified=True)
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.audit, fid)
    assert not gate.allowed and gate.missing == "already_audited"


async def test_unknown_stage_is_rejected(sessionmaker):
    fid = await _finding(sessionmaker)
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, "нет-такого", fid)
    assert not gate.allowed and gate.missing == "stage"


async def test_missing_finding_is_rejected(sessionmaker):
    async with transaction(sessionmaker) as session:
        gate = await stages.gate_for(session, stages.Stage.claim, uuid.uuid4())
    assert not gate.allowed and gate.missing == "finding"


def test_each_stage_has_its_role():
    assert stages.STAGE_ROLE[stages.Stage.research] == "finding-researcher"
    assert stages.STAGE_ROLE[stages.Stage.claim] == "finding-claimer"
    assert stages.STAGE_ROLE[stages.Stage.audit] == "finding-auditor"
