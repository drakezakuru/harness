"""FIND-07: таблица попыток claim: одна попытка на находку, допустимые состояния, нет DELETE у рабочей роли (PostgreSQL)."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from swarmdeck.core.db import transaction

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0xC1)
FINDING = uuid.UUID(int=0xF1)
INSERT = text(
    "INSERT INTO claim_attempts (claim_id, owner_id, finding_id, state, route, reasons) "
    "VALUES (:c, :o, :f, :s, :r, ARRAY['C3'])"
)


def row(**kw):
    return {"c": uuid.uuid4(), "o": OWNER, "f": FINDING, "s": "planned", "r": "owner_only"} | kw


async def test_a_second_attempt_for_the_same_finding_is_rejected_so_a_repeated_callback_cannot_double_claim(sessionmaker):
    async with transaction(sessionmaker) as session:
        await session.execute(INSERT, row())
    with pytest.raises(IntegrityError):
        async with transaction(sessionmaker) as session:
            await session.execute(INSERT, row())


@pytest.mark.parametrize("bad", [{"s": "done"}, {"r": "manual"}])
async def test_unknown_state_or_route_is_rejected(sessionmaker, bad):
    with pytest.raises(IntegrityError):
        async with transaction(sessionmaker) as session:
            await session.execute(INSERT, row(f=uuid.uuid4(), **bad))


async def test_the_runtime_role_can_update_but_never_delete_an_attempt(sessionmaker):
    attempt = row(f=uuid.uuid4())
    async with transaction(sessionmaker) as session:
        await session.execute(INSERT, attempt)
        await session.execute(text("UPDATE claim_attempts SET state = 'waiting_owner' WHERE claim_id = :c"), {"c": attempt["c"]})
    with pytest.raises(DBAPIError):
        async with transaction(sessionmaker) as session:
            await session.execute(text("DELETE FROM claim_attempts WHERE claim_id = :c"), {"c": attempt["c"]})
