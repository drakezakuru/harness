"""ПД-4: идемпотентность claim — ключ (сервис + аккаунт-почта + оффер), журнал попыток с продолжением
с места, гонка двух постановок одного ключа, стык claim-verifier → vault-keeper (PostgreSQL + артефакты)."""

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation, Task
from swarmdeck.services import claim_idempotency as ci
from swarmdeck.services import claim_pipeline, findings, tasks
from swarmdeck.services.artifacts import ArtifactStorage, pin_artifact, put_artifact
from swarmdeck.wire.c10_findings import OfferKind
from swarmdeck.wire.c17_artifacts import ArtifactClassification, PinKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=0x1D)
KEY_ARGS = {"service": "acme-cloud", "account": "bot1@example.org", "offer": "llm|promo|"}


@pytest.fixture
def storage(tmp_path):
    return ArtifactStorage(tmp_path / "store")


# ---- Ключ идемпотентности (чистые функции, БД не нужна) ------------------------------------------------------


def test_claim_key_is_canonical_and_stable():
    key = ci.claim_key(**KEY_ARGS)
    assert key.startswith("claim:") and len(key) == len("claim:") + 64
    # регистр, лишние пробелы и переводы строк не меняют ключ — «та же почта» не уйдёт от защёлки
    messy = {"service": "  Acme-Cloud ", "account": "BOT1@example.org\n", "offer": "llm| promo |"}
    assert ci.claim_key(**messy) == key
    assert ci.claim_key(**KEY_ARGS) == key  # детерминированность
    # смена любого компонента — другой ключ (другая почта = законно новый claim)
    assert ci.claim_key(**(KEY_ARGS | {"account": "bot2@example.org"})) != key
    assert ci.claim_key(**(KEY_ARGS | {"offer": "llm|promo|annual"})) != key


def test_claim_key_rejects_empty_components():
    for bad in ({"service": " "}, {"account": ""}, {"offer": "\n"}):
        with pytest.raises(SwarmError) as exc:
            ci.claim_key(**(KEY_ARGS | bad))
        assert exc.value.code == ErrorCode.validation_error


def test_key_ref_id_is_deterministic_and_validated():
    key = ci.claim_key(**KEY_ARGS)
    assert ci.key_ref_id(key) == ci.key_ref_id(key)
    assert ci.key_ref_id(key) != ci.key_ref_id(ci.claim_key(**(KEY_ARGS | {"offer": "other"})))
    with pytest.raises(SwarmError):
        ci.key_ref_id("not-a-key")


def test_offer_ref_uses_offer_identity_not_url():
    terms = SimpleNamespace(
        service_id="acme-cloud", offer_kind=OfferKind.llm, plan_ref="promo", campaign_ref=None
    )
    assert ci.offer_ref(terms) == "acme-cloud|llm|promo|"
    same_offer_new_link = SimpleNamespace(
        service_id="acme-cloud", offer_kind=OfferKind.llm, plan_ref="promo", campaign_ref=None
    )
    assert ci.offer_ref(same_offer_new_link) == ci.offer_ref(terms)


# ---- Защёлка: повтор не дублирует, гонка решается БД ----------------------------------------------------------


async def test_begin_claim_repeat_is_not_a_new_run(sessionmaker):
    async with transaction(sessionmaker) as s:
        first = await ci.begin_claim(s, **KEY_ARGS)
    assert first.created is True
    async with transaction(sessionmaker) as s:
        again = await ci.begin_claim(s, **KEY_ARGS)
    assert again.created is False and again.operation_id == first.operation_id
    async with transaction(sessionmaker) as s:
        ops = (await s.scalars(select(ExternalOperation).where(ExternalOperation.workflow_scope == "claim"))).all()
    assert len(ops) == 1 and ops[0].kind == "registration" and ops[0].safety == "nonrepeatable"


async def test_begin_claim_race_of_two_submissions_creates_exactly_one_run(sessionmaker):
    async def one():
        async with transaction(sessionmaker) as s:
            return await ci.begin_claim(s, **KEY_ARGS)

    g1, g2 = await asyncio.gather(one(), one())
    assert g1.created != g2.created  # ровно один постановщик получил ключ
    assert g1.operation_id == g2.operation_id
    async with transaction(sessionmaker) as s:
        n = await s.scalar(select(func.count()).select_from(ExternalOperation).where(ExternalOperation.workflow_scope == "claim"))
    assert n == 1


# ---- Журнал попыток: кто/когда/до какого шага/итог; повтор — продолжение с места ------------------------------


async def test_journal_records_steps_and_repeat_resumes_from_last_done(sessionmaker, storage):
    key = ci.claim_key(**KEY_ARGS)
    async with transaction(sessionmaker) as s:
        empty = await ci.progress(s, storage, owner_id=OWNER, key=key)
    assert empty.status == "none" and empty.next_step == "route"
    assert "с нуля" in ci.resume_hint(empty)

    claim_id = uuid.uuid4()
    await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key,
                         step="route", state="started", claim_id=claim_id)
    await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key, step="route", state="step")
    await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key, step="reserve", state="step")
    await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key,
                         step="register", state="failed", detail={"reason": "captcha loop"})

    async with transaction(sessionmaker) as s:
        state = await ci.progress(s, storage, owner_id=OWNER, key=key)
    assert state.status == "failed"
    assert state.done_steps == ("route", "reserve")
    assert state.next_step == "register"  # повтор — продолжение с места, а не с нуля
    hint = ci.resume_hint(state)
    assert "register" in hint and "route" in hint and "reserve" in hint
    who = state.entries[0]
    assert who.actor == "claim-pipeline" and who.claim_id == str(claim_id) and who.at

    # продолжение с места: регистрация прошла, подтверждение, verifier подтвердил ключ
    await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key, step="register", state="step")
    await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key, step="confirm", state="step")
    await ci.record_verification(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key, alive=True, credits="100 USD")
    async with transaction(sessionmaker) as s:
        done = await ci.progress(s, storage, owner_id=OWNER, key=key)
    assert done.status == "done" and done.next_step is None
    assert done.done_steps == ("route", "reserve", "register", "confirm", "verify")
    assert "уже получено" in ci.resume_hint(done)

    # журнал append-only: вся история на месте и упорядочена
    async with transaction(sessionmaker) as s:
        entries = await ci.journal(s, storage, owner_id=OWNER, key=key)
    assert [e.seq for e in entries] == sorted(e.seq for e in entries)
    assert [e.state for e in entries].count("failed") == 1


async def test_journal_merges_concurrent_versions_without_losing_entries(sessionmaker, storage):
    """Два писателя на одной базе (обе версии закреплены пином): чтение сливает union, записи не теряются."""
    key = ci.claim_key(**KEY_ARGS)
    base = await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key,
                                step="route", state="step")
    async with transaction(sessionmaker) as s:
        current = await ci.journal(s, storage, owner_id=OWNER, key=key)

    async def put_version(step, state):
        payload = {
            "kind": ci.JOURNAL_KIND,
            "claim_key": key,
            "entries": [
                *(e.as_dict() for e in current),
                {"seq": base["seq"] + 1, "step": step, "state": state,
                 "at": "2026-10-17T00:00:00+00:00", "actor": "test", "claim_id": None, "detail": {}},
            ],
        }
        async with sessionmaker() as s:
            artifact = await put_artifact(
                s, storage, owner_id=OWNER, created_by=OWNER,
                content=json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                mime_type="application/json", classification=ArtifactClassification.owner_private,
            )
            await pin_artifact(s, owner_id=OWNER, artifact_id=artifact.artifact_id,
                               kind=PinKind.journal, ref_id=ci.key_ref_id(key))
            await s.commit()

    await put_version("reserve", "step")
    await put_version("register", "failed")
    async with transaction(sessionmaker) as s:
        state = await ci.progress(s, storage, owner_id=OWNER, key=key)
    steps = {(e.step, e.state) for e in state.entries}
    assert ("route", "step") in steps and ("reserve", "step") in steps and ("register", "failed") in steps
    assert set(state.done_steps) == {"route", "reserve"}


async def test_append_step_validates_state_and_step(sessionmaker, storage):
    key = ci.claim_key(**KEY_ARGS)
    with pytest.raises(SwarmError):
        await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key,
                             step="route", state="взлетели")
    with pytest.raises(SwarmError):
        await ci.append_step(sessionmaker, storage, owner_id=OWNER, created_by=OWNER, key=key,
                             step="BAD STEP", state="step")


# ---- Стык claim-verifier: факт зафиксирован ДО записи в реестр vault-keeper'а ---------------------------------


async def test_verified_fact_gates_vault_registry(sessionmaker, storage):
    key_ok = ci.claim_key(**KEY_ARGS)
    key_dead = ci.claim_key(**(KEY_ARGS | {"offer": "other|offer|"}))

    async with transaction(sessionmaker) as s:
        assert await ci.verified_fact(s, storage, owner_id=OWNER, key=key_ok) is None  # реестр не пополняется

    await ci.record_verification(sessionmaker, storage, owner_id=OWNER, created_by=OWNER,
                                 key=key_dead, alive=False)  # честный провал проверки
    async with transaction(sessionmaker) as s:
        assert await ci.verified_fact(s, storage, owner_id=OWNER, key=key_dead) is None

    await ci.record_verification(sessionmaker, storage, owner_id=OWNER, created_by=OWNER,
                                 key=key_ok, alive=True, credits="100 USD", evidence_ref="ev-1")
    async with transaction(sessionmaker) as s:
        fact = await ci.verified_fact(s, storage, owner_id=OWNER, key=key_ok)
    assert fact is not None
    assert fact["claim_key"] == key_ok and fact["alive"] is True
    assert fact["credits"] == "100 USD" and fact["evidence_ref"] == "ev-1"
    assert fact["verified_at"] and fact["verified_by"] == "claim-verifier"


# ---- Конвейер: повтор с тем же ключом не создаёт второй прогон --------------------------------------------------


async def _seed_finding(sessionmaker, *, amount: str, description: str) -> uuid.UUID:
    async with transaction(sessionmaker) as s:
        t = await tasks.create_task(s, goal="find", created_by=OWNER, role="finder")
        res = await findings.ingest_finding(
            s,
            owner_id=OWNER,
            task_id=t.task_id,
            draft={
                "profile_ref": str(uuid.uuid4()),
                "evidence_ids": [],
                "is_referral": False,
                "credentials_in_post": False,
                "terms": {
                    "service_id": "acme-cloud",
                    "service_name": "Acme Cloud",
                    "offer_kind": "llm",
                    "canonical_url": "https://acme.example.com/promo",
                    "description": description,
                    "amounts": [{"amount": amount, "unit": "usd", "period": "once"}],
                    "card_requirement": "none",
                },
            },
        )
        assert res.finding is not None
        return uuid.UUID(res.finding.finding_id)


async def test_execute_claim_repeat_key_does_not_duplicate_run(sessionmaker):
    async with transaction(sessionmaker) as s:
        mail = await claim_pipeline.add_consumable(
            s, kind="email", label="Box 1", identifier="bot1@example.org", max_uses=2
        )

    f1 = await _seed_finding(sessionmaker, amount="100", description="$100 free credits")
    async with transaction(sessionmaker) as s:
        first = await claim_pipeline.execute_claim(s, OWNER, f1)
    assert first["state"] == "submitted" and first["task_id"] is not None

    # повтор по той же карточке — та же попытка (поведение FIND-07 не изменилось)
    async with transaction(sessionmaker) as s:
        same = await claim_pipeline.execute_claim(s, OWNER, f1)
    assert same["claim_id"] == first["claim_id"] and same["task_id"] == first["task_id"]

    # тот же оффер пришёл ещё раз (новая ревизия условий = новая карточка), аккаунт тот же:
    # второго прогона нет — попытка-дубликат в состоянии unknown, браузерная задача не создаётся
    f2 = await _seed_finding(sessionmaker, amount="200", description="$200 free credits, updated terms")
    assert f2 != f1
    async with transaction(sessionmaker) as s:
        dup = await claim_pipeline.execute_claim(s, OWNER, f2)
    assert dup["state"] == "unknown" and dup["task_id"] is None
    assert dup["claim_id"] != first["claim_id"] and "дубликат" in (dup["note"] or "")
    assert dup["consumable_id"] == mail["consumable_id"]

    async with transaction(sessionmaker) as s:
        browser_tasks = await s.scalar(select(func.count()).select_from(Task).where(Task.role == "browser"))
        ops = (await s.scalars(select(ExternalOperation).where(ExternalOperation.workflow_scope == "claim"))).all()
    assert browser_tasks == 1
    assert len(ops) == 1 and ops[0].logical_action_key.startswith("claim:")


async def test_execute_claim_same_offer_other_account_is_a_new_run(sessionmaker):
    """Другая почта — другой ключ: законный новый прогон, защёлка не мешает."""
    async with transaction(sessionmaker) as s:
        await claim_pipeline.add_consumable(s, kind="email", label="Box 1", identifier="bot1@example.org", max_uses=1)
        await claim_pipeline.add_consumable(s, kind="email", label="Box 2", identifier="bot2@example.org", max_uses=1)

    f1 = await _seed_finding(sessionmaker, amount="100", description="$100 free credits")
    async with transaction(sessionmaker) as s:
        first = await claim_pipeline.execute_claim(s, OWNER, f1)
    assert first["state"] == "submitted"

    # первая почта исчерпана → вторая подхватывается → ключ другой → новый прогон
    f2 = await _seed_finding(sessionmaker, amount="200", description="$200 free credits, updated terms")
    async with transaction(sessionmaker) as s:
        second = await claim_pipeline.execute_claim(s, OWNER, f2)
    assert second["state"] == "submitted" and second["task_id"] is not None
    assert second["consumable_id"] != first["consumable_id"]

    async with transaction(sessionmaker) as s:
        n = await s.scalar(select(func.count()).select_from(ExternalOperation).where(ExternalOperation.workflow_scope == "claim"))
    assert n == 2
