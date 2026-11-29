"""Итог вызова модели подтверждён записью evidence: урезанное тело ошибки без секретов или причина отказа до отправки (PostgreSQL)."""

import uuid

import httpx
import pytest
from sqlalchemy import text
from test_gateway_paid import only, refused

from swarmdeck.core.db import transaction
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.services import leases
from swarmdeck.services.artifacts import ArtifactStorage, get_artifact_meta, open_artifact
from swarmdeck.services.gateway_evidence import MAX_BODY_BYTES, EvidenceRecorder, render_evidence
from swarmdeck.testing.gateway import Upstream, paid_spec, snapshot, source_of
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=4242)
PRODUCER = uuid.UUID(int=4243)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def run(sessionmaker):
    return await start_run(sessionmaker, capabilities=("llm.paid", "llm.free"))


@pytest.fixture
async def make_gateway(sessionmaker, tmp_path):
    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    made: list[Gateway] = []

    def factory(upstream, *specs):
        gateway = Gateway(
            sessionmaker, StaticSources(source_of(*specs)), transport=upstream.transport(),
            evidence=EvidenceRecorder(sessionmaker, storage, owner_id=OWNER, producer_id=PRODUCER),
        )
        made.append(gateway)
        return gateway

    factory.storage = storage
    yield factory
    for gateway in made:
        await gateway.aclose()


async def stored(owner_sessionmaker, storage, operation_id):
    async with transaction(owner_sessionmaker) as session:
        row = (await session.execute(text(
            "SELECT e.evidence_id, e.producer, e.observation_status, e.url, e.artifact_id, e.classification, o.outcome_evidence_id "
            "FROM evidence e JOIN external_operations o ON o.outcome_evidence_id = e.evidence_id WHERE o.operation_id = :o"
        ), {"o": operation_id})).one()
        meta = await get_artifact_meta(session, owner_id=OWNER, artifact_id=row.artifact_id)
    with open_artifact(storage, meta) as handle:
        return row, handle.read().decode("utf-8")


async def test_a_provider_error_is_proved_by_a_trimmed_secret_free_copy_of_its_answer(make_gateway, run, owner_sessionmaker):
    leaked = "sk-" + "a1B2c3D4e5F6g7H8i9J0" * 2
    body = {"error": {"message": f"Invalid key {leaked}", "type": "invalid_request_error"}, "pad": "x" * 30_000}
    upstream = Upstream(lambda request: httpx.Response(500, json=body))
    gateway = make_gateway(upstream, paid_spec())
    error = await refused(gateway, run, ErrorCode.dependency_unavailable)
    await gateway.registry.wait_idle(5)

    operation = only((await snapshot(owner_sessionmaker))["operations"])
    row, content = await stored(owner_sessionmaker, make_gateway.storage, operation.operation_id)
    assert str(operation.operation_id) == error.operation_id
    assert (row.producer, row.observation_status, row.classification) == ("gateway", "available", "owner_private")
    assert row.outcome_evidence_id == row.evidence_id and row.url and row.url.startswith("https://")
    assert "http_status: 500" in content and "provider_error" in content and "invalid_request_error" in content
    assert leaked not in content and len(content.encode()) <= MAX_BODY_BYTES and content.endswith("[обрезано]")


async def test_a_refusal_before_sending_is_proved_by_its_reason_alone(make_gateway, run, monkeypatch, owner_sessionmaker):
    real = leases.authenticate_run
    calls = {"n": 0}

    async def flaky(session, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise SwarmError(ErrorCode.stale_run)
        return await real(session, **kw)

    monkeypatch.setattr(leases, "authenticate_run", flaky)
    upstream = Upstream()
    gateway = make_gateway(upstream, paid_spec())
    await refused(gateway, run, ErrorCode.stale_run)
    await gateway.registry.wait_idle(5)

    operation = only((await snapshot(owner_sessionmaker))["operations"])
    row, content = await stored(owner_sessionmaker, make_gateway.storage, operation.operation_id)
    assert upstream.sent == 0 and row.observation_status == "unavailable"
    assert "reason: stale_run" in content and "http_status" not in content


def test_the_rendered_evidence_never_exceeds_the_limit_and_handles_empty_and_binary_bodies():
    op = uuid.uuid4()
    for body in (None, b"", b"\xff\xfe\x00" * 20_000, ("я" * 20_000).encode()):
        raw, _ = render_evidence(operation_id=op, host="api.example.com", status=502, reason="provider_error", body=body)
        assert len(raw) <= MAX_BODY_BYTES and raw.decode("utf-8") and str(op) in raw.decode("utf-8")


async def test_a_failed_evidence_write_leaves_the_outcome_unknown_instead_of_inventing_a_proof(
    make_gateway, run, monkeypatch, owner_sessionmaker
):
    async def broken(self, **kw):
        return None

    monkeypatch.setattr(EvidenceRecorder, "record", broken)
    upstream = Upstream(lambda request: httpx.Response(500, json={"error": "boom"}))
    gateway = make_gateway(upstream, paid_spec())
    await refused(gateway, run, ErrorCode.dependency_unavailable)
    await gateway.registry.wait_idle(5)

    operation = only((await snapshot(owner_sessionmaker))["operations"])
    assert str(getattr(operation.state, "value", operation.state)) == "unknown" and operation.outcome_evidence_id is None
