"""HTTP-слой: конверт ошибок C0, correlation id, права и первые читающие маршруты."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import (
    DenyAllAuthenticator,
    FixedContextAuthenticator,
    FixedOwnerAuthenticator,
)
from swarmdeck.core.db import transaction
from swarmdeck.services import operations as ops
from swarmdeck.services.commands import CommandSpec, Outcome, PrincipalKind, run_command
from swarmdeck.testing.factories import digest, make_task
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=1)
OTHER = uuid.UUID(int=2)


@pytest.fixture
async def build(sessionmaker):
    clients: list[httpx.AsyncClient] = []

    def make(authenticator, *, raise_app_exceptions=True):
        app = create_app(sessionmaker, authenticator)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
        client = httpx.AsyncClient(transport=transport, base_url="http://test")
        clients.append(client)
        client.app = app
        return client

    yield make
    for client in clients:
        await client.aclose()


async def seed_command(sessionmaker, owner=OWNER):
    spec = CommandSpec(
        principal_id=owner, principal_kind=PrincipalKind.owner, command_kind="task.create",
        target_scope="owner", command_id=uuid.uuid4(), expected_revision=None, target_id=None,
        payload={"goal": "g"},
    )

    async def handler(session):
        return Outcome(entity_type="task", entity_id=uuid.uuid4(), revision=1, result={"ok": True})

    return spec, await run_command(sessionmaker, spec, handler)


def assert_error(response: httpx.Response, status: int, code: ErrorCode):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["schema_version"] == "0.2" and set(body) == {"schema_version", "error"}
    assert body["error"]["code"] == code.value
    assert body["error"]["correlation_id"] == response.headers["X-Correlation-Id"]
    return body["error"]


async def test_owner_reads_the_stored_command_receipt(sessionmaker, build):
    spec, stored = await seed_command(sessionmaker)
    client = build(FixedOwnerAuthenticator(OWNER))
    response = await client.get(f"/api/commands/{spec.command_id}")
    assert response.status_code == 200
    assert response.json() == stored.model_dump(mode="json")
    uuid.UUID(response.headers["X-Correlation-Id"])


async def test_correlation_id_is_echoed_when_valid_and_replaced_when_not(sessionmaker, build):
    client = build(FixedOwnerAuthenticator(OWNER))
    mine = str(uuid.uuid4())
    kept = await client.get(f"/api/commands/{uuid.uuid4()}", headers={"X-Correlation-Id": mine})
    assert kept.headers["X-Correlation-Id"] == mine
    replaced = await client.get(f"/api/commands/{uuid.uuid4()}", headers={"X-Correlation-Id": "x" * 8})
    assert replaced.headers["X-Correlation-Id"] != "x" * 8
    uuid.UUID(replaced.headers["X-Correlation-Id"])


async def test_foreign_and_missing_commands_are_indistinguishable(sessionmaker, build):
    spec, _ = await seed_command(sessionmaker, owner=OWNER)
    other = build(FixedOwnerAuthenticator(OTHER))
    foreign = assert_error(await other.get(f"/api/commands/{spec.command_id}"), 404, ErrorCode.not_found)
    missing = assert_error(await other.get(f"/api/commands/{uuid.uuid4()}"), 404, ErrorCode.not_found)
    assert {k: v for k, v in foreign.items() if k != "correlation_id"} == {
        k: v for k, v in missing.items() if k != "correlation_id"
    }


async def test_bad_path_value_is_a_validation_error_without_echo(sessionmaker, build):
    client = build(FixedOwnerAuthenticator(OWNER))
    marker = "ZQ" * 10
    error = assert_error(await client.get(f"/api/commands/{marker}"), 422, ErrorCode.validation_error)
    assert error["field_errors"] and error["field_errors"][0]["field"] == "path.command_id"
    assert marker not in str(error)


async def test_unauthenticated_and_non_owner_principals_are_refused(sessionmaker, build):
    anonymous = build(DenyAllAuthenticator())
    assert_error(await anonymous.get(f"/api/commands/{uuid.uuid4()}"), 401, ErrorCode.unauthenticated)

    run = AuthContext(
        principal_id=uuid.uuid4(), principal_kind=PrincipalKind.run, run_id=uuid.uuid4(), task_id=uuid.uuid4()
    )
    agent = build(FixedContextAuthenticator(run))
    assert_error(await agent.get(f"/api/commands/{uuid.uuid4()}"), 403, ErrorCode.forbidden)
    assert_error(await agent.get(f"/api/operations/{uuid.uuid4()}"), 403, ErrorCode.forbidden)


async def test_operation_read_returns_public_fields_only(sessionmaker, build):
    async with transaction(sessionmaker) as session:
        task_id = await make_task(await session.connection())
        prepared = await ops.prepare(
            session, kind=OperationKind.fetch, safety=OperationSafety.read_only,
            logical_action_key="fetch:1", arguments_hash=digest("x"), task_id=task_id,
            remote_idempotency_key="internal-key",
        )
    client = build(FixedOwnerAuthenticator(OWNER))
    response = await client.get(f"/api/operations/{prepared.operation.operation_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == "0.2" and body["data"]["state"] == "prepared"
    assert body["data"]["attempt_ids"] == [str(prepared.attempt.attempt_id)]
    assert "internal-key" not in response.text and "remote_idempotency_key" not in response.text
    assert_error(await client.get(f"/api/operations/{uuid.uuid4()}"), 404, ErrorCode.not_found)


async def test_unknown_route_and_wrong_method_use_the_error_envelope(sessionmaker, build):
    client = build(FixedOwnerAuthenticator(OWNER))
    assert_error(await client.get("/api/nothing"), 404, ErrorCode.not_found)
    assert_error(await client.post(f"/api/commands/{uuid.uuid4()}"), 422, ErrorCode.validation_error)


async def test_retry_after_is_rounded_up_to_seconds(sessionmaker, build):
    client = build(FixedOwnerAuthenticator(OWNER))

    @client.app.get("/limited")
    async def limited():
        raise SwarmError(ErrorCode.rate_limited, retry_after_ms=1500)

    response = await client.get("/limited")
    error = assert_error(response, 429, ErrorCode.rate_limited)
    assert response.headers["Retry-After"] == "2" and error["retry_after_ms"] == 1500
    assert error["retryable"] is True


async def test_unexpected_failure_leaks_nothing(sessionmaker, build):
    client = build(FixedOwnerAuthenticator(OWNER), raise_app_exceptions=False)
    secret = "sk-" + "a1B2" * 8

    @client.app.get("/boom")
    async def boom():
        raise RuntimeError(f"сбой с {secret}")

    response = await client.get("/boom")
    error = assert_error(response, 503, ErrorCode.dependency_unavailable)
    assert secret not in response.text and "RuntimeError" not in response.text
    assert error["field_errors"] == []
