# ruff: noqa: F811
"""Регрессии инцидента 2026-10-18: browser_context-аренда не зависает и не душит пул.

Ночью 2026-10-18 десятки browser-задач claim-конвейера падали с `resource_wait` при живом Chrome:
аренды оставались занятыми. Корни, которые здесь фиксируются тестами:

- сессия, чьё закрытие упало один раз (раннер недоступен), застревала в `closing` навсегда:
  свип её больше не выбирал, а аренда продолжала занимать пул, пока жив запуск;
- свип падал с `state_conflict` на сессии, чью аренду actuator уже подтвердил освобождённой
  со своим ack, — сессия не закрывалась никогда;
- потеря рендерера не освобождала аренду сессии вовсе;
- одна «отравленная» сессия прерывала весь проход свипа.
"""

import uuid

import pytest
from test_browser_lifecycle import (  # noqa: F401
    _recorded,
    browser_client,
    envelope,
    open_interactive,
)
from test_browser_sweep_lost import expire, session_state

from swarmdeck.core.db import transaction
from swarmdeck.services import resources, tasks
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg


async def lease_states(sessionmaker, run_id):
    async with transaction(sessionmaker) as db:
        return {
            lease.kind.value: lease.state.value
            for lease in await resources.list_leases(db, run_id=run_id, include_released=True)
        }


async def actuator_release(sessionmaker, run_id):
    """Путь подтверждения actuator'а: releasing → released со своим (случайным) ack."""
    async with transaction(sessionmaker) as db:
        await resources.begin_release_for_run(db, run_id)
        for lease in await resources.list_leases(db, run_id=run_id):
            await resources.confirm_released(db, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)


async def test_sweep_retries_a_session_whose_first_close_failed_and_frees_the_lease(
    sessionmaker, owner_sessionmaker, browser_client
):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, service = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = await open_interactive(client, headers)
    session_id = uuid.UUID(lease["session_id"])
    await expire(owner_sessionmaker, session_id)

    original = renderer.close_context
    failures = 1

    async def flaky(handle):  # первый проход свипа попал в окно недоступности раннера
        nonlocal failures
        if failures:
            failures -= 1
            raise RuntimeError("раннер недоступен")
        await original(handle)

    renderer.close_context = flaky

    assert await service.sweep_expired() == 0
    assert (await session_state(sessionmaker, session_id))[0] == "closing"
    # отсутствие контекста не доказано — место по-прежнему занято
    assert (await lease_states(sessionmaker, run.run_id))["browser_context"] == "active"

    # раннер вернулся: следующий проход свипа обязан довести закрытие до конца
    assert await service.sweep_expired() == 1
    assert await session_state(sessionmaker, session_id) == ("closed", None)
    assert renderer.handles == {}
    assert (await lease_states(sessionmaker, run.run_id))["browser_context"] == "released"
    async with transaction(sessionmaker) as db:
        assert (await resources.get_usage(db)).committed.ram_bytes > 0  # жив запуск: executor ещё занят
        browser_committed = (
            await resources.list_leases(db, run_id=run.run_id)
        )
        assert all(item.state.value == "released" for item in browser_committed if item.kind.value == "browser_context")


async def test_sweep_closes_a_session_whose_lease_the_actuator_already_released(
    sessionmaker, owner_sessionmaker, browser_client
):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, service = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = await open_interactive(client, headers)
    session_id = uuid.UUID(lease["session_id"])

    await actuator_release(sessionmaker, run.run_id)  # запуск закончился раньше, чем сессия истекла
    assert (await lease_states(sessionmaker, run.run_id))["browser_context"] == "released"

    await expire(owner_sessionmaker, session_id)
    assert await service.sweep_expired() == 1  # чужой ack освобождения — не конфликт для закрытия сессии
    assert await session_state(sessionmaker, session_id) == ("closed", None)
    assert renderer.calls.count("close_context") == 1 and renderer.handles == {}


async def test_renderer_loss_frees_the_lease_and_the_run_reopens_and_navigates(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, service = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = await open_interactive(client, headers)
        await service.mark_renderer_lost(uuid.UUID(lease["session_id"]))
        # контекст недостижим и не восстановим: аренда не должна занимать пул до конца запуска
        assert (await lease_states(sessionmaker, run.run_id))["browser_context"] == "released"

        reopened = await open_interactive(client, headers, purpose="после потери рендерера")
        page = await client.post(
            f"/browser/sessions/{reopened['session_id']}/operations",
            json=envelope(
                {"kind": "navigate", "args": {"url": "https://example.com/again"}},
                revision=reopened["revision"],
            ),
            headers=headers,
        )
        assert page.status_code == 200 and page.json()["result"]["page_ref"]


async def finish_by(sessionmaker, run, how):
    async with transaction(sessionmaker) as db:
        revision = (await tasks.get_task_snapshot(db, run.task_id)).revision
        if how == "done":
            await tasks.finish_task(
                db,
                run.task_id,
                run_id=run.run_id,
                run_token=run.run_token,
                expected_revision=revision,
                outcome="completed",
                summary="готово",
            )
        elif how == "failed":
            await tasks.fail_task(db, run.task_id, expected_revision=revision, reason="синтетический сбой")
        else:
            await tasks.cancel_task(db, run.task_id, expected_revision=revision)


@pytest.mark.parametrize("how", ["done", "failed", "cancelled"])
async def test_a_terminal_task_releases_the_browser_lease_and_the_sweep_closes_the_session(
    sessionmaker, owner_sessionmaker, browser_client, how
):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, service = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = await open_interactive(client, headers)
    session_id = uuid.UUID(lease["session_id"])

    await finish_by(sessionmaker, run, how)
    # терминальное состояние задачи уводит аренду из занятых сразу (releasing — до ack актуатора)
    assert (await lease_states(sessionmaker, run.run_id))["browser_context"] == "releasing"

    await actuator_release(sessionmaker, run.run_id)
    assert (await lease_states(sessionmaker, run.run_id))["browser_context"] == "released"

    # брошенная сессия закрывается свипом штатно, без конфликта с уже освобождённой арендой
    await expire(owner_sessionmaker, session_id)
    assert await service.sweep_expired() == 1
    assert await session_state(sessionmaker, session_id) == ("closed", None)
    assert renderer.handles == {}


async def test_one_unclosable_session_does_not_block_the_sweep_of_the_others(
    sessionmaker, owner_sessionmaker, browser_client
):
    first = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    second = await start_run(
        sessionmaker,
        holder_id=first.holder_id,
        prepare_dispatch=False,
        capabilities=("browser.read", "browser.act"),
    )
    client, renderer, service = browser_client(first.owner_id)
    async with client:
        poisoned = await open_interactive(client, {"Authorization": f"Bearer {first.run_token}"})
        healthy = await open_interactive(client, {"Authorization": f"Bearer {second.run_token}"})
    poisoned_id, healthy_id = uuid.UUID(poisoned["session_id"]), uuid.UUID(healthy["session_id"])

    await actuator_release(sessionmaker, first.run_id)  # «отрава»: аренда уже released с чужим ack
    await expire(owner_sessionmaker, poisoned_id, healthy_id)

    assert await service.sweep_expired() == 2  # обе закрыты, проход не прерван
    assert await session_state(sessionmaker, poisoned_id) == ("closed", None)
    assert await session_state(sessionmaker, healthy_id) == ("closed", None)
    assert renderer.handles == {}
