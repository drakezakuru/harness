from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from checks.corpus import (
    FIXTURES,
    check_artifact,
    check_svg,
    collect_case,
    load_manifest,
    sha256_text,
)

ROOT = Path(__file__).resolve().parents[2]


def test_canonical_prompts_are_exact_and_hashed():
    manifest = load_manifest()
    expected = {
        "CAN-01": "Generate an SVG of a pelican riding a bicycle",
        "CAN-02": (
            "Create a self-contained HTML file ogre.html with an interactive SVG or Canvas scene of an ogre "
            "guarding a stone bridge at dusk, including animated torchlight and a toggleable patrol mode."
        ),
        "CAN-03": (
            "Create analog_clock.html — a single-file analog clock using HTML5 Canvas with smooth second hand, "
            "hour numerals 1-12, and dark/light theme toggle."
        ),
    }
    for scenario, prompt in expected.items():
        row = manifest["scenarios"][scenario]
        assert row["prompt"] == prompt
        assert sha256_text(row["prompt"]) == sha256_text(prompt)
        assert row["asset"].endswith((".svg", ".html"))
    assert manifest["limits"] == {"seconds": 240, "steps": 8}


def test_svg_check_accepts_valid_fixture_and_rejects_broken_xml():
    good = check_svg(FIXTURES / "pelican-valid.svg")
    assert good["passed"] is True and good["reason"] == "ok"
    assert good["details"]["width"] > 0 and good["details"]["height"] > 0

    broken = check_svg(FIXTURES / "pelican-invalid.svg")
    assert broken["passed"] is False and broken["reason"] == "xml_error"

    wrong = check_svg(FIXTURES / "pelican-wrong-root.svg")
    assert wrong["passed"] is False and wrong["reason"] == "wrong_root"

    missing = check_svg(FIXTURES / "missing.svg")
    assert missing["passed"] is False and missing["reason"] == "missing_artifact"


def _write_case(tmp_path: Path, *, exit_code: int, stop_reason: str, protocol_errors: int) -> Path:
    case = tmp_path / "case"
    (case / "work").mkdir(parents=True)
    (case / "sessions" / "s1").mkdir(parents=True)
    shutil.copy(FIXTURES / "pelican-valid.svg", case / "work" / "pelican.svg")
    (case / "run.json").write_text(json.dumps({
        "captured_at": "2026-12-09T16:00:00Z",
        "sha": "a" * 40,
        "version": "0.1.1",
        "scenario": "CAN-01",
        "profile": "model",
        "variant": "canonical",
        "flags": ["run", "--non-interactive"],
        "limits": {"seconds": 240, "steps": 8},
        "prompt_sha256": sha256_text("prompt"),
        "api_key": "must-not-leak",
    }), encoding="utf-8")
    events = [
        {"type": "thread.started", "thread_id": "s1"},
        {"type": "item.completed", "item": {
            "id": "final", "exit_code": exit_code, "stop_reason": stop_reason,
            "partial": exit_code != 0, "summary": "result", "limitations": "",
        }},
        {"type": "turn.completed", "usage": {
            "steps": 4, "input_tokens": 120, "output_tokens": 30,
            "unknown_usage_calls": 0, "usage_known": True, "usd": 0.0,
        }},
    ]
    (case / "events.jsonl").write_text("\n".join(json.dumps(row) for row in events) + "\n", encoding="utf-8")
    journal = [{"agent": "root", "step": 1, "tool": "write", "ok": True}]
    journal += [{"agent": "root", "step": index + 2, "kind": "protocol_error", "error": "bad final"}
                for index in range(protocol_errors)]
    (case / "sessions" / "s1" / "session.jsonl").write_text(
        "\n".join(json.dumps(row) for row in journal) + "\n", encoding="utf-8")
    return case


def test_report_separates_cli_from_valid_artifact(tmp_path):
    case = _write_case(tmp_path, exit_code=1, stop_reason="seconds_exhausted", protocol_errors=2)
    result = collect_case(case, "CAN-01")
    assert result["cli"]["exit_code"] == 1
    assert result["stop_reason"] == "seconds_exhausted"
    assert result["cli"]["protocol_errors"] == 2
    assert result["artifact_check"]["passed"] is True
    assert result["artifact"]["sha256"]
    assert result["spend"]["input_tokens"] == 120


def test_report_records_full_success(tmp_path):
    case = _write_case(tmp_path, exit_code=0, stop_reason="finish", protocol_errors=0)
    result = collect_case(case, "CAN-01")
    assert result["cli"]["exit_code"] == 0
    assert result["cli"]["stop_reason"] == "finish"
    assert result["cli"]["protocol_errors"] == 0
    assert result["artifact_check"]["reason"] == "ok"


def test_report_redacts_metadata_secrets(tmp_path):
    case = _write_case(tmp_path, exit_code=0, stop_reason="finish", protocol_errors=0)
    result = collect_case(case, "CAN-01")
    assert "must-not-leak" not in json.dumps(result)


@pytest.mark.browser_artifacts
def test_browser_fixtures_cover_torch_patrol_and_clock():
    from playwright.sync_api import sync_playwright  # noqa: F401 - required, not optional (V13-B04)

    for name, scenario, expected in (
        ("ogre-valid.html", "CAN-02", True),
        ("ogre-no-torch.html", "CAN-02", False),
        ("ogre-no-patrol.html", "CAN-02", False),
        ("ogre-canvas-valid.html", "CAN-02", True),
        ("ogre-canvas-no-patrol.html", "CAN-02", False),
        ("clock-valid.html", "CAN-03", True),
        ("clock-static.html", "CAN-03", False),
        ("clock-no-numerals.html", "CAN-03", False),
    ):
        result = check_artifact(scenario, FIXTURES / name)
        assert result["passed"] is expected, (name, result)


def test_report_keeps_a_startup_failure_without_a_final_item(tmp_path):
    case = _write_case(tmp_path, exit_code=0, stop_reason="finish", protocol_errors=0)
    (case / "events.jsonl").write_text(json.dumps({
        "type": "error", "message": "model_unavailable", "exit_code": 2,
    }) + "\n", encoding="utf-8")
    result = collect_case(case, "CAN-01")
    assert result["cli"]["exit_code"] == 2
    assert result["stop_reason"] == "model_unavailable"
    assert result["cli"]["partial"] is True
