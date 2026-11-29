"""Исправления по независимому ревью C18: секрет только живому run с правом на модели; harvested-зона — только по
настоящему, расходуемому согласию C05; маска не раскрывает короткий секрет."""

import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.services import leases
from swarmdeck.services.credentials import (
    CredentialReadContext,
    ingest_credential,
    read_secret_for_dispatch,
    record_check_result,
    set_manual_enabled,
)
from swarmdeck.services.sources import (
    create_source,
    set_source_manual_enabled,
    update_source_health,
)
from swarmdeck.testing.claims import make_claim_approval
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

ACTOR = "owner-test"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
def material():
    master, hmac_key = os.urandom(32), os.urandom(32)
    while master == hmac_key:
        hmac_key = os.urandom(32)
    return CryptoKeyRing({1: master}, 1), hmac_key


def secret_of(length: int) -> str:
    return ("synthetic" + os.urandom(32).hex())[:length].ljust(length, "x")


async def expect(code: ErrorCode, coro) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        await coro
    assert caught.value.code is code, caught.value
    return caught.value


async def ready_source(session, material, *, secret=None):
    keys, hmac_key = material
    credential = await ingest_credential(
        session, provider="provider", kind="api_key", label="fixture", secret=secret or secret_of(40),
        master_keys=keys, hmac_key=hmac_key, actor_id=ACTOR, owner_authorized=True,
    )
    credential = await record_check_result(session, credential.credential_id, "healthy", actor_id=ACTOR)
    credential = await set_manual_enabled(
        session, credential.credential_id, True, expected_revision=credential.revision,
        actor_id=ACTOR, owner_authorized=True,
    )
    source = await create_source(
        session, credential_id=credential.credential_id, kind="provider", base_url="https://gateway.example/v1",
        endpoint_policy_id=uuid.uuid4(), protocol="openai_chat", model_aliases=["m"], capabilities=["llm.free"],
        actor_id=ACTOR, owner_authorized=True,
    )
    source = await update_source_health(
        session, source.source_id, "healthy", expected_revision=source.revision, actor_id=ACTOR
    )
    source = await set_source_manual_enabled(
        session, source.source_id, True, expected_revision=source.revision, actor_id=ACTOR, owner_authorized=True
    )
    return credential, source


def context_for(credential, source, run_id, **kw):
    return CredentialReadContext(
        actor_id="gateway", caller_kind="gateway", source_id=uuid.UUID(source.source_id),
        endpoint_policy_id=uuid.UUID(source.endpoint_policy_id), credential_revision=int(credential.revision),
        secret_version=int(credential.secret_version), source_revision=int(source.revision), run_id=run_id, **kw,
    )


async def read_task(sessionmaker, material, credential_id, context):
    async with transaction(sessionmaker) as session:
        value = await read_secret_for_dispatch(session, credential_id, "task", context, keys=material[0])
        try:
            return value.reveal_bytes()
        finally:
            value.clear()


async def test_a_secret_goes_only_to_a_live_run_with_an_llm_capability(sessionmaker, owner_sessionmaker, material):
    live = await start_run(sessionmaker, capabilities=("llm.free",))
    async with transaction(sessionmaker) as session:
        credential, source = await ready_source(session, material, secret=secret_of(40))
    run_id = uuid.UUID(live.run_id)
    assert await read_task(sessionmaker, material, credential.credential_id, context_for(credential, source, run_id))

    for context in {
        "случайный run": context_for(credential, source, uuid.uuid4()),
        "без run": context_for(credential, source, None),
        "чужая эпоха": context_for(credential, source, run_id, run_epoch=999),
    }.values():
        await expect(ErrorCode.forbidden, read_task(sessionmaker, material, credential.credential_id, context))

    no_llm = await start_run(sessionmaker, capabilities=("task.control",), prepare_dispatch=False, holder_id=live.holder_id)
    await expect(
        ErrorCode.forbidden,
        read_task(sessionmaker, material, credential.credential_id, context_for(credential, source, uuid.UUID(no_llm.run_id))),
    )

    async with transaction(owner_sessionmaker) as session:  # срок lease истёк
        await session.execute(
            text("UPDATE agent_runs SET expires_at = now() - interval '1 second' WHERE run_id = :r"), {"r": run_id}
        )
    await expect(ErrorCode.forbidden, read_task(sessionmaker, material, credential.credential_id, context_for(credential, source, run_id)))


async def test_a_revoked_or_finished_run_gets_no_secret(sessionmaker, material):
    live = await start_run(sessionmaker, capabilities=("llm.paid",))
    async with transaction(sessionmaker) as session:
        credential, source = await ready_source(session, material)
    context = context_for(credential, source, uuid.UUID(live.run_id), run_epoch=1)
    assert await read_task(sessionmaker, material, credential.credential_id, context)
    async with transaction(sessionmaker) as session:
        await leases.revoke_lease(session, live.run_id)
    await expect(ErrorCode.forbidden, read_task(sessionmaker, material, credential.credential_id, context))


async def harvested(sessionmaker, material, claim, *, secret=None):
    async with transaction(sessionmaker) as session:
        return await ingest_credential(
            session, provider="provider", kind="api_key", label="harvested", secret=secret or secret_of(40),
            master_keys=material[0], hmac_key=material[1], actor_id=ACTOR, zone="harvested",
            provenance="synthetic", harvested_at=datetime.now(UTC),
            trusted_claim_sink=True, claim_approval=claim,
        )


async def test_harvested_ingestion_consumes_a_real_approval_exactly_once(sessionmaker, owner_sessionmaker, material):
    async with transaction(sessionmaker) as session:
        claim = await make_claim_approval(session)
    stored = await harvested(sessionmaker, material, claim, secret=secret_of(40))
    assert stored.zone == "harvested"
    async with transaction(owner_sessionmaker) as session:
        row = (await session.execute(
            text("SELECT status, consumed_by_operation_id FROM owner_approvals WHERE approval_id = :a"),
            {"a": claim.approval_id},
        )).one()
    assert (row.status, row.consumed_by_operation_id) == ("consumed", claim.operation_id)

    again = await harvested(sessionmaker, material, claim, secret=secret_of(40))  # та же операция — тот же результат
    assert again.zone == "harvested"
    other_operation = replace(claim, operation_id=uuid.uuid4())
    await expect(ErrorCode.state_conflict, harvested(sessionmaker, material, other_operation, secret=secret_of(40)))


@pytest.mark.parametrize("case", ["missing", "pending", "expired", "wrong_kind", "other_owner", "wrong_hash"])
async def test_harvested_ingestion_refuses_anything_but_a_valid_claim_approval(sessionmaker, owner_sessionmaker, material, case):
    async with transaction(sessionmaker) as session:
        match case:
            case "missing":
                claim = None
            case "pending":
                claim = await make_claim_approval(session, approved=False)
            case "expired":
                claim = await make_claim_approval(session, ttl=timedelta(0))
            case "wrong_kind":
                claim = await make_claim_approval(session, kind=ApprovalKind.deploy)
            case "other_owner":
                claim = replace(await make_claim_approval(session), owner_id=uuid.uuid4())
            case "wrong_hash":
                base = await make_claim_approval(session)
                claim = replace(base, target=replace(base.target, payload_hash="sha256:" + "0" * 64))
    with pytest.raises(SwarmError) as caught:
        await harvested(sessionmaker, material, claim)
    assert caught.value.code in (ErrorCode.forbidden, ErrorCode.approval_required, ErrorCode.not_found), caught.value
    async with transaction(owner_sessionmaker) as session:
        count = (await session.execute(text("SELECT count(*) FROM credentials WHERE zone = 'harvested'"))).scalar_one()
    assert count == 0  # откат целиком: ни ключа, ни израсходованного согласия


async def test_a_harvested_secret_is_read_for_a_claim_only_under_the_approval(sessionmaker, material):
    async with transaction(sessionmaker) as session:
        claim = await make_claim_approval(session)
    stored = await harvested(sessionmaker, material, claim)
    async with transaction(sessionmaker) as session:
        enabled = await set_manual_enabled(
            session, stored.credential_id, True, expected_revision=stored.revision, actor_id=ACTOR, owner_authorized=True
        )
        source = await create_source(
            session, credential_id=enabled.credential_id, kind="provider", base_url="https://gateway.example/v1",
            endpoint_policy_id=uuid.uuid4(), protocol="openai_chat", model_aliases=["m"], capabilities=["llm.free"],
            actor_id=ACTOR, owner_authorized=True,
        )

    def ctx(approval):
        return CredentialReadContext(
            actor_id="claim-sink", caller_kind="service", source_id=uuid.UUID(source.source_id),
            endpoint_policy_id=uuid.UUID(source.endpoint_policy_id), credential_revision=int(enabled.revision),
            secret_version=int(enabled.secret_version), source_revision=int(source.revision), claim_approval=approval,
        )

    async def read(approval):
        async with transaction(sessionmaker) as session:
            value = await read_secret_for_dispatch(session, enabled.credential_id, "claim", ctx(approval), keys=material[0])
            value.clear()

    # канон 2026-10-15: гард больше не проверяет согласие — его требует сервис, поэтому код approval_required
    await expect(ErrorCode.approval_required, read(None))  # одного доверенного вызывающего без согласия недостаточно
    async with transaction(sessionmaker) as session:
        fresh = await make_claim_approval(session)
    await read(fresh)
    await expect(ErrorCode.state_conflict, read(replace(fresh, operation_id=uuid.uuid4())))


@pytest.mark.parametrize("length", [1, 3, 4, 8, 15])
async def test_a_short_secret_is_never_revealed_by_the_mask(sessionmaker, material, length):
    value = secret_of(length)
    async with transaction(sessionmaker) as session:
        credential = await ingest_credential(
            session, provider="provider", kind="api_key", label="short", secret=value,
            master_keys=material[0], hmac_key=material[1], actor_id=ACTOR, owner_authorized=True,
        )
    assert credential.mask == ""
    if length >= 8:  # более короткая строка тривиально встречается в любом JSON
        assert value not in credential.model_dump_json()


async def test_a_long_secret_keeps_a_four_character_mask(sessionmaker, material):
    value = secret_of(24)
    async with transaction(sessionmaker) as session:
        credential = await ingest_credential(
            session, provider="provider", kind="api_key", label="long", secret=value,
            master_keys=material[0], hmac_key=material[1], actor_id=ACTOR, owner_authorized=True,
        )
    assert credential.mask == value[-4:]
