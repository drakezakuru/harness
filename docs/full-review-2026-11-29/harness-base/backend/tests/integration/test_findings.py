"""C10 на PostgreSQL: приём находок, дедуп, доказательства, решения, избранное и срок хранения (consumer case N10)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.db.roles import RETENTION
from swarmdeck.services import findings, findings_view, official_domains, operations
from swarmdeck.testing.factories import digest as make_digest
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c10_findings import FindingStatus, IngestKind, VerificationStatus
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

PROFILE_A = str(uuid.UUID(int=0xA))
PROFILE_B = str(uuid.UUID(int=0xB))
OFFER_URL = "https://acme.example/free"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Scene:
    """Задача владельца, её доверенная операция чтения и артефакты для доказательств."""

    def __init__(self, sessionmaker, owner_sessionmaker, run):
        self.sessionmaker, self.owner_sessionmaker, self.run = sessionmaker, owner_sessionmaker, run
        self.owner, self.task = run.owner_id, uuid.UUID(run.task_id)
        self.operation_id: uuid.UUID | None = None

    async def operation(self, task: uuid.UUID | None = None) -> uuid.UUID:
        async with transaction(self.sessionmaker) as session:
            op = await operations.prepare(
                session, kind=OperationKind.fetch, safety=OperationSafety.read_only,
                logical_action_key=f"fetch:{uuid.uuid4()}", arguments_hash=make_digest("fetch"), task_id=task or self.task,
            )
        return op.operation.operation_id

    async def link(self, operation_id: uuid.UUID, artifact_id: uuid.UUID) -> None:
        """Доверенный слой записал артефакт как результат операции (то, что проверяет `record_evidence`)."""
        async with transaction(self.owner_sessionmaker) as session:
            await session.execute(
                text("UPDATE external_operations SET result_artifact_id = :a WHERE operation_id = :o"),
                {"a": artifact_id, "o": operation_id},
            )

    async def artifact(self, *, owner: uuid.UUID | None = None, classification="model_safe", state="available") -> uuid.UUID:
        artifact_id = uuid.uuid4()
        async with transaction(self.owner_sessionmaker) as session:
            await session.execute(
                text(
                    "INSERT INTO artifacts (artifact_id, owner_id, created_by, content_digest, bytes, mime_type, "
                    "classification, state, storage_key) VALUES (:id, :owner, :owner, :digest, 10, 'text/html', "
                    ":cls, 'staged', :key)"
                ),
                {"id": artifact_id, "owner": owner or self.owner, "digest": make_digest(str(artifact_id)), "cls": classification,
                 "key": f"k/{artifact_id}"},
            )  # артефакт входит через staged и только потом становится доступным
            if state != "staged":
                await session.execute(text("UPDATE artifacts SET state = :s WHERE artifact_id = :id"), {"s": state, "id": artifact_id})
        return artifact_id

    async def evidence(self, *, url=OFFER_URL, source_kind="official", status="available", observed_at=None, task=None,
                       owner=None, classification="model_safe", quote="Бесплатные кредиты $80", credentials_redacted=False) -> str:
        operation_id = await self.operation(task)
        artifact_id = await self.artifact(owner=owner, classification=classification)
        await self.link(operation_id, artifact_id)
        async with transaction(self.sessionmaker) as session:
            record = await findings.record_evidence(
                session, operation_id=operation_id, artifact_id=artifact_id, producer="fetch", source_kind=source_kind,
                observation_status=status, observed_at=observed_at or datetime.now(UTC), url=url,
                quote=None if classification == "secret" else quote, quote_locator="h1", credentials_redacted=credentials_redacted,
            )
        return record.evidence_id


def terms(**kw):
    values = {
        "service_id": "acme", "service_name": "Acme", "canonical_url": OFFER_URL, "offer_kind": "llm",
        "description": "Бесплатные кредиты новым аккаунтам", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
    }
    values.update(kw)
    return values


def draft(*, profile=PROFILE_A, evidence=(), **kw):
    return {"terms": terms(**kw), "profile_ref": profile, "evidence_ids": list(evidence)}


@pytest.fixture
async def scene(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "acme.example", official=True)  # сайт предложений сцены — официальный (список владельца)
    return Scene(sessionmaker, owner_sessionmaker, await start_run(sessionmaker))


async def ingest(scene, payload, *, task=None, owner=None):
    async with transaction(scene.sessionmaker) as session:
        return await findings.ingest_finding(session, owner_id=owner or scene.owner, task_id=task or scene.task, draft=payload)


async def refused(code, awaitable):
    with pytest.raises(SwarmError) as caught:
        await awaitable
    assert caught.value.code is code, caught.value
    return caught.value


async def counts(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        return {
            name: (await session.execute(text(f"SELECT count(*) FROM {name}"))).scalar_one()
            for name in ("offer_identities", "offer_revisions", "findings", "evidence", "finding_evidence", "offer_decisions")
        }


async def age(owner_sessionmaker, finding_id, days):
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("UPDATE findings SET created_at = now() - make_interval(days => :d) WHERE finding_id = :id"),
            {"d": days, "id": uuid.UUID(finding_id)},
        )


# ---- приём и подтверждение ---------------------------------------------------------------------------


async def test_a_draft_becomes_an_unconfirmed_new_card_with_amounts_kept_apart(scene, recorded_events):
    mixed = [
        {"amount": "80", "unit": "usd", "period": "once"},
        {"amount": "5", "unit": "usd", "period": "month"},
        {"amount": "5000", "unit": "requests", "period": "month"},
    ]
    result = await ingest(scene, draft(amounts=mixed))
    card = result.finding
    assert result.kind is IngestKind.created and card.status is FindingStatus.new
    assert card.verification_status is VerificationStatus.unconfirmed and card.verified_live is False and card.evidence_ids == []
    assert len(card.terms.amounts) == 3 and {a.period.value for a in card.terms.amounts} == {"once", "month"}  # не 85 в месяц
    assert card.terms.card_requirement.value == "unknown" and "card_requirement" in card.assessment.unknown_inputs
    seen = [e for e in recorded_events if e.entity_type == "finding"]  # остальные события — от подготовки синтетического хоста
    assert [e.event_type for e in seen] == ["finding.changed"]
    assert seen[0].payload == {"invalidate": True, "reason": "changed"}


async def test_a_vague_end_date_stays_verbatim_text_and_is_never_guessed_into_a_date(scene):
    card = (await ingest(scene, {**draft(), "expires_text": "акция до конца месяца"})).finding
    assert card.terms.expires_at is None and "expires_at" in card.assessment.unknown_inputs
    assert "Срок по тексту источника (дословно): акция до конца месяца" in card.assessment.reasons


async def test_the_model_cannot_assert_verification_or_server_fields(scene, owner_sessionmaker):
    for extra in ({"verified_live": True}, {"status": "taken"}, {"favorite": True}, {"decision": "skip"}, {"verification_status": "confirmed_terms"}):
        await refused(ErrorCode.validation_error, ingest(scene, {**draft(), **extra}))
    assert (await counts(owner_sessionmaker))["findings"] == 0  # ничего не сохранено


@pytest.mark.parametrize(
    "url",
    ["javascript:alert(1)", "data:text/html,<script>alert(1)</script>", "file:///etc/passwd", "ftp://acme.example/free", "//acme.example/free",
     "https://user:secret@acme.example/free", "https:///no-host", "acme.example/free", "https://acme.example:abc/free",
     "https://acme.example:99999/free"],
)
async def test_the_offer_address_must_be_a_plain_web_address(scene, owner_sessionmaker, url):
    await refused(ErrorCode.validation_error, ingest(scene, draft(canonical_url=url)))
    assert (await counts(owner_sessionmaker))["findings"] == 0


async def test_unknown_card_and_geo_stay_unknown_even_when_the_model_claims_none(scene):
    claimed = await ingest(scene, draft(card_requirement="none", geo_allow=[]))
    assert claimed.finding.terms.card_requirement.value == "unknown" and claimed.finding.terms.geo_allow is None

    evidence = await scene.evidence()
    proven = await ingest(
        scene, draft(service_id="proved", canonical_url="https://acme.example/proved", card_requirement="none", geo_allow=[], evidence=[evidence])
    )
    assert proven.finding.terms.card_requirement.value == "none" and proven.finding.terms.geo_allow == []


async def test_scores_follow_known_terms_and_confirmed_evidence(scene):
    unconfirmed = (await ingest(scene, draft(service_id="s1", canonical_url="https://acme.example/s1", card_requirement="none"))).finding
    # «none» по карте без доказательства понижается до unknown (normalize_terms), поэтому усилие
    # остаётся None. Но сумма известна, и ценность считается с допущением усилия 3 и ×0.6
    # за неподтверждённость: 8/3×0.6 = 1.6 → 2. Раньше оценка пропадала целиком.
    assert unconfirmed.assessment.effort_score is None and unconfirmed.assessment.worth_score == 2
    ok = await scene.evidence(url="https://acme.example/s2")
    confirmed = (await ingest(scene, draft(service_id="s2", canonical_url="https://acme.example/s2", card_requirement="none", evidence=[ok]))).finding
    assert confirmed.verified_live is True and confirmed.assessment.worth_score == 9
    unknown_card = (await ingest(scene, draft(service_id="s3", canonical_url="https://acme.example/s3"))).finding
    assert unknown_card.assessment.effort_score is None and unknown_card.assessment.worth_score is not None


async def test_trusted_official_fresh_evidence_confirms_and_nothing_else_does(scene):
    ok = await scene.evidence()
    confirmed = (await ingest(scene, draft(evidence=[ok]))).finding
    assert confirmed.verification_status is VerificationStatus.confirmed_terms and confirmed.verified_live is True
    assert confirmed.verified_at is not None and confirmed.evidence_ids == [ok]

    weak = {
        "secondary": await scene.evidence(source_kind="secondary"),
        "unknown source": await scene.evidence(source_kind="unknown"),
        "unavailable": await scene.evidence(status="unavailable"),
        "challenge": await scene.evidence(status="challenge"),
        "partial": await scene.evidence(status="partial"),
        "other site": await scene.evidence(url="https://blog.example/post"),
        "no url": await scene.evidence(url=None),
        "stale": await scene.evidence(observed_at=datetime.now(UTC) - timedelta(days=8)),
    }
    for index, (label, evidence_id) in enumerate(weak.items()):
        card = (await ingest(scene, draft(plan_ref=f"plan-{index}", evidence=[evidence_id]))).finding
        assert card.verification_status is VerificationStatus.unconfirmed and card.verified_live is False, label


async def test_invented_foreign_or_other_task_evidence_is_rejected_as_missing(scene, sessionmaker, owner_sessionmaker):
    other = await start_run(sessionmaker, holder_id=scene.run.holder_id, prepare_dispatch=False)
    foreign_task = await scene.evidence(task=uuid.UUID(other.task_id))
    foreign_owner = await scene.evidence(owner=uuid.uuid4())
    for bad in (str(uuid.uuid4()), foreign_task, foreign_owner):
        await refused(ErrorCode.not_found, ingest(scene, draft(evidence=[bad])))
    assert (await counts(owner_sessionmaker))["findings"] == 0


async def test_an_offer_whose_end_date_has_passed_is_expired_not_confirmed(scene):
    ok = await scene.evidence()
    card = (await ingest(scene, draft(expires_at="2020-01-01T00:00:00.000000Z", evidence=[ok]))).finding
    assert card.verification_status is VerificationStatus.expired and card.verified_live is False


async def test_secrets_in_a_draft_are_refused_but_the_flag_is_allowed(scene, owner_sessionmaker):
    leaked = "ключ sk-" + "a" * 30
    await refused(ErrorCode.validation_error, ingest(scene, draft(description=leaked)))
    await refused(ErrorCode.validation_error, ingest(scene, draft(eligibility=leaked)))
    flagged = {**draft(), "credentials_in_post": True}
    assert (await ingest(scene, flagged)).kind is IngestKind.created  # в карточку идёт только признак, не ключ
    assert (await counts(owner_sessionmaker))["findings"] == 1


async def test_evidence_records_take_hash_and_class_from_the_artifact_and_never_copy_secret_content(scene, owner_sessionmaker):
    private = await scene.artifact(classification="secret")
    operation_id = await scene.operation()
    await scene.link(operation_id, private)
    async with transaction(scene.sessionmaker) as session:
        await refused(
            ErrorCode.validation_error,
            findings.record_evidence(
                session, operation_id=operation_id, artifact_id=private, producer="fetch", source_kind="official",
                observation_status="available", observed_at=datetime.now(UTC), url=OFFER_URL, quote="выдержка",
            ),
        )
    async with transaction(scene.sessionmaker) as session:
        record = await findings.record_evidence(
            session, operation_id=operation_id, artifact_id=private, producer="fetch", source_kind="official",
            observation_status="available", observed_at=datetime.now(UTC), url=OFFER_URL,
        )
    assert record.classification.value == "secret" and record.quote is None
    async with transaction(scene.sessionmaker) as session:
        await refused(ErrorCode.not_found, findings.record_evidence(
            session, operation_id=operation_id, artifact_id=uuid.uuid4(), producer="fetch", source_kind="official",
            observation_status="available", observed_at=datetime.now(UTC)))
        await refused(ErrorCode.validation_error, findings.record_evidence(
            session, operation_id=operation_id, artifact_id=private, producer="bot", source_kind="official",
            observation_status="available", observed_at=datetime.now(UTC)))
        await refused(ErrorCode.validation_error, findings.record_evidence(
            session, operation_id=operation_id, artifact_id=private, producer="fetch", source_kind="official",
            observation_status="available", observed_at=datetime.now(UTC), url="https://x.example/?token=sk-" + "b" * 30))


# ---- дедуп и ревизии ---------------------------------------------------------------------------------


async def test_two_profiles_finding_the_same_offer_at_once_make_one_revision_and_one_notification(scene, owner_sessionmaker, recorded_events):
    results = await asyncio.gather(
        ingest(scene, draft(profile=PROFILE_A)), ingest(scene, draft(profile=PROFILE_B)), ingest(scene, draft(profile=PROFILE_A)),
    )
    assert sorted(r.kind.value for r in results).count("created") == 1
    assert {r.finding.finding_id for r in results} == {results[0].finding.finding_id}
    state = await counts(owner_sessionmaker)
    assert (state["offer_identities"], state["offer_revisions"], state["findings"]) == (1, 1, 1)
    finding_events = [e for e in recorded_events if e.entity_type == "finding"]
    assert len(finding_events) == 1  # первое уведомление одно; дополнения профилей без смены проверки — тихие
    async with transaction(owner_sessionmaker) as session:
        refs = (await session.execute(text("SELECT profile_refs FROM findings"))).scalar_one()
    assert {str(r) for r in refs} == {PROFILE_A, PROFILE_B}  # оба профиля сохранены


async def test_a_cosmetic_repeat_is_unchanged_and_silent(scene, recorded_events):
    first = await ingest(scene, draft())
    recorded_events.clear()
    again = await ingest(
        scene, draft(description="Другая формулировка того же", canonical_url=OFFER_URL + "?utm_source=tg", service_name="ACME")
    )
    assert again.kind is IngestKind.unchanged and again.finding.finding_id == first.finding.finding_id
    assert again.finding.revision == first.finding.revision and not [e for e in recorded_events if e.entity_type == "finding"]


async def test_unknown_becoming_known_enriches_the_same_card_without_a_new_notification(scene, owner_sessionmaker, recorded_events):
    first = await ingest(scene, draft())
    recorded_events.clear()
    richer = await ingest(scene, draft(card_requirement="debit", expires_at="2099-01-01T00:00:00.000000Z", geo_allow=["US"]))
    assert richer.kind is IngestKind.enriched and richer.finding.finding_id == first.finding.finding_id
    assert richer.finding.offer_revision_id == first.finding.offer_revision_id and richer.finding.material_digest == first.finding.material_digest
    assert richer.finding.terms.card_requirement.value == "debit" and richer.finding.terms.geo_allow == ["US"]
    assert not [e for e in recorded_events if e.entity_type == "finding"]  # проверка не сменилась — тихое дополнение
    assert (await counts(owner_sessionmaker))["offer_revisions"] == 1


async def test_a_material_change_makes_a_new_card_and_keeps_the_old_decision(scene, owner_sessionmaker):
    old = (await ingest(scene, draft())).finding
    async with transaction(scene.sessionmaker) as session:
        await findings.decide(session, owner_id=scene.owner, finding_id=old.finding_id, expected_revision=old.revision, decision="skip")

    changed = await ingest(scene, draft(amounts=[{"amount": "80", "unit": "usd", "period": "month"}]))
    new = changed.finding
    assert changed.kind is IngestKind.created and new.finding_id != old.finding_id and new.status is FindingStatus.new
    assert new.previous_offer_revision_id == old.offer_revision_id and "amounts:usd.period" in new.change_summary
    assert new.offer_identity_id == old.offer_identity_id and new.offer_revision_id != old.offer_revision_id
    async with transaction(scene.sessionmaker) as session:
        before = await findings.get_finding(session, owner_id=scene.owner, finding_id=old.finding_id)
    assert before.status is FindingStatus.skip and before.verification_status is VerificationStatus.changed_terms
    assert (await counts(owner_sessionmaker))["offer_decisions"] == 1  # старое решение сохранено

    again = await ingest(scene, draft())  # условия вернулись к прежним: это та же ревизия, решение «пропустить» действует
    assert again.kind is IngestKind.suppressed


async def test_known_becoming_unknown_is_uncertain_and_never_bypasses_a_decision(scene, owner_sessionmaker, recorded_events):
    complete = (await ingest(scene, draft(card_requirement="debit", expires_at="2099-01-01T00:00:00.000000Z"))).finding
    async with transaction(scene.sessionmaker) as session:
        await findings.decide(session, owner_id=scene.owner, finding_id=complete.finding_id, expected_revision=complete.revision, decision="skip")
    recorded_events.clear()

    vague = await ingest(scene, draft(card_requirement="unknown"))
    assert vague.kind is IngestKind.uncertain and vague.finding.finding_id == complete.finding_id
    assert any("card_requirement" in reason for reason in vague.reasons)
    assert not [e for e in recorded_events if e.entity_type == "finding"]
    state = await counts(owner_sessionmaker)
    assert (state["offer_revisions"], state["findings"]) == (1, 1)  # ни новой ревизии, ни новой карточки


async def test_a_decided_offer_is_suppressed_and_is_not_restored_for_display(scene, owner_sessionmaker, recorded_events):
    card = (await ingest(scene, draft())).finding
    async with transaction(scene.sessionmaker) as session:
        await findings.decide(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=card.revision, decision="taken")
    recorded_events.clear()
    again = await ingest(scene, draft(profile=PROFILE_B))
    assert again.kind is IngestKind.suppressed and not [e for e in recorded_events if e.entity_type == "finding"]
    assert (await counts(owner_sessionmaker))["findings"] == 1


# ---- решения, избранное, обновления -------------------------------------------------------------------


async def test_decisions_are_durable_validated_owner_scoped_and_reversible(scene, owner_sessionmaker):
    card = (await ingest(scene, draft())).finding
    fid, owner = card.finding_id, scene.owner
    async with transaction(scene.sessionmaker) as session:
        await refused(ErrorCode.stale_revision, findings.decide(session, owner_id=owner, finding_id=fid, expected_revision="9", decision="taken"))
        await refused(ErrorCode.validation_error, findings.decide(session, owner_id=owner, finding_id=fid, expected_revision=card.revision, decision="maybe"))
        await refused(ErrorCode.not_found, findings.decide(session, owner_id=uuid.uuid4(), finding_id=fid, expected_revision=card.revision, decision="taken"))
    async with transaction(scene.sessionmaker) as session:
        taken = await findings.decide(session, owner_id=owner, finding_id=fid, expected_revision=card.revision, decision="taken", command_id=uuid.uuid4())
        same = await findings.decide(session, owner_id=owner, finding_id=fid, expected_revision=taken.revision, decision="taken")
    assert taken.status is FindingStatus.taken and same.revision == taken.revision  # повтор без эффекта
    assert (await counts(owner_sessionmaker))["offer_decisions"] == 1
    async with transaction(scene.sessionmaker) as session:
        later = await findings.decide(session, owner_id=owner, finding_id=fid, expected_revision=taken.revision, decision="later")
    assert later.status is FindingStatus.later and (await counts(owner_sessionmaker))["offer_decisions"] == 0  # later — не память
    async with transaction(scene.sessionmaker) as session:
        foreign = await findings.list_findings(session, owner_id=uuid.uuid4())
        listed = await findings.list_findings(session, owner_id=owner, status=FindingStatus.later)
    assert foreign == [] and [c.finding_id for c in listed] == [fid]


async def test_favorite_pins_the_original_evidence_and_refuses_when_it_is_gone(scene, owner_sessionmaker):
    ok = await scene.evidence()
    card = (await ingest(scene, draft(evidence=[ok]))).finding
    async with transaction(scene.sessionmaker) as session:
        await refused(ErrorCode.stale_revision, findings.set_favorite(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision="9", favorite=True))
        await refused(ErrorCode.validation_error, findings.set_favorite(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=card.revision, favorite="yes"))
    async with transaction(scene.sessionmaker) as session:
        fav = await findings.set_favorite(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=card.revision, favorite=True)
    assert fav.favorite is True
    async with transaction(owner_sessionmaker) as session:
        pins = (await session.execute(text("SELECT kind, ref_id::text FROM artifact_pins"))).all()
    assert [tuple(p) for p in pins] == [("favorite", card.finding_id)]

    # оригинал недоступен: артефакт так и остался в staged (в доступное состояние он не перешёл), а запись наблюдения есть
    lost_id, operation_id, missing = uuid.uuid4(), await scene.operation(), await scene.artifact(state="staged")
    await scene.link(operation_id, missing)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO evidence (evidence_id, operation_id, artifact_id, producer, url, source_kind, observation_status, "
                "observed_at, content_digest, classification) SELECT :e, :op, artifact_id, 'fetch', :url, 'official', "
                "'available', now(), content_digest, classification FROM artifacts WHERE artifact_id = :a"
            ),
            {"e": lost_id, "op": operation_id, "a": missing, "url": OFFER_URL},
        )
    lost = str(lost_id)
    other = (await ingest(scene, draft(plan_ref="second", evidence=[lost]))).finding
    async with transaction(scene.sessionmaker) as session:
        error = await refused(ErrorCode.state_conflict, findings.set_favorite(session, owner_id=scene.owner, finding_id=other.finding_id, expected_revision=other.revision, favorite=True))
    assert [f.code for f in error.field_errors] == ["evidence_missing"]  # честный отказ, а не «сохранено»
    async with transaction(scene.sessionmaker) as session:
        assert (await findings.get_finding(session, owner_id=scene.owner, finding_id=other.finding_id)).favorite is False

    async with transaction(scene.sessionmaker) as session:
        unpinned = await findings.set_favorite(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=fav.revision, favorite=False)
    assert unpinned.favorite is False
    async with transaction(owner_sessionmaker) as session:
        assert (await session.execute(text("SELECT count(*) FROM artifact_pins"))).scalar_one() == 0


async def test_an_update_post_marks_the_card_expired_or_changed_without_creating_a_new_one(scene, owner_sessionmaker):
    card = (await ingest(scene, draft())).finding
    async with transaction(scene.sessionmaker) as session:
        await refused(ErrorCode.validation_error, findings.apply_update(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=card.revision, kind="confirmed_terms", note="ok"))
        await refused(ErrorCode.validation_error, findings.apply_update(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=card.revision, kind="expired", note="   "))
        await refused(ErrorCode.validation_error, findings.apply_update(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=card.revision, kind="expired", note="ключ sk-" + "c" * 30))
    async with transaction(scene.sessionmaker) as session:
        updated = await findings.apply_update(
            session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=card.revision,
            kind="expired", note="UPD: акция   закончилась",
        )
    assert updated.verification_status is VerificationStatus.expired and updated.verified_live is False
    assert "Пометка из источника: UPD: акция закончилась" in updated.assessment.reasons
    assert (await counts(owner_sessionmaker))["findings"] == 1


async def apply_source(scene, **kw):
    args = {"service_id": "acme", "offer_kind": "llm", "plan_ref": None, "campaign_ref": None, "kind": "expired", "note": "UPD: закончилось"}
    args.update(kw)
    async with transaction(scene.sessionmaker) as session:
        return await findings.apply_source_update(session, owner_id=scene.owner, task_id=scene.task, **args)


async def test_a_source_update_finds_the_card_by_offer_marks_it_and_never_creates_a_new_one(scene, owner_sessionmaker):
    card = (await ingest(scene, draft())).finding
    upd = await scene.evidence(url="https://t.me/s/freebies/12", source_kind="secondary", quote="UPD: акция закончилась")

    nothing = await apply_source(scene, service_id="other-service", evidence_ids=[upd])
    assert nothing.kind == "no_match" and nothing.finding is None
    done = await apply_source(scene, evidence_ids=[upd], note="UPD: акция   закончилась")
    assert done.kind == "applied" and done.finding.finding_id == card.finding_id
    assert done.finding.verification_status is VerificationStatus.expired and done.finding.verified_live is False
    assert "Пометка из источника: UPD: акция закончилась" in done.finding.assessment.reasons
    assert (await counts(owner_sessionmaker))["findings"] == 1


async def test_a_source_update_needs_this_tasks_evidence_a_clean_note_and_does_not_guess_between_plans(scene):
    await ingest(scene, draft(plan_ref="free"))
    await ingest(scene, draft(plan_ref="pro", amounts=[{"amount": "5", "unit": "usd", "period": "once"}]))
    upd = await scene.evidence(url="https://t.me/s/freebies/13", source_kind="secondary")
    foreign = await scene.evidence(url="https://t.me/s/freebies/14", source_kind="secondary", owner=uuid.uuid4())

    async with transaction(scene.sessionmaker) as session:
        await refused(ErrorCode.validation_error, findings.apply_source_update(
            session, owner_id=scene.owner, task_id=scene.task, service_id="acme", offer_kind="llm", plan_ref=None, campaign_ref=None,
            kind="expired", note="закончилось", evidence_ids=[]))
    async with transaction(scene.sessionmaker) as session:
        await refused(ErrorCode.not_found, findings.apply_source_update(
            session, owner_id=scene.owner, task_id=scene.task, service_id="acme", offer_kind="llm", plan_ref=None, campaign_ref=None,
            kind="expired", note="закончилось", evidence_ids=[foreign]))
    async with transaction(scene.sessionmaker) as session:
        await refused(ErrorCode.validation_error, findings.apply_source_update(
            session, owner_id=scene.owner, task_id=scene.task, service_id="acme", offer_kind="llm", plan_ref=None, campaign_ref=None,
            kind="expired", note="ключ sk-" + "c" * 30, evidence_ids=[upd]))
    assert (await apply_source(scene, evidence_ids=[upd])).kind == "ambiguous"  # план не назван, карточек две — ничего не тронуто
    pro = await apply_source(scene, evidence_ids=[upd], plan_ref="pro", kind="changed_terms")
    assert pro.kind == "applied" and pro.finding.verification_status is VerificationStatus.changed_terms


# ---- срок хранения (N10) -----------------------------------------------------------------------------


async def purge(pg_db, *, now=None):
    engine = pg_db.engine(role=RETENTION)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
            return await findings.purge_expired(session, now=now)
    finally:
        await engine.dispose()


async def test_day_31_hides_ordinary_cards_but_favorites_decisions_and_their_evidence_survive(scene, owner_sessionmaker, pg_db):
    ev_taken, ev_fav, ev_plain, ev_shared = [await scene.evidence() for _ in range(4)]
    taken = (await ingest(scene, draft(plan_ref="taken", evidence=[ev_taken, ev_shared]))).finding
    favorite = (await ingest(scene, draft(plan_ref="fav", evidence=[ev_fav, ev_shared]))).finding
    plain = (await ingest(scene, draft(plan_ref="plain", evidence=[ev_plain]))).finding
    young = (await ingest(scene, draft(plan_ref="young"))).finding
    async with transaction(scene.sessionmaker) as session:
        await findings.decide(session, owner_id=scene.owner, finding_id=taken.finding_id, expected_revision=taken.revision, decision="taken")
        favorite = await findings.set_favorite(session, owner_id=scene.owner, finding_id=favorite.finding_id, expected_revision=favorite.revision, favorite=True)
    for item in (taken, favorite, plain):
        await age(owner_sessionmaker, item.finding_id, 31)
    await age(owner_sessionmaker, young.finding_id, 29)

    report = await purge(pg_db)
    assert (report.findings, report.evidence) == (2, 2)  # taken и plain; их собственные доказательства, но не общее с избранным
    async with transaction(scene.sessionmaker) as session:
        left = {c.finding_id for c in await findings.list_findings(session, owner_id=scene.owner)}
        fav_now = await findings.get_finding(session, owner_id=scene.owner, finding_id=favorite.finding_id)
    assert left == {favorite.finding_id, young.finding_id}
    assert set(fav_now.evidence_ids) == {ev_fav, ev_shared}  # избранное и его доказательства доступны
    state = await counts(owner_sessionmaker)
    assert (state["findings"], state["evidence"], state["offer_decisions"], state["offer_revisions"]) == (2, 2, 1, 4)

    again = await ingest(scene, draft(plan_ref="taken"))  # то же предложение после удаления карточки: решение помнится
    assert again.kind is IngestKind.suppressed and again.finding is None
    assert (await counts(owner_sessionmaker))["findings"] == 2  # карточка ради показа не восстановлена


async def test_a_decision_that_lands_after_the_first_read_still_suppresses_the_recreated_card(scene, owner_sessionmaker, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    from swarmdeck.core.models.findings import OfferDecisionRow

    card = (await ingest(scene, draft(plan_ref="race"))).finding
    async with transaction(scene.sessionmaker) as session:
        await findings.decide(session, owner_id=scene.owner, finding_id=card.finding_id, expected_revision=card.revision, decision="skip")
    async with transaction(owner_sessionmaker) as session:  # очистка по сроку: карточки нет, решение осталось
        await session.execute(text("DELETE FROM findings WHERE finding_id = :f"), {"f": uuid.UUID(card.finding_id)})

    real_get, calls = AsyncSession.get, {"n": 0}

    async def stale_first_read(self, entity, ident, **kw):
        if entity is OfferDecisionRow and calls["n"] == 0:
            calls["n"] += 1
            return None  # решение владельца «ещё не видно»: так выглядит гонка
        return await real_get(self, entity, ident, **kw)

    monkeypatch.setattr(AsyncSession, "get", stale_first_read)
    again = await ingest(scene, draft(plan_ref="race"))
    assert calls["n"] == 1 and again.kind is IngestKind.suppressed and again.finding is None
    assert (await counts(owner_sessionmaker))["findings"] == 0


async def test_rediscovery_does_not_extend_the_retention_of_a_card_but_a_purged_undecided_offer_returns(scene, owner_sessionmaker, pg_db):
    card = (await ingest(scene, draft())).finding
    await age(owner_sessionmaker, card.finding_id, 31)
    seen = await ingest(scene, draft(profile=PROFILE_B))  # повторное обнаружение
    assert seen.finding.finding_id == card.finding_id
    assert (await purge(pg_db)).findings == 1  # срок считается от создания ревизии, а не от last_seen

    back = await ingest(scene, draft())  # решения не было — предложение снова актуально и снова новая карточка
    assert back.kind is IngestKind.created and back.finding.finding_id != card.finding_id
    assert back.finding.offer_revision_id == card.offer_revision_id  # та же материальная ревизия


async def test_the_retention_role_can_delete_cards_but_cannot_touch_decisions_or_revisions(pg_db):
    engine = pg_db.engine(role=RETENTION)
    try:
        async with engine.connect() as conn:
            allowed = {
                table: bool((await conn.execute(text(f"SELECT has_table_privilege(current_user, '{table}', 'DELETE')"))).scalar_one())
                for table in ("findings", "finding_evidence", "evidence", "offer_decisions", "offer_revisions", "offer_identities")
            }
    finally:
        await engine.dispose()
    assert allowed == {"findings": True, "finding_evidence": True, "evidence": True,
                       "offer_decisions": False, "offer_revisions": False, "offer_identities": False}


async def test_evidence_rows_are_immutable(scene, owner_sessionmaker):
    evidence_id = await scene.evidence()
    with pytest.raises(Exception):  # noqa: B017 — триггер БД: любая правка записи наблюдения запрещена
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("UPDATE evidence SET quote = 'подмена' WHERE evidence_id = :e"), {"e": uuid.UUID(evidence_id)})


# ---- замечания независимого ревью ---------------------------------------------------------------------


async def test_evidence_must_be_the_result_of_its_own_operation_not_any_artifact(scene):
    operation_id = await scene.operation()
    unrelated = await scene.artifact()  # артефакт владельца, но не результат этой операции
    async with transaction(scene.sessionmaker) as session:
        await refused(
            ErrorCode.validation_error,
            findings.record_evidence(
                session, operation_id=operation_id, artifact_id=unrelated, producer="fetch", source_kind="official",
                observation_status="available", observed_at=datetime.now(UTC), url=OFFER_URL,
            ),
        )
    other_result = await scene.artifact()
    await scene.link(operation_id, other_result)
    async with transaction(scene.sessionmaker) as session:  # артефакт другой операции тоже не подходит
        await refused(
            ErrorCode.validation_error,
            findings.record_evidence(
                session, operation_id=operation_id, artifact_id=unrelated, producer="fetch", source_kind="official",
                observation_status="available", observed_at=datetime.now(UTC), url=OFFER_URL,
            ),
        )


async def test_a_confirmation_expires_at_read_time_without_a_new_ingest(scene, owner_sessionmaker):
    ok = await scene.evidence()
    card = (await ingest(scene, draft(evidence=[ok]))).finding
    assert card.verified_live is True
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE findings SET verified_at = now() - interval '8 days'"))
    async with transaction(scene.sessionmaker) as session:
        stale = await findings.get_finding(session, owner_id=scene.owner, finding_id=card.finding_id)
        listed = await findings.list_findings(session, owner_id=scene.owner)
    assert stale.verification_status is VerificationStatus.unconfirmed and stale.verified_live is False
    assert stale.verified_at is not None and listed[0].verified_live is False  # время проверки видно, но «живой» она уже не считается
    async with transaction(owner_sessionmaker) as session:
        assert (await session.execute(text("SELECT verification_status FROM findings"))).scalar_one() == "confirmed_terms"  # в БД не переписано


async def test_repeating_an_already_enriched_offer_is_unchanged_and_does_not_bump_the_revision(scene):
    first = (await ingest(scene, draft())).finding
    enriched = await ingest(scene, draft(card_requirement="debit"))
    again = await ingest(scene, draft(card_requirement="debit"))
    assert enriched.kind is IngestKind.enriched and enriched.finding.revision != first.revision
    assert again.kind is IngestKind.unchanged and again.finding.revision == enriched.finding.revision


async def test_a_poorer_draft_after_an_enrichment_is_uncertain_even_with_the_original_digest(scene, owner_sessionmaker):
    original = (await ingest(scene, draft())).finding
    await ingest(scene, draft(card_requirement="debit", expires_at="2099-01-01T00:00:00.000000Z"))
    async with transaction(scene.sessionmaker) as session:
        await findings.decide(session, owner_id=scene.owner, finding_id=original.finding_id,
                              expected_revision=(await findings.get_finding(session, owner_id=scene.owner, finding_id=original.finding_id)).revision,
                              decision="skip")
    poorer = await ingest(scene, draft())  # тот же исходный digest, но теперь он беднее известного
    assert poorer.kind is IngestKind.uncertain and {r.split(": ")[1] for r in poorer.reasons} == {"card_requirement", "expires_at"}
    assert poorer.finding.finding_id == original.finding_id
    state = await counts(owner_sessionmaker)
    assert (state["offer_revisions"], state["findings"], state["offer_decisions"]) == (1, 1, 1)


async def test_amount_conditions_are_filled_in_when_unknown_but_never_overwritten(scene):
    plain = [{"amount": "80", "unit": "usd", "period": "once"}]
    first = (await ingest(scene, draft(amounts=plain))).finding
    assert first.terms.amounts[0].conditions is None
    with_conditions = [{"amount": "80", "unit": "usd", "period": "once", "conditions": "только для новых аккаунтов"}]
    filled = (await ingest(scene, draft(amounts=with_conditions))).finding
    assert filled.terms.amounts[0].conditions == "только для новых аккаунтов"  # неизвестное стало известным
    reworded = [{"amount": "80", "unit": "usd", "period": "once", "conditions": "иначе сформулировано"}]
    kept = (await ingest(scene, draft(amounts=reworded))).finding
    assert kept.terms.amounts[0].conditions == "только для новых аккаунтов"  # перефразирование ничего не перезаписывает
    assert kept.offer_revision_id == first.offer_revision_id


# ---- HTTP -------------------------------------------------------------------------------------------

import httpx  # noqa: E402

from swarmdeck.api.app import create_app  # noqa: E402
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator  # noqa: E402


@pytest.fixture
async def http(scene, sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(scene.owner))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def patch_body(payload, revision):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def test_http_list_get_decide_and_stale_revision(scene, http):
    card = (await ingest(scene, draft())).finding
    listed = (await http.get("/api/findings")).json()["items"]
    assert [c["finding_id"] for c in listed] == [card.finding_id]
    assert (await http.get(f"/api/findings/{card.finding_id}")).json()["data"]["status"] == "new"
    assert (await http.get("/api/findings", params={"only_no_card": "true"})).json()["items"] == []

    path = f"/api/findings/{card.finding_id}"
    done = await http.patch(path, json=patch_body({"decision": "skip"}, card.revision))
    assert done.status_code == 200, done.text
    assert done.json()["result"]["status"] == "skip"
    stale = await http.patch(path, json=patch_body({"decision": "taken"}, card.revision))
    assert stale.status_code == 409, stale.text
    assert (await http.get("/api/findings", params={"status": "new"})).json()["items"] == []


async def test_http_patch_rejects_bad_payloads_and_foreign_finding(scene, http):
    card = (await ingest(scene, draft())).finding
    path = f"/api/findings/{card.finding_id}"
    for payload in ({}, {"decision": "skip", "favorite": True}, {"decision": "bogus"}, {"status": "taken"}):
        response = await http.patch(path, json=patch_body(payload, card.revision))
        assert response.status_code == 422, (payload, response.text)
    missing = await http.patch(f"/api/findings/{uuid.uuid4()}", json=patch_body({"decision": "skip"}, "1"))
    assert missing.status_code == 404, missing.text


async def test_http_export_and_owner_only(scene, http, sessionmaker):
    await ingest(scene, draft())
    csv_response = await http.get("/api/findings/export")
    assert csv_response.status_code == 200 and csv_response.headers["content-type"].startswith("text/csv")
    assert "acme" in csv_response.text
    assert (await http.get("/api/findings/export", params={"format": "md"})).status_code == 200
    app = create_app(sessionmaker, DenyAllAuthenticator())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
        assert (await anon.get("/api/findings")).status_code in (401, 403)


async def test_the_server_raises_the_credentials_and_referral_flags_and_the_model_cannot_lower_them(scene):
    clean = await ingest(scene, draft(service_id="plain", canonical_url="https://acme.example/plain"))
    assert (clean.finding.credentials_in_post, clean.finding.is_referral) == (False, False)

    leaked = await scene.evidence(url="https://acme.example/leak", credentials_redacted=True)
    flagged = await ingest(scene, draft(service_id="leak", canonical_url="https://acme.example/leak", evidence=[leaked]))
    assert flagged.finding.credentials_in_post is True  # модель флаг не ставила: его подняла запись сервера о вырезанном ключе

    referral = await ingest(scene, draft(service_id="ref", canonical_url="https://acme.example/signup?ref=friend42"))
    assert referral.finding.is_referral is True

    # то же предложение пришло снова без доказательства, да ещё с «снятыми» флагами: карточка их не теряет
    again = await ingest(scene, {**draft(service_id="leak", canonical_url="https://acme.example/leak"), "credentials_in_post": False, "is_referral": False})
    assert again.finding.finding_id == flagged.finding.finding_id and again.finding.credentials_in_post is True


async def test_a_later_source_with_a_leaked_key_raises_the_flag_on_the_existing_card(scene):
    first = await ingest(scene, draft(service_id="late", canonical_url="https://acme.example/late"))
    assert first.finding.credentials_in_post is False
    leaked = await scene.evidence(url="https://acme.example/late", credentials_redacted=True)
    second = await ingest(scene, draft(service_id="late", canonical_url="https://acme.example/late", evidence=[leaked]))
    assert second.finding.finding_id == first.finding.finding_id and second.finding.credentials_in_post is True


async def test_a_confirmed_offer_stops_being_live_when_its_own_deadline_passes(scene, owner_sessionmaker):
    ok = await scene.evidence()
    card = (await ingest(scene, draft(evidence=[ok]))).finding
    assert card.verified_live is True
    async with transaction(owner_sessionmaker) as session:  # срок акции вышел уже после подтверждения
        await session.execute(text("UPDATE offer_revisions SET terms = jsonb_set(terms, '{expires_at}', to_jsonb('2020-01-01T00:00:00.000000Z'::text))"))
    async with transaction(scene.sessionmaker) as session:
        read = await findings.get_finding(session, owner_id=scene.owner, finding_id=card.finding_id)
        listed = await findings.list_findings(session, owner_id=scene.owner)
    assert read.verification_status is VerificationStatus.expired and read.verified_live is False
    assert findings_view.filter_findings(listed) == []  # фильтр по умолчанию скрывает истёкшие
    assert len(findings_view.filter_findings(listed, findings_view.FindingFilter(hide_expired=False))) == 1


async def test_fresh_evidence_renews_a_confirmation_that_had_gone_stale(scene, owner_sessionmaker):
    ok = await scene.evidence()
    card = (await ingest(scene, draft(evidence=[ok]))).finding
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE findings SET verified_at = now() - interval '8 days'"))
    async with transaction(scene.sessionmaker) as session:
        assert (await findings.get_finding(session, owner_id=scene.owner, finding_id=card.finding_id)).verified_live is False
    fresh = await scene.evidence()  # новое доверенное наблюдение той же страницы
    again = (await ingest(scene, draft(evidence=[fresh]))).finding
    assert again.verification_status is VerificationStatus.confirmed_terms and again.verified_live is True
    async with transaction(owner_sessionmaker) as session:
        assert (await session.execute(text("SELECT now() - verified_at < interval '1 hour' FROM findings"))).scalar_one() is True


async def test_claim_route_is_read_only_and_always_automatic(scene, owner_sessionmaker):
    # канон 2026-10-15: claim автоматический — барьеры и повтор оффера маршрут не меняют
    from swarmdeck.services import claim_route

    evidence = await scene.evidence()
    result = await ingest(scene, draft(evidence=[evidence], card_requirement="none"))
    before = await counts(owner_sessionmaker)
    async with transaction(scene.sessionmaker) as session:
        decision = await claim_route.route_for(session, owner_id=scene.owner, finding_id=uuid.UUID(result.finding.finding_id))
    assert decision.route.value == "auto" and decision.reasons == ()
    assert await counts(owner_sessionmaker) == before  # маршрут ничего не пишет

    async with transaction(scene.sessionmaker) as session:
        taken = await findings.decide(
            session, owner_id=scene.owner, finding_id=result.finding.finding_id,
            expected_revision=result.finding.revision, decision="taken",
        )
    async with transaction(scene.sessionmaker) as session:
        again = await claim_route.route_for(session, owner_id=scene.owner, finding_id=uuid.UUID(taken.finding_id))
    assert again.route.value == "auto" and again.reasons == ()


async def test_claim_route_http_endpoint_answers_the_owner_and_404s_for_unknown_cards(scene):
    import httpx

    from swarmdeck.api.app import create_app
    from swarmdeck.api.testing import FixedOwnerAuthenticator

    result = await ingest(scene, draft())
    app = create_app(scene.sessionmaker, FixedOwnerAuthenticator(scene.owner))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        ok = await http.get(f"/api/findings/{result.finding.finding_id}/claim-route")
        missing = await http.get(f"/api/findings/{uuid.uuid4()}/claim-route")
    assert ok.status_code == 200 and ok.json()["data"]["route"] == "auto" and ok.json()["data"]["reasons"] == []
    assert missing.status_code == 404
