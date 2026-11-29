# ruff: noqa: F811
"""BrowserService.open_session: права, пауза, идемпотентность по command_id и одна живая сессия на запуск."""

import uuid

import pytest
from test_browser_lifecycle import _recorded, browser_client, envelope  # noqa: F401

from swarmdeck.core.db import transaction
from swarmdeck.services import stop
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c15_system import StopReason

pytestmark = pytest.mark.pg


async def opened(client, headers, payload=None, *, command_id=None, expected=200):
    body = envelope(payload or {"mode": "interact", "purpose": "проверка"}, command_id=command_id)
    reply = await client.post("/browser/sessions", json=body, headers=headers)
    assert reply.status_code == expected, reply.text
    return reply.json()


async def test_opening_needs_the_capability_that_matches_the_mode(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read",))
    client, _, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        denied = await opened(client, headers, {"mode": "interact", "purpose": "п"}, expected=403)
        assert denied["error"]["code"] == "forbidden"
        observe = await opened(client, headers, {"mode": "observe", "purpose": "п"})
        assert observe["result"]["mode"] == "observe"


async def test_a_run_without_any_browser_capability_cannot_open_either_mode(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=())
    client, _, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        for mode in ("observe", "interact"):
            await opened(client, headers, {"mode": mode, "purpose": "п"}, expected=403)


async def test_the_same_open_command_returns_the_same_session_and_a_changed_body_conflicts(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    command_id = uuid.uuid4()
    async with client:
        first = await opened(client, headers, command_id=command_id)
        again = await opened(client, headers, command_id=command_id)
        assert again["result"]["session_id"] == first["result"]["session_id"]
        assert renderer.calls.count("open_context") == 1  # повтор не открывает второй контекст
        changed = await opened(client, headers, {"mode": "interact", "purpose": "другая цель"}, command_id=command_id, expected=409)
        assert changed["error"]["code"] == "state_conflict"


async def test_only_one_live_session_per_run_and_a_new_one_after_closing(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        first = await opened(client, headers)
        second = await opened(client, headers, expected=409)  # другой command_id, но сессия уже есть
        assert second["error"]["code"] == "state_conflict" and renderer.calls.count("open_context") == 1
        closed = await client.post(
            f"/browser/sessions/{first['result']['session_id']}/operations",
            json=envelope({"kind": "close", "args": {}}, revision=first["result"]["revision"]), headers=headers,
        )
        assert closed.status_code == 200
        reopened = await opened(client, headers)
        assert reopened["result"]["session_id"] != first["result"]["session_id"]


async def test_a_paused_system_refuses_to_open_and_nothing_is_created(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with transaction(sessionmaker) as session:
        await stop.request_stop(session, reason=StopReason.owner_stop)
    async with client:
        refused = await opened(client, headers, expected=423)
        assert refused["error"]["code"] == "system_paused"
    assert renderer.calls.count("open_context") == 0


async def test_a_wrong_run_token_cannot_open(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, _ = browser_client(run.owner_id)
    async with client:
        reply = await client.post("/browser/sessions", json=envelope({"mode": "interact", "purpose": "п"}), headers={"Authorization": "Bearer wrong-token"})
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "stale_run"  # неверный токен выглядит как устаревший запуск
    assert renderer.calls.count("open_context") == 0
