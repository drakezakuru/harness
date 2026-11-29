"""Синхронизация попыток claim: `waiting_owner` не должен застревать (PostgreSQL).

Баг 2026-10-20: `sync_claims` брал только `planned`/`submitted`. Попытка, переведённая
в `waiting_owner`, выпадала из синхронизации навсегда — даже когда задача уже `done`.
В проде так висели 25 попыток, из них 23 с выполненной задачей.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import claim_pipeline, tasks

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0xC2)


async def _attempt(sessionmaker, state: str, task_state: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with transaction(sessionmaker) as session:
        snap = await tasks.create_task(session, goal="claim", created_by=OWNER, role="browser")
        task_id = uuid.UUID(snap.task_id)
        claim_id = uuid.uuid4()
        await session.execute(
            text(
                "INSERT INTO claim_attempts "
                "(claim_id, owner_id, finding_id, state, route, reasons, task_id) "
                "VALUES (:c, :o, :f, :s, 'auto', ARRAY[]::text[], :t)"
            ),
            {"c": claim_id, "o": OWNER, "f": uuid.uuid4(), "s": state, "t": task_id},
        )
    # `ck_tasks_terminal`: терминальные состояния требуют согласованный result_outcome.
    outcome = {"done": "completed", "failed": "failed", "cancelled": "cancelled"}.get(task_state)
    async with transaction(sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET state = :s, result_outcome = :o WHERE id = :t"),
            {"s": task_state, "o": outcome, "t": task_id},
        )
    return claim_id, task_id


async def _finish(
    sessionmaker, task_id: uuid.UUID, *, outcome: str = "completed", summary: str = "готово"
) -> None:
    """Записать итог задачи так, как его вернул бы агент."""
    async with transaction(sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET result = CAST(:r AS jsonb), result_outcome = :o WHERE id = :t"),
            {"r": f'{{"outcome": "{outcome}", "summary": "{summary}"}}', "o": outcome, "t": task_id},
        )


async def _save_key(sessionmaker, finding_id: uuid.UUID) -> None:
    """Ключ, привязанный к находке, — так claim фиксирует настоящее получение."""
    async with transaction(sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO credentials"
                " (credential_id, provider, zone, kind, label, mask, provenance)"
                " VALUES (:c, 'probe', 'harvested', 'api_key', 'probe', 'test', :p)"
            ),
            {"c": uuid.uuid4(), "p": f"finding:{finding_id}"},
        )


async def _finding_of(sessionmaker, claim_id: uuid.UUID) -> uuid.UUID:
    async with transaction(sessionmaker) as session:
        return (
            await session.execute(
                text("SELECT finding_id FROM claim_attempts WHERE claim_id = :c"), {"c": claim_id}
            )
        ).scalar_one()

async def _state(sessionmaker, claim_id: uuid.UUID) -> str:
    async with transaction(sessionmaker) as session:
        return (
            await session.execute(
                text("SELECT state FROM claim_attempts WHERE claim_id = :c"), {"c": claim_id}
            )
        ).scalar_one()


async def test_done_without_a_key_needs_check(sessionmaker):
    """Задача закрылась, но ключа нет — это не успех, а «нужна проверка»."""
    claim_id, task_id = await _attempt(sessionmaker, "waiting_owner", "done")
    await _finish(sessionmaker, task_id, outcome="completed")
    async with transaction(sessionmaker) as session:
        await claim_pipeline.sync_claims(session)
    assert await _state(sessionmaker, claim_id) == "needs_check"


async def test_a_saved_key_makes_the_claim_succeeded(sessionmaker):
    """Ключ, привязанный к находке, — единственный честный признак получения."""
    claim_id, task_id = await _attempt(sessionmaker, "waiting_owner", "done")
    await _finish(sessionmaker, task_id, outcome="completed")
    await _save_key(sessionmaker, await _finding_of(sessionmaker, claim_id))
    async with transaction(sessionmaker) as session:
        await claim_pipeline.sync_claims(session)
    assert await _state(sessionmaker, claim_id) == "succeeded"


async def test_waiting_owner_becomes_failed_when_task_failed(sessionmaker):
    claim_id, _ = await _attempt(sessionmaker, "waiting_owner", "failed")
    async with transaction(sessionmaker) as session:
        await claim_pipeline.sync_claims(session)
    assert await _state(sessionmaker, claim_id) == "failed"


async def test_waiting_owner_stays_when_task_still_waits(sessionmaker):
    claim_id, _ = await _attempt(sessionmaker, "waiting_owner", "waiting")
    async with transaction(sessionmaker) as session:
        await claim_pipeline.sync_claims(session)
    assert await _state(sessionmaker, claim_id) == "waiting_owner"


async def test_a_partial_outcome_is_a_failure_not_a_success(sessionmaker):
    """Агент написал «не выполнен» — панель не должна показывать «забрано»."""
    claim_id, task_id = await _attempt(sessionmaker, "submitted", "done")
    await _finish(sessionmaker, task_id, outcome="partial", summary="браузер недоступен")
    async with transaction(sessionmaker) as session:
        await claim_pipeline.sync_claims(session)
    assert await _state(sessionmaker, claim_id) == "failed"


async def test_submitted_done_without_a_key_needs_check(sessionmaker):
    claim_id, task_id = await _attempt(sessionmaker, "submitted", "done")
    await _finish(sessionmaker, task_id, outcome="completed")
    async with transaction(sessionmaker) as session:
        await claim_pipeline.sync_claims(session)
    assert await _state(sessionmaker, claim_id) == "needs_check"


async def test_finished_attempt_is_not_touched(sessionmaker):
    claim_id, _ = await _attempt(sessionmaker, "succeeded", "failed")
    async with transaction(sessionmaker) as session:
        await claim_pipeline.sync_claims(session)
    # уже закрытая попытка не переписывается задним числом
    assert await _state(sessionmaker, claim_id) == "succeeded"
