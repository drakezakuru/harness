"""Вердикт finding-researcher: запись в карточку и влияние на гейт claim."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import finding_stages, finding_verdicts, findings, royal_extras

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0xF3)
# ck_offer_revisions_digest: строгий формат sha256:<64 hex>.
DIGEST = "sha256:" + "0" * 64
# OfferTerms обязателен для `findings.get_finding`: карточка должна читаться и после записи вердикта.
TERMS = {
    "service_id": "acme",
    "service_name": "Acme",
    "canonical_url": "https://acme.example/free",
    "offer_kind": "llm",
    "description": "Кредиты для новых аккаунтов",
    "amounts": [],
    "card_requirement": "unknown",
}


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


async def _finding(sessionmaker, *, status: str = "new", verification: str = "unconfirmed") -> uuid.UUID:
    """Находка с оффером и пустой оценкой."""
    finding_id, identity_id, revision_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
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
                "VALUES (:r, :i, 1, :d, CAST(:t AS jsonb), '{}'::jsonb)"
            ),
            {"r": revision_id, "i": identity_id, "d": DIGEST, "t": _json(TERMS)},
        )
        await session.execute(
            text(
                "INSERT INTO findings "
                "(finding_id, owner_id, offer_identity_id, offer_revision_id, status, verification_status) "
                "VALUES (:f, :o, :i, :r, :s, :v)"
            ),
            {"f": finding_id, "o": OWNER, "i": identity_id, "r": revision_id, "s": status, "v": verification},
        )
    return finding_id


async def _task(
    sessionmaker,
    *,
    finding_id: uuid.UUID | None,
    summary: str,
    owner: uuid.UUID = OWNER,
) -> uuid.UUID:
    """Завершённая задача роли с итогом, как его пишет `tasks.finish_task`."""
    task_id = uuid.uuid4()
    params = {} if finding_id is None else {"finding_id": str(finding_id)}
    result = {
        "summary": summary,
        "reason": None,
        "limitations": [],
        "artifact_ids": [],
        "test_result_ids": [],
    }
    async with transaction(sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO tasks "
                "(id, root_id, role, source, goal, params, created_by, state, result_outcome, result, updated_at) "
                "VALUES (:id, :id, 'finding-researcher', 'owner', 'Проверь находку', "
                "CAST(:params AS jsonb), :owner, 'done', 'completed', CAST(:result AS jsonb), now())"
            ),
            {"id": task_id, "params": _json(params), "owner": owner, "result": _json(result)},
        )
    return task_id


async def _card(sessionmaker, finding_id: uuid.UUID) -> dict:
    async with transaction(sessionmaker) as session:
        row = (
            await session.execute(
                text(
                    "SELECT r.assessment, f.verification_status, f.verified_at "
                    "FROM findings f JOIN offer_revisions r ON r.offer_revision_id = f.offer_revision_id "
                    "WHERE f.finding_id = :fid"
                ),
                {"fid": finding_id},
            )
        ).mappings().one()
        return dict(row)


async def test_worth_is_saved_and_opens_the_claim_gate(sessionmaker):
    finding_id = await _finding(sessionmaker)
    await _task(
        sessionmaker,
        finding_id=finding_id,
        summary="Сервис: Acme.\n\nВердикт: стоящее\n- официальный источник\n- карта не нужна",
    )
    async with transaction(sessionmaker) as session:
        counts = await finding_verdicts.sync(session)
    assert counts == {"tasks": 1, "applied": 1, "unlinked": 0}

    card = await _card(sessionmaker, finding_id)
    assert card["assessment"]["verdict"] == "worth"
    assert card["assessment"]["reasons"] == ["официальный источник", "карта не нужна"]
    assert card["verification_status"] == "confirmed_terms" and card["verified_at"] is not None

    async with transaction(sessionmaker) as session:
        gate = await finding_stages.can_claim(session, finding_id)
        assert gate.allowed
        # Вердикт не ломает строгую модель оценки: карточка по-прежнему читается.
        stored = await findings.get_finding(session, owner_id=OWNER, finding_id=finding_id)
        assert stored.assessment.verdict == "worth"


async def test_empty_blocks_the_claim_gate_and_keeps_verification_status(sessionmaker):
    finding_id = await _finding(sessionmaker)
    await _task(sessionmaker, finding_id=finding_id, summary="Вердикт: пустышка\n- обещали $50, дают $5")
    async with transaction(sessionmaker) as session:
        await finding_verdicts.sync(session)

    card = await _card(sessionmaker, finding_id)
    assert card["assessment"]["verdict"] == "empty"
    assert card["verification_status"] == "unconfirmed"
    async with transaction(sessionmaker) as session:
        gate = await finding_stages.can_claim(session, finding_id)
    assert not gate.allowed and "пустышк" in (gate.reason or "")


@pytest.mark.parametrize("summary", ["", "не удалось ничего выяснить", "Вердикт: не пустышка"])
async def test_a_report_without_a_verdict_becomes_needs_data_without_crashing(sessionmaker, summary):
    finding_id = await _finding(sessionmaker)
    await _task(sessionmaker, finding_id=finding_id, summary=summary)
    async with transaction(sessionmaker) as session:
        counts = await finding_verdicts.sync(session)
    assert counts == {"tasks": 1, "applied": 1, "unlinked": 0}

    card = await _card(sessionmaker, finding_id)
    assert card["assessment"]["verdict"] == "needs_data"
    assert "нет вердикта" in " ".join(card["assessment"]["reasons"])
    assert card["verification_status"] == "unconfirmed"
    async with transaction(sessionmaker) as session:
        gate = await finding_stages.can_claim(session, finding_id)
    assert not gate.allowed and gate.missing == "verdict"


async def test_the_same_task_is_not_processed_twice(sessionmaker):
    finding_id = await _finding(sessionmaker)
    await _task(sessionmaker, finding_id=finding_id, summary="Вердикт: стоящее\n- официально")
    async with transaction(sessionmaker) as session:
        assert (await finding_verdicts.sync(session))["tasks"] == 1
    async with transaction(sessionmaker) as session:
        assert (await finding_verdicts.sync(session)) == {"tasks": 0, "applied": 0, "unlinked": 0}
    card = await _card(sessionmaker, finding_id)
    assert card["assessment"]["reasons"] == ["официально"]  # причины не задвоились


async def test_a_task_without_a_finding_is_marked_and_touches_nothing(sessionmaker):
    finding_id = await _finding(sessionmaker)
    task_id = await _task(sessionmaker, finding_id=None, summary="Вердикт: стоящее")
    async with transaction(sessionmaker) as session:
        counts = await finding_verdicts.sync(session)
    assert counts == {"tasks": 1, "applied": 0, "unlinked": 1}
    card = await _card(sessionmaker, finding_id)
    assert card["assessment"] == {} and card["verification_status"] == "unconfirmed"
    async with transaction(sessionmaker) as session:
        params = await session.scalar(text("SELECT params FROM tasks WHERE id = :id"), {"id": task_id})
    assert params["finding_verdict"]["state"] == "unlinked"


def test_the_verdict_role_can_be_given_a_finding_task():
    """Без этого роль не получить задачу по конкретной находке — писать вердикт было бы некуда."""
    assert "finding-researcher" in royal_extras.FINDING_ROLES
