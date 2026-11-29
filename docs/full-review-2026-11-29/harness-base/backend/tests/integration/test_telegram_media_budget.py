"""Media admission uses the existing reservation and usage ledger."""

import uuid
from decimal import Decimal

import pytest

from swarmdeck.core.db import transaction
from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.services import budget
from swarmdeck.services.telegram_media import CentralMediaAdmission
from tests.integration.test_telegram_assignments import running_task

pytestmark = pytest.mark.pg


class Recorder:
    async def record(self, **kwargs):
        return None


async def test_media_reserve_dispatch_unknown_retains_bound(sessionmaker):
    task_id, _ = await running_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        policy = await budget.get_budget_policy(s, "paid_global")
        await budget.edit_budget_policy(
            s,
            "paid_global",
            expected_revision=int(policy.revision),
            limit_usd="10.000000000000",
            window_seconds=86400,
            configured=True,
            enabled=True,
        )
    admission = CentralMediaAdmission(sessionmaker, Recorder())
    reservation_id = await admission.reserve(uuid.uuid4(), task_id, Decimal("0.5"))
    await admission.dispatched(reservation_id)
    await admission.settle(reservation_id, unknown=True)
    async with transaction(sessionmaker) as s:
        reservation = await s.get(BudgetReservation, reservation_id)
        assert reservation.state == "uncertain"
        assert reservation.upper_bound_usd == Decimal("0.5")
        assert reservation.actual_cost_usd is None
