"""C11: ручная приблизительная сверка — только по команде владельца, закреплённый источник, без fallback, честный вердикт (PostgreSQL)."""

import asyncio
import os
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from test_orchestrator import boot

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import FixedContextAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.verification import VerificationRequestRow
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.services import verification
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.testing.gateway import Upstream, completion

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=95)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def body(**kw):
    return {"schema_version": "0.2", **kw}


def command(payload, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": None, "payload": payload}


def answers(identity="Я Claude, модель компании Anthropic.", model="claude-3-5-sonnet-20241022", fmt='{"ok": true}'):
    def handler(request):
        text = request.content.decode()
        content = fmt if "JSON" in text else identity
        data = completion(model=model)
        data["choices"][0]["message"]["content"] = content
        if model is None:
            del data["model"]
        return httpx.Response(200, json=data)

    return handler


@pytest.fixture
async def stack(sessionmaker):
    master, hmac_key = os.urandom(32), os.urandom(32)
    upstream = Upstream(handler=answers())
    gateway = Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport(), keys=CryptoKeyRing({1: master}, 1))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), credential_keys=CryptoKeyRing({1: master}, 1), credential_hmac_key=hmac_key, gateway=gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client, upstream


async def connect(client, *, upstream_model="anthropic/claude-3-5-sonnet", free=True, enable=True, alias="m"):
    policy = str(uuid.uuid4())
    cred = (await client.post("/api/credentials", json=body(
        command_id=str(uuid.uuid4()), expected_revision=None, provider="acme", kind="api_key", zone="owner",
        endpoint_policy_id=policy, secret="synthetic-" + os.urandom(12).hex()))).json()["data"]
    cred = (await client.patch(f"/api/credentials/{cred['credential_id']}", json=body(expected_revision=cred["revision"], manual_enabled=enable))).json()["data"]
    prices = {} if free else {"input_price_usd_per_million": "1", "output_price_usd_per_million": "2"}
    source = (await client.post("/api/sources", json=body(
        credential_id=cred["credential_id"], base_url="https://api.acme.example/v1", endpoint_policy_id=policy,
        model_aliases=[alias], capabilities=["llm.free" if free else "llm.paid"], **prices))).json()["data"]
    source = (await client.put(f"/api/sources/{source['source_id']}/models/{alias}", json=body(
        expected_revision=source["revision"], upstream_model=upstream_model, max_output_cap=4096, default_max_output=512,
        paid=not free, free_confirmed=free))).json()["data"]
    source = (await client.patch(f"/api/sources/{source['source_id']}", json=body(expected_revision=source["revision"], manual_enabled=enable))).json()["data"]
    return source


async def run_and_wait(client, selections, **extra):
    started = await client.post("/api/verify/run", json=command({"selections": selections, **extra}))
    assert started.status_code == 201, started.text
    request = started.json()["result"]
    assert request["state"] == "queued" and request["report"] is None
    for _ in range(100):
        current = (await client.get(f"/api/verify/requests/{request['request_id']}")).json()["data"]
        if current["state"] in ("completed", "failed"):
            return current
        await asyncio.sleep(0.05)
    raise AssertionError("сверка не завершилась")


def pick(source, alias="m"):
    return {"source_id": source["source_id"], "alias": alias}


async def test_matching_signals_give_resembles_with_honest_limitations(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    source = await connect(client)
    done = await run_and_wait(client, [pick(source)])
    (check,) = done["report"]["per_source"]
    assert done["state"] == "completed" and check["verdict"] == "resembles" and check["protocol_ok"] is True
    assert check["reported_model"].startswith("claude") and check["usage_reported"] and check["tokens_in"] == 200
    assert done["report"]["technical_errors"] == [] and len(done["report"]["limitations"]) >= 3 and "genuine" not in str(done)
    assert upstream.sent == 2


async def test_a_model_name_of_another_family_is_a_discrepancy_but_a_self_report_alone_is_not(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    source = await connect(client)
    upstream.handler = answers(model="gpt-4o-mini", identity="Я GPT-4.")
    other = (await run_and_wait(client, [pick(source)]))["report"]["per_source"][0]
    assert other["verdict"] == "discrepancies" and any("другого семейства" in n for n in other["observations"])

    upstream.handler = answers(model=None, identity="Я ChatGPT от OpenAI.")
    weak = (await run_and_wait(client, [pick(source)]))["report"]["per_source"][0]
    assert weak["verdict"] == "insufficient_evidence" and any("слабый сигнал" in n for n in weak["observations"])


async def test_a_technical_failure_is_not_a_verdict_and_there_is_no_fallback(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    first = await connect(client)
    await connect(client)  # второй источник той же модели
    seen = []

    def failing(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(503, json={"error": "x"})

    upstream.handler = failing
    done = await run_and_wait(client, [pick(first)])
    (check,) = done["report"]["per_source"]
    assert done["state"] == "completed" and check["availability"] == "technical_error" and check["verdict"] == "insufficient_evidence"
    assert done["report"]["technical_errors"] == [check["check_id"]]
    assert len(set(seen)) == 1  # обращались только к выбранному источнику (ключи у источников разные)


async def test_the_command_is_idempotent_and_nothing_starts_on_its_own(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    source = await connect(client)
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(VerificationRequestRow)) == 0  # добавление ключа и источника сверку не создаёт
    assert upstream.sent == 0
    cid = uuid.uuid4()
    first = await client.post("/api/verify/run", json=command({"selections": [pick(source)]}, cid))
    second = await client.post("/api/verify/run", json=command({"selections": [pick(source)]}, cid))
    assert first.json()["result"]["request_id"] == second.json()["result"]["request_id"]
    await run_and_wait(client, [pick(source)])
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(VerificationRequestRow)) == 2
    await asyncio.sleep(0.3)
    assert upstream.sent == 4  # по две пробы на каждый из двух запросов, повтор команды третьего не создал


async def test_paid_models_need_a_budget_and_unselectable_sources_are_refused_before_any_call(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    paid = await connect(client, free=False)
    assert (await client.post("/api/verify/run", json=command({"selections": [pick(paid)]}))).status_code in (402, 409, 422, 423)
    tiny = await client.post("/api/verify/run", json=command({"selections": [pick(paid)], "budget_limit_usd": "0.000000000001"}))
    assert tiny.status_code in (402, 409, 422, 423) and upstream.sent == 0
    ok = await run_and_wait(client, [pick(paid)], budget_limit_usd="1")
    assert ok["state"] == "completed" and ok["budget_limit_usd"] == "1"

    off = await connect(client, enable=False)
    assert (await client.post("/api/verify/run", json=command({"selections": [pick(off)]}))).status_code == 403
    assert (await client.post("/api/verify/run", json=command({"selections": [pick(paid, "нет")]}))).status_code == 404
    assert (await client.post("/api/verify/run", json=command({"selections": []}))).status_code in (400, 422)


async def test_only_the_owner_can_verify_and_a_stopped_system_takes_no_new_requests(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    source = await connect(client)
    from swarmdeck.services import system

    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="СТОП")
    refused = await client.post("/api/verify/run", json=command({"selections": [pick(source)]}))
    assert refused.status_code in (409, 423, 503) and upstream.sent == 0

    principal = AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.run, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(sessionmaker, FixedContextAuthenticator(principal))), base_url="http://t") as agent:
        assert (await agent.post("/api/verify/run", json=command({"selections": [pick(source)]}))).status_code == 403
        assert (await agent.get("/api/verify/requests")).status_code == 403


async def test_interrupted_requests_are_failed_not_resumed(sessionmaker):
    from swarmdeck.wire.c11_verification import METHOD_VERSION

    async with transaction(sessionmaker) as session:
        session.add(VerificationRequestRow(request_id=uuid.uuid4(), revision=1, owner_id=OWNER, command_id=uuid.uuid4(), state="running", selections=[], method_version=METHOD_VERSION))
    async with transaction(sessionmaker) as session:
        assert await verification.fail_interrupted(session) == 1
    async with transaction(sessionmaker) as session:
        (row,) = (await session.scalars(select(VerificationRequestRow))).all()
        assert row.state == "failed" and "перезапуском" in row.error


async def test_a_verification_never_changes_source_health_or_breaker(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    source = await connect(client)

    async def state():
        async with transaction(sessionmaker) as session:
            row = await session.get(SourceRow, uuid.UUID(source["source_id"]), populate_existing=True)
            cred = await session.get(CredentialRow, row.credential_id, populate_existing=True)
            return row.health, row.breaker, row.consecutive_failures, cred.health

    before = await state()
    for status in (401, 503, 429):
        upstream.handler = lambda request, status=status: httpx.Response(status, json={"error": "x"})
        done = await run_and_wait(client, [pick(source)])
        assert done["report"]["per_source"][0]["availability"] == "technical_error"
        assert await state() == before
    upstream.handler = answers()
    assert (await run_and_wait(client, [pick(source)]))["report"]["per_source"][0]["verdict"] == "resembles"
    assert await state() == before


@pytest.mark.parametrize("fmt", ["not json at all", '{"ok": false}', "[1]"])
async def test_a_broken_json_probe_blocks_the_resembles_verdict(stack, sessionmaker, fmt):
    client, upstream = stack
    await boot(sessionmaker)
    source = await connect(client)
    upstream.handler = answers(fmt=fmt)
    (check,) = (await run_and_wait(client, [pick(source)]))["report"]["per_source"]
    assert check["verdict"] == "insufficient_evidence" and check["protocol_ok"] is False
    assert any("формат не выдержан" in n for n in check["observations"])


async def test_a_changed_source_is_not_called_under_the_old_check_and_the_price_is_pinned(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    source = await connect(client, free=False)
    cid = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        created = await verification.create_request(
            session, DbSources(sessionmaker), owner_id=OWNER, command_id=cid, payload={"selections": [pick(source)], "budget_limit_usd": "1"}
        )
    (pin,) = await _pins(sessionmaker, created.request_id)
    assert pin["upstream_model"] == "anthropic/claude-3-5-sonnet" and float(pin["bound_usd"]) > 0
    await client.put(f"/api/sources/{source['source_id']}/models/m", json=body(
        expected_revision=source["revision"], upstream_model="openai/gpt-4o", max_output_cap=4096, default_max_output=512, paid=True, free_confirmed=False))
    gateway = Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport(), keys=None)
    await verification.execute_request(gateway, sessionmaker, uuid.UUID(created.request_id))
    done = (await client.get(f"/api/verify/requests/{created.request_id}")).json()["data"]
    (check,) = done["report"]["per_source"]
    assert check["availability"] == "technical_error" and "изменились" in check["observations"][0] and upstream.sent == 0


async def _pins(sessionmaker, request_id):
    async with transaction(sessionmaker) as session:
        return (await session.get(VerificationRequestRow, uuid.UUID(request_id))).pins


def test_a_source_cannot_smuggle_text_into_the_stored_model_name():
    assert verification._safe_model_name("claude-3-5-sonnet-20241022") == "claude-3-5-sonnet-20241022"
    assert "sk-" not in verification._safe_model_name("my key is sk-abc def")
    assert verification._safe_model_name("x" * 300) != "x" * 300


async def test_startup_fails_interrupted_requests_and_shutdown_waits_for_running_ones(sessionmaker):
    from swarmdeck.wire.c11_verification import METHOD_VERSION

    async with transaction(sessionmaker) as session:
        session.add(VerificationRequestRow(request_id=uuid.uuid4(), revision=1, owner_id=OWNER, command_id=uuid.uuid4(), state="queued", selections=[], method_version=METHOD_VERSION))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    finished = []

    async def slow():
        await asyncio.sleep(0.2)
        finished.append(True)

    async with app.router.lifespan_context(app):
        async with transaction(sessionmaker) as session:
            (row,) = (await session.scalars(select(VerificationRequestRow))).all()
            assert row.state == "failed"
        task = asyncio.create_task(slow())
        app.state.__dict__.setdefault("verification_tasks", set()).add(task)
    assert finished == [True] and app.state.verification_closing is True


def test_family_detection_is_conservative():
    f = verification.families
    assert f("anthropic/claude-3-5-sonnet") == {"anthropic"} and f("meta-llama/Llama-3.1-70B") == {"meta"} and f("gpt-4o") == {"openai"}
    assert f("acme/fast-1") == set() and f("o1-preview") == {"openai"}


async def test_parallel_requests_cannot_exceed_the_active_limit(stack, sessionmaker):
    from swarmdeck.api.routes import verify as verify_route

    client, upstream = stack
    await boot(sessionmaker)
    source = await connect(client)
    release = asyncio.Event()
    original = upstream.handler

    async def slow(request):
        await release.wait()
        return original(request)

    upstream.handler = original
    started = await asyncio.gather(*[
        client.post("/api/verify/run", json=command({"selections": [pick(source)]})) for _ in range(verify_route.MAX_ACTIVE_RUNS + 3)
    ])
    codes = sorted(r.status_code for r in started)
    assert codes.count(201) <= verify_route.MAX_ACTIVE_RUNS and 429 in codes
    for _ in range(100):  # после завершения слоты освобождаются
        if (await client.post("/api/verify/run", json=command({"selections": [pick(source)]}))).status_code == 201:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("слоты не освободились")
