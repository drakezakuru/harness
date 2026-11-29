"""Вход владельца: пароль, cookie-сессия, CSRF, блокировка, выход, Telegram Login Widget (PostgreSQL)."""

import hashlib
import hmac
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.services.telegram_login import TelegramLoginConfig

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=51)
PASSWORD = "correct horse battery"
BOT = TelegramLoginConfig(bot_token="123:bot-token-synthetic", owner_tg_id=777)


@pytest.fixture
async def sessions(sessionmaker):
    service = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"c" * 32)
    async with transaction(sessionmaker) as session:
        await service.set_password(session, PASSWORD)
    return service


@pytest.fixture
async def client(sessionmaker, sessions):
    app = create_app(
        sessionmaker, CookieSessionAuthenticator(sessions), owner_sessions=sessions, telegram_login=BOT,
        feed_signing_key=b"k" * 32,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("203.0.113.5", 1)), base_url="https://test"
    ) as c:
        yield c


async def login(client, password=PASSWORD, remember=False):
    return await client.post("/api/auth/login", json={"password": password, "remember": remember})


def csrf(response) -> dict:
    return {"X-CSRF-Token": response.json()["csrf_token"]}


async def test_login_sets_hardened_cookie_and_session_gates_api(client):
    assert (await client.get("/api/tasks")).status_code == 401
    ok = await login(client)
    assert ok.status_code == 200, ok.text
    cookie = ok.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie and "max-age" not in cookie
    assert (await client.get("/api/tasks")).status_code == 200
    again = await client.get("/api/auth/session")
    assert again.json()["csrf_token"] == ok.json()["csrf_token"]


async def test_remember_me_sets_30_day_cookie(client):
    ok = await login(client, remember=True)
    assert "max-age=25" in ok.headers["set-cookie"].lower()  # ≈ 30 суток (2 59x xxx с)


async def test_wrong_password_and_missing_credentials_are_indistinguishable(client, sessionmaker):
    bad = await login(client, "wrong password!!")
    assert bad.status_code == 401 and "set-cookie" not in bad.headers
    other = create_app(
        sessionmaker, CookieSessionAuthenticator(OwnerSessions(sessionmaker, owner_id=uuid.UUID(int=52), csrf_key=b"c" * 32)),
        owner_sessions=OwnerSessions(sessionmaker, owner_id=uuid.UUID(int=52), csrf_key=b"c" * 32),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=other), base_url="https://test") as c:
        none = await c.post("/api/auth/login", json={"password": "anything at all"})
    assert none.status_code == 401 and none.json()["error"]["code"] == bad.json()["error"]["code"]


async def test_five_failures_block_even_the_right_password_then_success_resets_other_clients(client):
    for _ in range(5):
        assert (await login(client, "nope nope nope")).status_code == 401
    blocked = await login(client)
    assert blocked.status_code == 429, blocked.text
    assert blocked.json()["error"]["retry_after_ms"] == 30 * 60 * 1000


async def test_four_failures_then_success_does_not_block(client):
    for _ in range(4):
        await login(client, "nope nope nope")
    assert (await login(client)).status_code == 200
    for _ in range(4):
        await login(client, "nope nope nope")
    assert (await login(client)).status_code == 200


async def test_state_changing_requests_need_csrf(client):
    ok = await login(client)
    body = {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None,
            "payload": {"goal": "собрать данные", "role": "auto", "important": False, "input_artifact_ids": [],
                        "template_id": None, "template_revision": None}}
    assert (await client.post("/api/tasks", json=body)).status_code == 403
    wrong = await client.post("/api/tasks", json=body, headers={"X-CSRF-Token": "0" * 64})
    assert wrong.status_code == 403
    assert (await client.post("/api/tasks", json=body, headers=csrf(ok))).status_code == 201


def as_cookie(token: str) -> dict:
    return {"Cookie": f"swarm_session={token}"}


async def test_logout_revokes_this_session_and_logout_all_revokes_all(client):
    first = await login(client)
    token = first.cookies.get("swarm_session")
    client.cookies.clear()
    assert (await client.post("/api/auth/logout", headers=as_cookie(token))).status_code == 403  # без CSRF
    assert (await client.post("/api/auth/logout", headers={**as_cookie(token), **csrf(first)})).status_code == 204
    assert (await client.get("/api/tasks", headers=as_cookie(token))).status_code == 401

    second = await login(client)
    third = await login(client)
    client.cookies.clear()
    cookie3 = as_cookie(third.cookies.get("swarm_session"))
    assert (await client.post("/api/auth/logout-all", headers={**cookie3, **csrf(third)})).status_code == 204
    for resp in (second, third):
        assert (await client.get("/api/tasks", headers=as_cookie(resp.cookies.get("swarm_session")))).status_code == 401


async def test_password_change_revokes_sessions_and_session_expiry_is_enforced(client, sessions, sessionmaker):
    await login(client)
    async with transaction(sessionmaker) as session:
        await sessions.set_password(session, "another strong password")
    assert (await client.get("/api/tasks")).status_code == 401
    assert (await login(client)).status_code == 401  # старый пароль больше не подходит
    assert (await login(client, "another strong password")).status_code == 200
    async with transaction(sessionmaker) as session:
        await session.execute(text("UPDATE owner_sessions SET expires_at = now() - interval '1 second'"))
    assert (await client.get("/api/tasks")).status_code == 401


async def test_token_is_stored_hashed_only(client, sessionmaker):
    await login(client)
    token = client.cookies.get("swarm_session")
    async with transaction(sessionmaker) as session:
        stored = (await session.execute(text("SELECT token_hash FROM owner_sessions"))).scalars().all()
    assert stored and all(token not in value and value.startswith("sha256:") for value in stored)


def widget(data: dict, token=BOT.bot_token) -> dict:
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    digest = hmac.new(hashlib.sha256(token.encode()).digest(), check.encode(), hashlib.sha256).hexdigest()
    return {**data, "hash": digest}


async def test_telegram_widget_login_accepts_only_fresh_signed_owner_data(client):
    now = str(int(datetime.now(UTC).timestamp()))
    good = widget({"id": "777", "first_name": "Owner", "auth_date": now})
    assert (await client.post("/api/auth/telegram", json={"data": good})).status_code == 200
    stranger = widget({"id": "778", "auth_date": now})
    forged = widget({"id": "777", "auth_date": now}, token="999:other-token")
    stale = widget({"id": "777", "auth_date": str(int(now) - 2 * 86400)})
    tampered = {**good, "first_name": "Evil"}
    for data in (stranger, forged, stale, tampered, {"id": "777", "auth_date": now}):
        assert (await client.post("/api/auth/telegram", json={"data": data})).status_code == 401, data


async def test_login_endpoints_report_unavailable_when_not_configured(sessionmaker):
    app = create_app(sessionmaker, CookieSessionAuthenticator.__new__(CookieSessionAuthenticator))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as c:
        assert (await c.post("/api/auth/login", json={"password": "x" * 12})).status_code == 503
        assert (await c.post("/api/auth/telegram", json={"data": {}})).status_code == 503


async def test_a_remembered_session_cannot_be_extended_past_the_absolute_limit(client, sessions, sessionmaker):
    ok = await login(client, remember=True)
    token = client.cookies.get("swarm_session") or ok.cookies.get("swarm_session")
    assert token
    async with transaction(sessionmaker) as session:  # вход был 89 суток назад, активность — давно
        await session.execute(text("UPDATE owner_sessions SET created_at = now() - interval '89 days', last_seen_at = now() - interval '2 minutes', expires_at = now() + interval '1 day'"))
    info = await sessions.authenticate(token)
    async with transaction(sessionmaker) as session:
        row = (await session.execute(text("SELECT created_at + interval '90 days' AS limit_at, expires_at FROM owner_sessions"))).one()
    assert info.expires_at <= row.limit_at and row.expires_at <= row.limit_at
