"""Rejected v0.1.2 replies and the corpus journal contract.

Every fixture under ``fixtures/v012_replies`` is a reply the v0.1.2 engine
actually rejected (or, for the two marked ``derived``, the closest retained
reply reshaped into the documented failure). The test keeps the protocol
strict: a flat ``write`` stays an error and no fixture is executed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from checks.corpus import SUMMARY_FIELDS, collect_summary, render_summary
from sqwidix.actions import ProtocolError
from sqwidix.loop import classify_reply, parse_action, protocol_correction, system_prompt

REPLIES = Path(__file__).resolve().parent / "fixtures" / "v012_replies"
CORPORA = Path(__file__).resolve().parent / "fixtures" / "corpus_v012"
CASES = json.loads((REPLIES / "cases.json").read_text(encoding="utf-8"))["cases"]


def _reply(name: str) -> str:
    return (REPLIES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("case", CASES, ids=[case["file"] for case in CASES])
def test_rejected_v012_reply_keeps_its_error_code(case):
    with pytest.raises(ProtocolError) as caught:
        parse_action(_reply(case["file"]))
    assert caught.value.code == case["code"]


@pytest.mark.parametrize("case", CASES, ids=[case["file"] for case in CASES])
def test_rejected_v012_reply_is_classified(case):
    assert classify_reply(_reply(case["file"])) == case["class"]


@pytest.mark.parametrize("case", CASES, ids=[case["file"] for case in CASES])
def test_correction_names_the_observed_violation(case):
    text = _reply(case["file"])
    with pytest.raises(ProtocolError) as caught:
        parse_action(text)
    correction = protocol_correction(case["code"], str(caught.value), case["finish_reason"], reply_text=text)
    assert case["correction"] in correction


def test_classify_reply_separates_all_four_classes():
    assert classify_reply("<｜DSML｜ calls>") == "native_call"
    assert classify_reply('<tool_calls><invoke name="write"/></tool_calls>') == "native_call"
    assert classify_reply('{"action":"write","path":"x","content":"a\nb"}') == "control_chars"
    assert classify_reply('{"action":"write","path":"x","content":"y"}') == "flat_action"
    assert classify_reply('{"action":"finish","summary":"done"}') == "other"
    assert classify_reply("обычный текст") == "other"


def test_targeted_corrections_differ_from_the_generic_one():
    generic = protocol_correction("invalid_json", "bad", "stop", reply_text="обычный текст")
    native = protocol_correction("invalid_json", "bad", "stop", reply_text="<｜DSML｜ calls>")
    flat = protocol_correction("invalid_schema", "лишние поля: content, path", "stop",
                               reply_text='{"action":"write","path":"x","content":"y"}')
    assert native != generic and "нативный вызов" in native
    assert "Плоская форма" in flat
    assert protocol_correction("invalid_json", "bad", "stop") == generic


def test_system_prompt_limits_verification_to_one_check():
    prompt = system_prompt("coder", frozenset({"read", "grep", "write", "finish"}))
    assert "Проверь результат одним действием" in prompt or "проверь результат одним действием" in prompt
    assert "Повторные проверки без новой информации не нужны" in prompt
    assert "ограничения" in prompt


@pytest.mark.parametrize("case", CASES, ids=[case["file"] for case in CASES])
def test_rejected_v012_reply_gets_a_correction_with_the_action_format(case):
    text = _reply(case["file"])
    with pytest.raises(ProtocolError) as caught:
        parse_action(text)
    correction = protocol_correction(case["code"], str(caught.value), case["finish_reason"])
    assert '{"action": "имя", "params": {...}}' in correction
    assert correction.strip()


def test_flat_write_fixture_is_a_real_flat_action_and_stays_rejected():
    text = _reply("flat_write_valid_json.txt")
    data = json.loads(text)
    assert data["action"] == "write" and "params" not in data
    with pytest.raises(ProtocolError, match="лишние поля"):
        parse_action(text)


def test_fixtures_distinguish_three_failure_classes():
    texts = {case["file"]: _reply(case["file"]) for case in CASES}
    assert "<｜DSML｜" in texts["dsml_search_files.txt"]
    assert "<｜DSML｜" in texts["dsml_write.txt"]
    assert "<｜DSML｜" in texts["dsml_read.txt"]
    assert "\\n" in texts["flat_write_valid_json.txt"][:400]
    assert "\n" in texts["flat_write_raw_newlines.txt"]
    with pytest.raises(json.JSONDecodeError):
        json.loads(texts["flat_write_raw_newlines.txt"])
    # The length fixture is the exact reply the provider cut off at the output limit.
    assert len(texts["truncated_length.txt"]) > 20000
    assert texts["truncated_length.txt"].rstrip().endswith("Math.sin(now *")


def test_summary_reproduces_the_thirteen_row_v012_journal():
    expected = json.loads((CORPORA / "expected_journal.json").read_text(encoding="utf-8"))["rows"]
    rows: list[dict] = []
    for root in ("corpus", "corpus2", "corpus2-retry"):
        summary = collect_summary(CORPORA / root)
        assert summary["errors"] == []
        rows += [{field: row[field] for field in SUMMARY_FIELDS} for row in summary["rows"]]
    rows.sort(key=lambda row: (row.get("captured_at") or "", row.get("case") or ""))
    assert len(rows) == 13
    assert rows == expected
    assert sum(1 for row in rows if row["unknown_usage_calls"] == 1) == 4
    assert sum(1 for row in rows if row["artifact_reason"] == "missing_artifact") == 4
    assert sum(1 for row in rows if row["artifact_reason"] == "browser_unavailable") == 2


def test_summary_marks_missing_and_unreadable_results(tmp_path):
    (tmp_path / "a-case").mkdir()
    (tmp_path / "b-case").mkdir()
    (tmp_path / "b-case" / "result.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "c-case").mkdir()
    (tmp_path / "c-case" / "result.json").write_text(json.dumps({
        "captured_at": "2026-12-10T11:00:00Z", "sha": "abc", "scenario": "CAN-01",
        "profile": "model", "variant": "canonical", "stop_reason": "finish",
        "cli": {"exit_code": 0, "protocol_errors": 1},
        "artifact_check": {"passed": True, "reason": "ok"},
        "spend": {"steps": 4, "input_tokens": 10, "output_tokens": 5, "unknown_usage_calls": 0},
    }), encoding="utf-8")
    summary = collect_summary(tmp_path)
    assert [row["case"] for row in summary["rows"]] == ["a-case", "b-case", "c-case"]
    assert summary["rows"][0]["stop_reason"] == "missing_result"
    assert summary["rows"][1]["stop_reason"] == "unreadable_result"
    assert [error["case"] for error in summary["errors"]] == ["b-case"]
    assert "JSONDecodeError" in summary["errors"][0]["error"]
    assert summary["rows"][2]["protocol_errors"] == 1
    table = render_summary(summary)
    assert table.splitlines()[0].startswith("| case | sha |")
    assert len(table.splitlines()) == 5


def test_summary_is_deterministic_across_runs():
    first = collect_summary(CORPORA / "corpus2")
    second = collect_summary(CORPORA / "corpus2")
    assert first == second
    stamps = [row["captured_at"] for row in first["rows"]]
    assert stamps == sorted(stamps)


def test_mixed_finish_is_not_reported_as_a_flat_action():
    """A finish with both a flat summary and params was rejected as flat_action."""
    mixed = json.dumps({"action": "finish", "summary": "done",
                        "params": {"assumptions": ["one"]}})
    assert classify_reply(mixed) == "other"
    with pytest.raises(ProtocolError, match="лишние поля"):
        parse_action(mixed)
    correction = protocol_correction("invalid_schema", "лишние поля: summary", "stop", reply_text=mixed)
    assert "смешаны плоское поле и params" in correction
    assert "Плоская форма допустима только для finish" not in correction


def test_flat_finish_without_params_still_parses():
    assert parse_action('{"action": "finish", "summary": "ok"}').type == "finish"


def test_flat_write_is_still_a_flat_action():
    text = '{"action": "write", "path": "x", "content": "y"}'
    assert classify_reply(text) == "flat_action"
    assert "Плоская форма допустима только для finish" in protocol_correction(
        "invalid_schema", "лишние поля: content, path", "stop", reply_text=text)
