"""edit_budget_policy и чтение политик/экспозиции: отказы по входным данным не меняют политику."""

import uuid
from decimal import Decimal

import pytest

from swarmdeck.core.db import transaction
from swarmdeck.services import budget
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import COUNT_MAX

pytestmark = pytest.mark.pg

OK = {"limit_usd": "10.000000000000", "window_seconds": 86400, "enabled": True, "configured": True}


async def edit(sessionmaker, scope="paid_global", **over):
    async with transaction(sessionmaker) as session:
        return await budget.edit_budget_policy(session, scope, **{**OK, **over})


async def refused(sessionmaker, **over):
    with pytest.raises(SwarmError) as info:
        await edit(sessionmaker, **over)
    return info.value


async def policy(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await budget.get_budget_policy(session, "paid_global")


async def test_a_valid_edit_bumps_the_revision_and_stores_every_field(sessionmaker):
    before = await policy(sessionmaker)
    after = await edit(sessionmaker, limit_usd="12.5", window_seconds=3600, enabled=False)
    assert int(after.revision) == int(before.revision) + 1
    assert (after.window_seconds, after.enabled, after.configured) == (3600, False, True)
    assert Decimal(str(after.limit)) == Decimal("12.5")


@pytest.mark.parametrize(
    "over",
    [
        {"scope": "нет_такой"}, {"window_seconds": 0}, {"window_seconds": -5}, {"window_seconds": True}, {"window_seconds": "86400"},
        {"window_seconds": COUNT_MAX + 1}, {"enabled": 1}, {"configured": "yes"}, {"limit_usd": None},
        {"configured": False}, {"limit_usd": "-1"}, {"limit_usd": "abc"}, {"limit_usd": "NaN"}, {"limit_usd": 5},
    ],
    ids=str,
)
async def test_invalid_input_is_refused_and_the_policy_stays_as_it_was(sessionmaker, over):
    before = await policy(sessionmaker)
    error = await refused(sessionmaker, **over)
    assert error.code == ErrorCode.validation_error
    assert await policy(sessionmaker) == before


async def test_an_unconfigured_policy_must_not_carry_a_limit_but_may_be_cleared(sessionmaker):
    error = await refused(sessionmaker, configured=False, limit_usd="1")
    assert error.code == ErrorCode.validation_error
    cleared = await edit(sessionmaker, configured=False, limit_usd=None, enabled=False)
    assert cleared.limit is None and cleared.configured is False


async def test_a_stale_expected_revision_is_refused_with_the_current_one(sessionmaker):
    current = await policy(sessionmaker)
    error = await refused(sessionmaker, expected_revision=int(current.revision) + 7)
    assert error.code == ErrorCode.stale_revision and error.current_revision == current.revision
    ok = await edit(sessionmaker, expected_revision=int(current.revision))
    assert int(ok.revision) == int(current.revision) + 1


async def test_reading_an_unknown_scope_is_invalid_and_exposure_starts_at_zero(sessionmaker):
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as info:
            await budget.get_budget_policy(session, "нет_такой")
        assert info.value.code == ErrorCode.validation_error
        with pytest.raises(SwarmError):
            await budget.get_budget_exposure(session, "нет_такой")
        exposure = await budget.get_budget_exposure(session, "paid_global")
    assert (exposure.known_cost_usd, exposure.unsettled_bounds_usd, exposure.held_bounds_usd) == (Decimal(0), Decimal(0), Decimal(0))


async def test_locking_scopes_that_do_not_exist_is_budget_unknown(sessionmaker):
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as info:
            await budget._lock_scopes(session, ("paid_global", f"ghost-{uuid.uuid4()}"))
    assert info.value.code == ErrorCode.budget_unknown
