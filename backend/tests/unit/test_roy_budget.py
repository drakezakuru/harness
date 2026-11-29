"""Бюджет роя: базовая цена OpenRouter, неизвестная цена и проверка остатка."""

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from swarmdeck.services import roy_budget as budget
from swarmdeck.services import roy_economy as economy

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)
JOB = uuid.UUID(int=901)


def test_known_model_price_and_cost():
    price = budget.resolve_price("openai/gpt-4o-mini")
    assert price is not None
    assert budget.cost_usd(price, 1_000_000, 1_000_000) == Decimal("0.750000000000")


def test_unknown_model_is_not_zero():
    assert budget.resolve_price("ds/kimi-k3") is None
    assert budget.cost_usd(None, 100, 50) is None


def test_overrides_win_over_base_table():
    overrides = {"openai/gpt-4o-mini": budget.ModelPrice(Decimal("1"), Decimal("2"))}
    assert budget.cost_usd(budget.resolve_price("openai/gpt-4o-mini", overrides), 1, 1) == Decimal(
        "0.000003000000"
    )


def test_apply_pricing_keeps_unknown_and_explicit_cost():
    known = economy.TokenRecord(
        "opencode", "k", 1000, 0, NOW, model="openai/gpt-4o-mini"
    )
    unknown = economy.TokenRecord("opencode", "u", 1000, 0, NOW, model="ds/kimi-k3")
    explicit = economy.TokenRecord(
        "bridge", "e", 1000, 0, NOW, model="ds/kimi-k3", cost_usd=Decimal("0.5")
    )
    priced = budget.apply_pricing([known, unknown, explicit])
    assert priced[0].cost_usd == Decimal("0.000150000000")
    assert priced[1].cost_usd is None
    assert priced[2].cost_usd == Decimal("0.5")


def test_records_from_log_use_task_model_only_when_missing(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text(
        json.dumps(
            {
                "id": "p1",
                "model": "openai/gpt-4o-mini",
                "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
            }
        )
        + "\n"
        + json.dumps({"id": "p2", "usage": {"prompt_tokens": 10, "completion_tokens": 0}})
        + "\n",
        encoding="utf-8",
    )
    parsed = budget.records_from_log(log, job_id=JOB, model="ds/kimi-k3")
    assert parsed.records[0].cost_usd == Decimal("0.150000000000")
    assert parsed.records[1].model == "ds/kimi-k3" and parsed.records[1].cost_usd is None


def test_bridge_counters_and_unknown():
    records = budget.parse_bridge_counters(
        [
            {"request_id": "b1", "model": "openai/gpt-4o-mini", "tokens_in": 1_000_000, "tokens_out": 0},
            {"request_id": "b2", "model": "custom/free", "tokens_in": 1, "tokens_out": 1},
        ],
        job_id=JOB,
    )
    assert records[0].source == "bridge" and records[0].cost_usd == Decimal("0.150000000000")
    assert records[1].cost_usd is None


def test_zero_remaining_is_exceeded_and_unknown_is_not_zero():
    zero = economy.UsageTotals(0, 0, 0, 0, Decimal("0"), 0)
    state = budget.evaluate_job_budget(JOB, Decimal("0"), zero)
    assert state.reason == "budget_exceeded" and state.claimable is False

    spent = economy.UsageTotals(1, 10, 0, 0, Decimal("0.01"), 0)
    state = budget.evaluate_job_budget(JOB, Decimal("0.01"), spent)
    assert state.reason == "budget_exceeded" and state.remaining_usd == Decimal(0)

    unknown = economy.UsageTotals(1, 10, 0, 0, Decimal("0.01"), 1)
    state = budget.evaluate_job_budget(JOB, Decimal("1"), unknown)
    assert state.reason == "budget_unknown" and state.projected_usd == Decimal("0.01")


def test_no_limit_is_not_blocked():
    zero = economy.UsageTotals(0, 0, 0, 0, Decimal("0"), 0)
    assert budget.evaluate_job_budget(JOB, None, zero).claimable is True
