"""Матрица доступа (К9): каждый маршрут приложения закрыт по умолчанию. Новый маршрут без классификации роняет тест."""

import re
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
from swarmdeck.services.commands import PrincipalKind

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=77)
# Публичны по замыслу: вход владельца (пароль, Telegram Login) до наличия сессии.
PUBLIC = {
    ("POST", "/api/auth/login"), ("POST", "/api/auth/telegram"), ("GET", "/healthz"),
    # Гостевой вход: выдаёт cookie участника, поэтому идёт до наличия сессии (как вход владельца).
    ("POST", "/api/member/login"), ("POST", "/api/member/accept"),
}
# Проверяют cookie-сессию внутри обработчика (нет объявленной зависимости): без cookie — 401.
SESSION_INLINE = {("GET", "/api/auth/session"), ("POST", "/api/auth/logout"), ("POST", "/api/auth/logout-all")}
OWNER_DEPS, AGENT_DEPS, SERVICE_DEPS = {"authenticate"}, {"authenticate_agent", "identify_agent", "_node_of"}, {"authenticate_service"}
# Участник (гость) — своя зависимость: cookie участника, а не сессия владельца.
MEMBER_DEPS = {"authenticate_member"}
# Маршруты агента, которые проверяют bearer-токен внутри обработчика (нет объявленной зависимости).
AGENT_INLINE = {("POST", "/agent/heartbeat")}
# Scrape метрик и цепочка моделей узла: bearer-токен проверяется внутри обработчика.
SERVICE_INLINE = {("GET", "/metrics"), ("GET", "/api/roy/model-chain")}


def walk(routes):
    for route in routes:
        original = getattr(route, "original_router", None)
        if original is not None:
            yield from walk(original.routes)
        elif getattr(route, "methods", None):
            yield route


def endpoints(app):
    for route in walk(app.routes):
        deps = {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}
        for method in sorted(set(route.methods) - {"HEAD", "OPTIONS"}):
            yield method, route.path, deps


def concrete(path):
    values = {"kind": "common", "name": "x", "alias": "m"}
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), str(uuid.uuid4())), path)


def make_app(sessionmaker, authenticator, **kw):
    return create_app(sessionmaker, authenticator, **kw)


async def call(app, method, path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        body = {"json": {}} if method in ("POST", "PUT", "PATCH") else {}
        return await client.request(method, concrete(path), **body)


def run_principal():
    return AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.run, task_id=uuid.uuid4(), run_id=uuid.uuid4())


def test_every_route_is_classified(sessionmaker):
    app = make_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    unknown = [
        (m, p) for m, p, deps in endpoints(app)
        if not (deps & (OWNER_DEPS | AGENT_DEPS | SERVICE_DEPS | MEMBER_DEPS))
        and (m, p) not in PUBLIC | AGENT_INLINE | SESSION_INLINE | SERVICE_INLINE
    ]
    assert unknown == [], f"маршруты без классификации доступа: {unknown}"


async def test_owner_routes_refuse_a_run_principal(sessionmaker):
    app = make_app(sessionmaker, FixedContextAuthenticator(run_principal()))
    leaks = []
    for method, path, deps in endpoints(app):
        if deps & OWNER_DEPS:
            response = await call(app, method, path)
            if response.status_code not in (401, 403):
                leaks.append((method, path, response.status_code))
    assert leaks == []


async def test_owner_routes_refuse_an_anonymous_caller(sessionmaker):
    app = make_app(sessionmaker, DenyAllAuthenticator())
    leaks = []
    for method, path, deps in endpoints(app):
        if deps & OWNER_DEPS:
            response = await call(app, method, path)
            if response.status_code != 401:
                leaks.append((method, path, response.status_code))
    assert leaks == []


async def test_service_routes_are_closed_by_default(sessionmaker):
    app = make_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    leaks = []
    for method, path, deps in endpoints(app):
        if deps & SERVICE_DEPS:
            response = await call(app, method, path)
            if response.status_code not in (401, 403):
                leaks.append((method, path, response.status_code))
    assert leaks == []


async def test_agent_routes_need_a_valid_run_token(sessionmaker):
    """Без токена — 401; с неизвестным токеном — единообразный отказ `stale_run` (не раскрывает, существует ли токен)."""
    app = make_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    leaks = []
    for method, path, deps in endpoints(app):
        if deps & AGENT_DEPS or (method, path) in AGENT_INLINE:
            for headers in ({}, {"Authorization": "Bearer not-a-real-token"}):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                    body = {"json": {"schema_version": "0.2"}} if method in ("POST", "PUT", "PATCH") else {}
                    response = await client.request(method, concrete(path), headers=headers, **body)
                code = response.json().get("error", {}).get("code")
                if response.status_code not in (401, 403, 409) or code not in ("unauthenticated", "forbidden", "stale_run"):
                    leaks.append((method, path, bool(headers), response.status_code, code))
    assert leaks == []


async def test_session_routes_refuse_a_caller_without_a_cookie(sessionmaker):
    from swarmdeck.services.owner_sessions import OwnerSessions

    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"c" * 32)
    app = make_app(sessionmaker, DenyAllAuthenticator(), owner_sessions=sessions)
    for method, path in sorted(SESSION_INLINE):
        assert (await call(app, method, path)).status_code == 401, (method, path)
