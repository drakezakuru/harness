# SPDX-License-Identifier: AGPL-3.0-or-later
"""Стоимость роя: чистые агрегаты без БД (деньги, неизвестные вызовы, план vs факт)."""

from __future__ import annotations

import uuid

from swarmdeck.services import roy_cost

JOB = uuid.uuid4()


def test_money_keeps_small_values_and_drops_noise() -> None:
    assert str(roy_cost._money("0.012345")) == "0.012345"
    assert str(roy_cost._money("0.100000000000")) == "0.1"
    assert str(roy_cost._money(None)) == "0"
    assert str(roy_cost._money("not-money")) == "0"


def test_unknown_price_is_counted_not_zeroed() -> None:
    value = roy_cost._empty()
    heavy = {
        "model": "m-1",
        "calls": 3,
        "tokens_in": 100,
        "tokens_out": 20,
        "known_cost_usd": "0.25",
        "unknown_calls": 2,
    }
    roy_cost._add_row(value, heavy)
    roy_cost._finish(value)
    assert value["calls"] == 3
    assert value["tokens_total"] == 120
    assert value["cost_usd"] == "0.25"
    assert value["unknown_calls"] == 2
    assert value["by_model"][0]["model"] == "m-1"


def test_plan_actual_uses_only_its_tasks() -> None:
    ledger = [
        {"job_id": JOB, "model": "m", "calls": 1, "tokens_in": 10, "tokens_out": 5,
         "known_cost_usd": "0.5", "unknown_calls": 0},
        {"job_id": uuid.uuid4(), "model": "m", "calls": 1, "tokens_in": 99, "tokens_out": 99,
         "known_cost_usd": "9", "unknown_calls": 0},
    ]
    actual = roy_cost._plan_actual([{"id": JOB}], ledger)
    assert actual["tokens_total"] == 15
    assert actual["cost_usd"] == "0.5"