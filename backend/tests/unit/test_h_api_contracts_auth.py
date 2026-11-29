"""H-API contracts v1: авторизация worker/CLI/панели на реальном AuthContext."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.auth import AuthContext
from swarmdeck.contracts.auth import (
    ALLOWED_OPERATIONS,
    PRINCIPAL_KIND_VALUES,
    AuthorizationDecision,
    CallerKind,
    authorize,
    can_call,
    principal_value,
    required_auth_scheme,
)
from swarmdeck.contracts.operations import Operation
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

OWNER = uuid.UUID(int=77)
OTHER_OWNER = uuid.UUID(int=78)
RUN = uuid.UUID(int=79)
OTHER_RUN = uuid.UUID(int=80)
NOW = datetime(2026, 11, 22, 10, 0, 0, tzinfo=UTC)


@dataclass(frozen=True)
class FakePrincipal:
    principal_kind: object
    principal_id: uuid.UUID
    owner_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    expires_at: datetime | None = None


def owner(*, expires_at=None) -> FakePrincipal:
    return FakePrincipal(PrincipalKind.owner, OWNER, owner_id=OWNER, expires_at=expires_at)


def worker(*, expires_at=None) -> FakePrincipal:
    return FakePrincipal(PrincipalKind.run, RUN, run_id=RUN, expires_at=expires_at)


def expect_code(code: ErrorCode, call, **kwargs):
    with pytest.raises(SwarmError) as exc:
        call(**kwargs)
    assert exc.value.code is code


def test_principal_constants_match_the_single_source_of_truth():
    assert PRINCIPAL_KIND_VALUES == {kind.value for kind in PrincipalKind}
    assert principal_value(PrincipalKind.run) == "run"
    assert principal_value("owner") == "owner"
    assert principal_value(7) == ""


def test_caller_schemes_and_operation_matrix():
    assert required_auth_scheme(CallerKind.worker) == "run_token"
    assert required_auth_scheme(CallerKind.cli) == "owner_session"
    assert required_auth_scheme(CallerKind.panel) == "owner_session"
    assert set(ALLOWED_OPERATIONS) == set(CallerKind)
    assert can_call(CallerKind.panel, Operation.task_create)
    assert not can_call(CallerKind.worker, Operation.task_create)
    assert not can_call(CallerKind.worker, Operation.task_cancel)
    assert can_call(CallerKind.worker, Operation.worker_check)
    assert not can_call(CallerKind.panel, Operation.worker_clean)
    expect_code(
        ErrorCode.forbidden,
        authorize,
        ctx=owner(),
        caller=CallerKind.panel,
        operation=Operation.worker_clean,
    )


def test_owner_read_is_allowed_without_csrf():
    decision = authorize(
        owner(), caller=CallerKind.panel, operation=Operation.task_read, now=NOW
    )
    assert isinstance(decision, AuthorizationDecision)
    assert decision.principal_id == str(OWNER) and decision.mutation is False
    assert decision.caller is CallerKind.panel and decision.operation is Operation.task_read
    assert (
        authorize(
            owner(), caller=CallerKind.panel, operation=Operation.task_read, csrf_valid=False, now=NOW
        ).mutation
        is False
    )


def test_owner_mutation_requires_csrf():
    for csrf in (None, False):
        expect_code(
            ErrorCode.forbidden,
            authorize,
            ctx=owner(),
            caller=CallerKind.cli,
            operation=Operation.task_create,
            csrf_valid=csrf,
            now=NOW,
        )
    decision = authorize(
        owner(),
        caller=CallerKind.cli,
        operation=Operation.task_cancel,
        csrf_valid=True,
        now=NOW,
    )
    assert decision.mutation is True


def test_worker_bearer_does_not_need_csrf_but_is_bound_to_run():
    decision = authorize(
        worker(), caller=CallerKind.worker, operation=Operation.task_read, csrf_valid=None, now=NOW
    )
    assert decision.principal_kind == "run"
    expect_code(
        ErrorCode.stale_run,
        authorize,
        ctx=worker(),
        caller=CallerKind.worker,
        operation=Operation.task_read,
        target_run_id=OTHER_RUN,
        now=NOW,
    )
    expect_code(
        ErrorCode.forbidden,
        authorize,
        ctx=owner(),
        caller=CallerKind.worker,
        operation=Operation.task_read,
        now=NOW,
    )
    expect_code(
        ErrorCode.forbidden,
        authorize,
        ctx=FakePrincipal(PrincipalKind.run, RUN),
        caller=CallerKind.worker,
        operation=Operation.task_read,
        now=NOW,
    )


def test_owner_scope_is_checked():
    expect_code(
        ErrorCode.forbidden,
        authorize,
        ctx=owner(),
        caller=CallerKind.panel,
        operation=Operation.task_read,
        target_owner_id=OTHER_OWNER,
        now=NOW,
    )
    assert (
        authorize(
            owner(),
            caller=CallerKind.panel,
            operation=Operation.task_read,
            target_owner_id=OWNER,
            now=NOW,
        ).principal_kind
        == "owner"
    )


@pytest.mark.parametrize("expired", [NOW - timedelta(seconds=1), format_time(NOW - timedelta(seconds=1))])
def test_expired_owner_session_is_unauthenticated(expired):
    expect_code(
        ErrorCode.unauthenticated,
        authorize,
        ctx=owner(expires_at=expired),
        caller=CallerKind.panel,
        operation=Operation.task_read,
        now=NOW,
    )


@pytest.mark.parametrize("expired", [NOW - timedelta(seconds=1), format_time(NOW - timedelta(seconds=1))])
def test_expired_run_is_stale(expired):
    expect_code(
        ErrorCode.stale_run,
        authorize,
        ctx=worker(expires_at=expired),
        caller=CallerKind.worker,
        operation=Operation.task_read,
        now=NOW,
    )


def test_valid_expiry_and_missing_context():
    assert authorize(
        owner(expires_at=NOW + timedelta(minutes=5)),
        caller=CallerKind.panel,
        operation=Operation.task_read,
        now=NOW,
    ).principal_id == str(OWNER)
    expect_code(
        ErrorCode.unauthenticated,
        authorize,
        ctx=None,
        caller=CallerKind.panel,
        operation=Operation.task_read,
        now=NOW,
    )
    expect_code(
        ErrorCode.forbidden,
        authorize,
        ctx=FakePrincipal(PrincipalKind.owner, OWNER, owner_id=None),
        caller=CallerKind.cli,
        operation=Operation.task_read,
        now=NOW,
    )


def _guard_app() -> FastAPI:
    app = FastAPI()

    @app.exception_handler(SwarmError)
    async def swarm_error(request: Request, exc: SwarmError) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": exc.code.value, "message": exc.message}}, status_code=exc.http_status
        )

    async def context(request: Request) -> AuthContext | None:
        kind = request.headers.get("x-test-kind")
        if kind is None:
            return None
        expires = NOW - timedelta(seconds=1) if request.headers.get("x-test-expired") else NOW + timedelta(minutes=5)
        if kind == "owner":
            return AuthContext(
                principal_id=OWNER, principal_kind=PrincipalKind.owner, owner_id=OWNER, expires_at=expires
            )
        return AuthContext(
            principal_id=RUN, principal_kind=PrincipalKind.run, run_id=RUN, expires_at=expires
        )

    def guard(caller: CallerKind, operation: Operation):
        async def dependency(request: Request, ctx: AuthContext | None = Depends(context)):
            csrf = None if caller is CallerKind.worker else request.headers.get("x-csrf-token") == "good"
            decision = authorize(ctx, caller=caller, operation=operation, csrf_valid=csrf, now=NOW)
            return {"principal": decision.principal_id, "operation": decision.operation.value}

        return dependency

    @app.post("/v1/tasks")
    async def create(decision: dict = Depends(guard(CallerKind.panel, Operation.task_create))):
        return decision

    @app.post("/v1/checks")
    async def check(decision: dict = Depends(guard(CallerKind.worker, Operation.worker_check))):
        return decision

    return app


async def test_fastapi_integration_enforces_csrf_principal_and_expiry():
    app = _guard_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.post(
            "/v1/tasks", headers={"x-test-kind": "owner", "x-csrf-token": "good"}
        )
        assert response.status_code == 200
        assert response.json()["operation"] == "task.create"

        response = await client.post("/v1/tasks", headers={"x-test-kind": "owner"})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "forbidden"

        response = await client.post(
            "/v1/tasks",
            headers={"x-test-kind": "owner", "x-csrf-token": "good", "x-test-expired": "1"},
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"

        response = await client.post("/v1/tasks", headers={"x-test-kind": "run"})
        assert response.status_code == 403

        response = await client.post("/v1/tasks")
        assert response.status_code == 401

        response = await client.post("/v1/checks", headers={"x-test-kind": "run"})
        assert response.status_code == 200
        assert response.json()["operation"] == "worker.check"

        response = await client.post(
            "/v1/checks", headers={"x-test-kind": "run", "x-test-expired": "1"}
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "stale_run"
