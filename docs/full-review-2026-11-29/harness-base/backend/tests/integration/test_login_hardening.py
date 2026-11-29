"""Вход владельца: доверенные прокси, Origin, продление cookie, no-store, залп попыток, гонка со сменой пароля, повтор входа Telegram (PostgreSQL)."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text
from starlette.requests import Request
from test_owner_login import (  # noqa: F401
    BOT,
    OWNER,
    PASSWORD,
    client,
    csrf,
    login,
    sessions,
    widget,
)

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator, client_key, same_origin
from swarmdeck.core.db import transaction
from swarmdeck.services import owner_sessions
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
PROXY = "203.0.113.5"


def fake_request(*, peer, forwarded=None, trusted=(PROXY,), origin=None, host="test"):
    headers = [(b"host", host.encode())]
    if forwarded is not None:
        headers.append((b"x-forwarded-for", forwarded.encode()))
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    app = SimpleNamespace(state=SimpleNamespace(trusted_proxies=frozenset(trusted)))
    return Request({"type": "http", "headers": headers, "client": (peer, 1), "app": app, "method": "POST", "path": "/"})


def test_a_forwarded_address_counts_only_from_a_trusted_proxy_and_only_its_rightmost_untrusted_hop():
    assert client_key(fake_request(peer="198.51.100.1", forwarded="10.0.0.9")) == "198.51.100.1"  # чужой источник: заголовок игнорируется
    assert client_key(fake_request(peer=PROXY, forwarded="198.51.100.9")) == "198.51.100.9"
    assert client_key(fake_request(peer=PROXY, forwarded="6.6.6.6, 198.51.100.9")) == "198.51.100.9"  # левую часть подделал клиент
    assert client_key(fake_request(peer=PROXY, forwarded="198.51.100.9, " + PROXY)) == "198.51.100.9"
    assert client_key(fake_request(peer=PROXY, forwarded="2001:db8::7")) == "2001:db8::7"
    assert client_key(fake_request(peer=PROXY, forwarded="not-an-ip")) == PROXY and client_key(fake_request(peer=PROXY)) == PROXY
    assert client_key(fake_request(peer=PROXY, forwarded="198.51.100.9", trusted=())) == PROXY  # доверенных нет — не верим никому


def test_a_browser_request_from_another_origin_is_refused_while_scripts_without_origin_pass():
    assert same_origin(fake_request(peer=PROXY)) and same_origin(fake_request(peer=PROXY, origin="https://test"))
    assert not same_origin(fake_request(peer=PROXY, origin="https://evil.example")) and not same_origin(fake_request(peer=PROXY, origin="null"))
    assert not same_origin(fake_request(peer=PROXY, origin="https://test.evil.example"))


@pytest.fixture
async def behind_proxy(sessionmaker, sessions):  # noqa: F811
    app = create_app(sessionmaker, CookieSessionAuthenticator(sessions), owner_sessions=sessions, telegram_login=BOT, feed_signing_key=b"k" * 32, trusted_proxies=[PROXY])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(PROXY, 1)), base_url="https://test") as c:
        yield c


async def test_failures_of_one_client_behind_the_proxy_do_not_lock_out_the_owner_from_another_address(behind_proxy):
    scanner = {"X-Forwarded-For": "198.51.100.66"}
    for _ in range(5):
        assert (await behind_proxy.post("/api/auth/login", json={"password": "wrong password!"}, headers=scanner)).status_code == 401
    assert (await behind_proxy.post("/api/auth/login", json={"password": PASSWORD}, headers=scanner)).status_code == 429  # сканер заблокирован
    spoof = {"X-Forwarded-For": "203.0.113.200, 198.51.100.66"}  # подмена левой части не освобождает от блокировки
    assert (await behind_proxy.post("/api/auth/login", json={"password": PASSWORD}, headers=spoof)).status_code == 429
    owner = {"X-Forwarded-For": "192.0.2.10"}
    assert (await behind_proxy.post("/api/auth/login", json={"password": PASSWORD}, headers=owner)).status_code == 200


async def test_mutating_requests_from_another_origin_are_refused_even_with_a_valid_csrf_token(client):  # noqa: F811
    response = await login(client)
    headers = csrf(response)
    command = {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None, "payload": {"domain": "acme.example"}}
    evil = await client.post("/api/official-domains", json=command, headers={**headers, "Origin": "https://evil.example"})
    assert evil.status_code == 403
    assert (await client.post("/api/auth/logout", headers={**headers, "Origin": "https://evil.example"})).status_code == 403
    assert (await client.get("/api/official-domains")).json()["items"] == []  # ничего не выполнено
    ok = await client.post("/api/official-domains", json=command, headers={**headers, "Origin": "https://test"})
    assert ok.status_code == 200
    assert (await client.post("/api/auth/logout", headers=headers)).status_code == 204  # без Origin (скрипт, бот): решает CSRF-токен


async def test_a_remembered_session_gets_its_cookie_extended_with_activity_and_a_plain_one_does_not(client, sessionmaker):  # noqa: F811
    await login(client, remember=True)
    async with transaction(sessionmaker) as session:
        await session.execute(text("UPDATE owner_sessions SET last_seen_at = now() - interval '2 hours', expires_at = now() + interval '1 day'"))
    refreshed = await client.get("/api/auth/session")
    assert refreshed.status_code == 200 and "max-age=" in refreshed.headers["set-cookie"].lower()
    assert int(refreshed.headers["set-cookie"].lower().split("max-age=")[1].split(";")[0]) > 29 * 86400
    await client.post("/api/auth/logout", headers=csrf(refreshed))
    await login(client, remember=False)
    assert "set-cookie" not in (await client.get("/api/auth/session")).headers


async def test_private_api_answers_are_never_cacheable(client):  # noqa: F811
    response = await login(client)
    assert (await client.get("/api/auth/session")).headers["cache-control"] == "no-store"
    assert (await client.get("/api/tasks")).headers["cache-control"] == "no-store"
    assert response.headers["cache-control"] == "no-store"


async def test_a_burst_of_parallel_wrong_passwords_from_one_client_is_cut_off_by_the_limit(client):  # noqa: F811
    results = await asyncio.gather(*[client.post("/api/auth/login", json={"password": f"wrong password {i}"}) for i in range(12)])
    codes = sorted(r.status_code for r in results)
    assert codes.count(401) == owner_sessions.FAIL_LIMIT and codes.count(429) == 12 - owner_sessions.FAIL_LIMIT
    assert (await login(client)).status_code == 429  # блокировка действует и против верного пароля


async def test_the_queue_of_password_checks_is_bounded_and_overflow_is_refused_without_touching_the_database(sessions, monkeypatch):  # noqa: F811
    monkeypatch.setattr(owner_sessions, "MAX_WAITING_LOGINS", 1)
    sessions._slots = asyncio.Semaphore(0)  # проверки идут медленно: слотов нет
    waiting = asyncio.create_task(sessions.login("wrong password!", client_key="a", remember=False))
    await asyncio.sleep(0.05)
    with pytest.raises(SwarmError) as refused:
        await sessions.login("wrong password!", client_key="b", remember=False)
    assert refused.value.code is ErrorCode.rate_limited
    sessions._slots.release()
    with pytest.raises(SwarmError) as late:
        await waiting
    assert late.value.code is ErrorCode.unauthenticated


async def test_a_password_changed_during_verification_does_not_issue_a_session_for_the_old_password(sessions, sessionmaker, monkeypatch):  # noqa: F811
    real = asyncio.to_thread

    async def verify_then_change(function, *args):
        result = function(*args)
        monkeypatch.setattr(owner_sessions.asyncio, "to_thread", real)  # смена пароля сама хеширует через to_thread
        async with transaction(sessionmaker) as session:  # пока шла проверка, владелец сменил пароль
            await sessions.set_password(session, "a brand new password")
        return result

    monkeypatch.setattr(owner_sessions.asyncio, "to_thread", verify_then_change)
    with pytest.raises(SwarmError) as refused:
        await sessions.login(PASSWORD, client_key="x", remember=False)
    assert refused.value.code is ErrorCode.unauthenticated
    async with transaction(sessionmaker) as session:
        assert (await session.execute(text("SELECT count(*) FROM owner_sessions WHERE revoked_at IS NULL"))).scalar_one() == 0
    assert (await sessions.login("a brand new password", client_key="x", remember=False)).token


async def test_a_signed_telegram_login_is_accepted_once_and_a_replay_is_refused(client, sessionmaker, owner_sessionmaker):  # noqa: F811
    now = str(int(datetime.now(UTC).timestamp()))
    good = widget({"id": "777", "first_name": "Owner", "auth_date": now})
    assert (await client.post("/api/auth/telegram", json={"data": good})).status_code == 200
    assert (await client.post("/api/auth/telegram", json={"data": good})).status_code == 401  # тот же перехваченный набор данных
    fresh = widget({"id": "777", "first_name": "Owner", "auth_date": str(int(now) - 1)})
    assert (await client.post("/api/auth/telegram", json={"data": fresh})).status_code == 200
    async with transaction(owner_sessionmaker) as session:  # у рабочей роли UPDATE на эту таблицу нет
        await session.execute(text("UPDATE telegram_logins SET seen_at = now() - interval '3 days'"))
    assert (await client.post("/api/auth/telegram", json={"data": widget({"id": "777", "auth_date": str(int(now) - 2)})})).status_code == 200
    async with transaction(sessionmaker) as session:
        assert (await session.execute(text("SELECT count(*) FROM telegram_logins"))).scalar_one() == 1  # старые отпечатки убраны


async def test_non_ascii_credentials_are_a_plain_refusal_not_a_server_error(client, sessions):  # noqa: F811
    from swarmdeck.services.telegram_login import verify_login

    assert sessions.csrf_valid("token", "ёжик") is False and sessions.csrf_valid("token", None) is False
    config = SimpleNamespace(bot_token="123456:synthetic-bot-token-value-0000000000", owner_tg_id=7)
    with pytest.raises(SwarmError) as refused:
        verify_login({"id": "7", "auth_date": "1", "hash": "ёжик" * 16}, config, now=datetime.now(UTC))
    assert refused.value.code is ErrorCode.unauthenticated


async def test_telegram_login_bounds_the_body_and_counts_bad_signatures_toward_the_block(client, sessionmaker):  # noqa: F811
    now = str(int(datetime.now(UTC).timestamp()))
    huge = await client.post("/api/auth/telegram", content=b'{"data": {"x": "' + b"a" * 5000 + b'"}}', headers={"content-type": "application/json"})
    assert huge.status_code == 413
    many = {f"k{i}": "v" for i in range(40)}
    assert (await client.post("/api/auth/telegram", json={"data": many})).status_code == 422
    forged = widget({"id": "777", "auth_date": now}, token="999:other-token")
    codes = [(await client.post("/api/auth/telegram", json={"data": forged})).status_code for _ in range(8)]
    assert codes[0] == 401 and codes[-1] == 429  # неверные подписи тоже упираются в блокировку клиента
    good = widget({"id": "777", "auth_date": now})
    assert (await client.post("/api/auth/telegram", json={"data": good})).status_code == 429
