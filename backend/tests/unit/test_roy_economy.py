"""Волна 5: парсер токенов, отчёты и лимиты (без БД)."""

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from swarmdeck.services import roy_economy as economy
from swarmdeck.wire.errors import SwarmError

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def test_opencode_step_finish_json():
    line = json.dumps(
        {
            "type": "step_finish",
            "timestamp": 1_760_000_000_000,
            "part": {
                "id": "part-1",
                "tokens": {"input": 1200, "output": 300, "cache": {"read": 50}},
                "cost": 0.0042,
            },
        }
    )
    status, record = economy.parse_line(line, source="opencode", line_key="1")
    assert status == "usage"
    assert record.tokens_in == 1200 and record.tokens_out == 300 and record.cache_read == 50
    assert record.cost_usd == Decimal("0.004200000000")
    assert record.event_key == "part-1"
    assert record.observed_at.year == 2025


def test_openai_usage_object():
    line = json.dumps(
        {"id": "resp-1", "model": "kimi-k3", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    )
    status, record = economy.parse_line(line, source="bridge", line_key="2")
    assert status == "usage"
    assert (record.tokens_in, record.tokens_out, record.model) == (10, 5, "kimi-k3")
    assert record.cost_usd is None  # цены нет — это не ноль


@pytest.mark.parametrize(
    "line",
    [
        "tokens: 100 in / 20 out cost=$0.001",
        "input_tokens=100 output_tokens=20 cache_read=7 cost=0.001",
        "usage 100 input 20 output",
    ],
)
def test_text_lines(line):
    status, record = economy.parse_line(line, source="bridge", line_key=line)
    assert status == "usage"
    assert record.tokens_in == 100 and record.tokens_out == 20


def test_non_usage_and_malformed():
    assert economy.parse_line("обычная строка лога", source="s", line_key="1")[0] == "skip"
    assert economy.parse_line('{"broken":', source="s", line_key="2")[0] == "malformed"


def test_parse_log_dedup_and_counters(tmp_path):
    path = tmp_path / "agent.log"
    record = {"id": "same", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    path.write_text(
        json.dumps(record) + "\n"
        + json.dumps(record) + "\n"
        + '{"broken":\n'
        + "noise\n"
        + "tokens: 2 in / 3 out\n",
        encoding="utf-8",
    )
    result = economy.parse_log_file(path, source="opencode", job_id=uuid.uuid4())
    assert len(result.records) == 2
    assert result.duplicates == 1 and result.malformed == 1 and result.skipped == 1


def test_totals_do_not_treat_unknown_as_zero():
    known = economy.TokenRecord("s", "1", 10, 5, NOW, cost_usd=Decimal("0.01"))
    unknown = economy.TokenRecord("s", "2", 10, 5, NOW)
    summary = economy.totals([known, unknown])
    assert summary.known_cost_usd == Decimal("0.01") and summary.unknown_calls == 1
    assert summary.cost_known is False and summary.total_cost_usd is None


def test_budget_limits():
    ok = economy.assert_within_budget(Decimal("10"), Decimal("50"), additional_usd=Decimal("1"))
    assert ok.exceeded is False and ok.remaining_usd == Decimal("39")
    with pytest.raises(SwarmError) as exceeded:
        economy.assert_within_budget(Decimal("50"), Decimal("50"), additional_usd=Decimal("1"))
    assert exceeded.value.code.value == "budget_exceeded"
    with pytest.raises(SwarmError) as unknown:
        economy.assert_within_budget(Decimal("0"), Decimal("50"), unknown_calls=1)
    assert unknown.value.code.value == "budget_unknown"


def test_budget_without_limit():
    status = economy.assert_within_budget(Decimal("999"), None, unknown_calls=2)
    assert status.exceeded is False


def test_report_grouping_and_wave_report():
    records = [
        economy.TokenRecord("opencode", "1", 100, 10, NOW, agent="a", model="m", job_id=uuid.uuid4()),
        economy.TokenRecord(
            "bridge", "2", 50, 5, NOW, agent="a", model="m", job_id=uuid.uuid4(), cost_usd=Decimal("0.02")
        ),
    ]
    report = economy.wave_report_from_records(records)
    assert report["totals"]["tokens_total"] == 165
    assert report["totals"]["unknown_calls"] == 1
    assert report["by_agent"][0]["label"] == "a" and report["by_agent"][0]["calls"] == 2
    assert {item["label"] for item in report["by_source"]} == {"opencode", "bridge"}


def test_settings_defaults():
    settings = economy.EconomySettings(uuid.uuid4(), economy.DEFAULT_DAILY_LIMIT_USD, 24, 0)
    assert settings.daily_limit_usd == Decimal("100")
    assert economy.daily_window_start(NOW).isoformat().startswith("2026-10-18T12:00")