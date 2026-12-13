"""S133-11: structured summary cards, safe static HTML rendering, and loop integration."""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.loop import Report, run_task
from sqwidix.session import MemorySession
from sqwidix.summary_cards import (
    CARD_VERSION,
    MAX_CARD_BYTES,
    MAX_CELL_CHARS,
    MAX_ITEM_CHARS,
    MAX_KPIS,
    MAX_LIST_ITEMS,
    MAX_SUMMARY_CHARS,
    MAX_TABLE_COLS,
    MAX_TABLE_ROWS,
    SUMMARY_CARD_FILENAME,
    card_from_finish,
    card_to_json,
    render_html,
)

# Constructed at runtime so no literal secret token exists in source.
SECRET_SK = "sk-" + "0123456789abcdef" * 2
SECRET_GH = "ghp_" + "AbCdEf0123456789" * 2


class _DOMInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[tuple[str, list[tuple[str, str | None]]]] = []
        self.text_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.nodes.append((tag.lower(), [(k.lower(), v) for k, v in attrs]))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.nodes.append((tag.lower(), [(k.lower(), v) for k, v in attrs]))

    def handle_data(self, data: str) -> None:
        self.text_chunks.append(data)


def _parse_html(html_text: str) -> _DOMInspector:
    parser = _DOMInspector()
    parser.feed(html_text)
    parser.close()
    return parser


def _journal(cfg, sid: str = "s1") -> list[dict[str, Any]]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_card_from_finish_full_fields_and_dict_report() -> None:
    report = Report(
        summary="Completed refactor",
        partial=False,
        stop_reason="finish",
        steps=7,
        usd=0.125,
        session="20261213-abc123",
        limitations="Limit from report",
        assumptions=("Assumption A",),
    )
    params = {
        "summary": "Completed refactor",
        "limitations": ["Limit from params", "Limit from report"],
        "assumptions": ["Assumption A", "Assumption B"],
        "report": {
            "changes": ["Updated summary_cards.py", "Wired loop.py"],
            "evidence": ["pytest passed", {"nested": "IGNORED_OBJECT"}],
            "kpis": [
                {"label": "files_changed", "value": 2},
                {"label": "coverage", "value": "98%"},
                {"label": "bad_obj", "value": {"html": "IGNORED"}},
            ],
            "table": {
                "columns": ["File", "Status"],
                "rows": [["summary_cards.py", "added"], ["loop.py", "modified"]],
            },
            "html": "<b>IGNORED_HTML</b>",
            "raw": "IGNORED_RAW",
        },
    }

    card = card_from_finish(params, report, "20261213-abc123", seconds=12.3456, generated_at="2026-12-13T10:00:00Z")

    assert card["version"] == CARD_VERSION
    assert card["session"] == "20261213-abc123"
    assert card["status"] == "finish"
    assert card["summary"] == "Completed refactor"
    assert card["changes"] == ["Updated summary_cards.py", "Wired loop.py"]
    assert card["evidence"] == ["pytest passed"]
    assert card["limitations"] == ["Limit from params", "Limit from report"]
    assert card["assumptions"] == ["Assumption A", "Assumption B"]
    assert card["metrics"] == {"steps": 7, "seconds": 12.346, "usd": 0.125}
    assert card["kpis"] == [
        {"label": "steps", "value": 7},
        {"label": "seconds", "value": 12.346},
        {"label": "usd", "value": 0.125},
        {"label": "files_changed", "value": 2},
        {"label": "coverage", "value": "98%"},
    ]
    assert card["table"] == {
        "columns": ["File", "Status"],
        "rows": [["summary_cards.py", "added"], ["loop.py", "modified"]],
    }
    assert card["generated_at"] == "2026-12-13T10:00:00Z"
    assert card["truncated"] is False
    assert "IGNORED" not in card_to_json(card)


def test_card_from_finish_plain_string_report_and_missing_fields() -> None:
    report = Report(
        summary="Checked docs",
        partial=False,
        stop_reason="finish",
        steps=2,
        usd=0.0,
        session="s-plain",
        limitations="All checks passed",
        report="All checks passed",
    )
    card = card_from_finish({"summary": "Checked docs", "report": "All checks passed"}, report, "s-plain")
    assert card["evidence"] == ["All checks passed"]
    assert card["changes"] == []
    assert card["limitations"] == []
    assert card["table"] == {"columns": [], "rows": []}

    minimal = card_from_finish(None, None, "")
    assert minimal["version"] == 1
    assert minimal["status"] == "finish"
    assert minimal["summary"] == ""
    assert minimal["metrics"] == {"steps": 0, "seconds": 0, "usd": 0.0}
    assert minimal["truncated"] is False


def test_card_from_finish_statuses_partial_stopped_error() -> None:
    base = Report(summary="x", partial=False, stop_reason="finish", steps=1, usd=0.0, session="s1")

    assert card_from_finish({"summary": "x", "partial": True}, base, "s1")["status"] == "partial"
    assert card_from_finish({"summary": "x"}, Report(summary="x", partial=True, stop_reason="finish", steps=1, usd=0.0, session="s1"), "s1")["status"] == "partial"
    assert card_from_finish({"summary": "x"}, Report(summary="x", partial=False, stop_reason="finish", aborted=True, steps=1, usd=0.0, session="s1"), "s1")["status"] == "partial"
    assert card_from_finish({"summary": "x"}, Report(summary="x", partial=True, stop_reason="stopped", steps=1, usd=0.0, session="s1"), "s1")["status"] == "stopped"
    assert card_from_finish({"summary": "x"}, Report(summary="x", partial=True, stop_reason="steps", steps=5, usd=0.0, session="s1"), "s1")["status"] == "stopped"
    assert card_from_finish({"summary": "x"}, Report(summary="x", partial=True, stop_reason="model_error", steps=1, usd=0.0, session="s1"), "s1")["status"] == "error"
    assert card_from_finish({"summary": "x"}, Report(summary="x", partial=True, stop_reason="crash", steps=1, usd=0.0, session="s1"), "s1")["status"] == "error"


def test_card_from_finish_never_trusts_model_claimed_counters() -> None:
    report = Report(summary="done", partial=False, stop_reason="finish", steps=3, usd=0.05, session="s1")
    params = {
        "summary": "done",
        "report": {
            "steps": 999,
            "seconds": 9999,
            "usd": 0.0,
            "changes": ["c1"],
            "kpis": [
                {"label": "steps", "value": 999},
                {"label": "Seconds", "value": 9999},
                {"label": "USD", "value": 0.0},
                {"label": "tests", "value": 42},
            ],
        },
    }
    card = card_from_finish(params, report, "s1", seconds=14)
    assert card["metrics"] == {"steps": 3, "seconds": 14, "usd": 0.05}
    assert card["kpis"] == [
        {"label": "steps", "value": 3},
        {"label": "seconds", "value": 14},
        {"label": "usd", "value": 0.05},
        {"label": "tests", "value": 42},
    ]


def test_card_from_finish_redacts_secrets_everywhere() -> None:
    report = Report(
        summary=f"Used {SECRET_SK}",
        partial=False,
        stop_reason="finish",
        steps=1,
        usd=0.0,
        session="s-sec",
        limitations=f"lim {SECRET_GH}",
        assumptions=(f"asm {SECRET_SK}",),
    )
    params = {
        "summary": f"Used {SECRET_SK}",
        "limitations": [f"lim {SECRET_GH}"],
        "assumptions": [f"asm {SECRET_SK}"],
        "report": {
            "changes": [f"chg {SECRET_SK}"],
            "evidence": [f"evd {SECRET_GH}"],
            "kpis": [{"label": f"k {SECRET_SK}", "value": f"v {SECRET_GH}"}],
            "table": {"columns": [f"col {SECRET_SK}"], "rows": [[f"cell {SECRET_GH}"]]},
        },
    }
    card = card_from_finish(params, report, f"sid-{SECRET_SK}")
    serialized = card_to_json(card)
    assert SECRET_SK not in serialized
    assert SECRET_GH not in serialized
    html_out = render_html(card)
    assert SECRET_SK not in html_out
    assert SECRET_GH not in html_out


def test_card_truncation_limits_and_64kib_json_cap() -> None:
    params = {
        "summary": "S" * (MAX_SUMMARY_CHARS + 200),
        "limitations": [f"L-{i}-" + ("x" * (MAX_ITEM_CHARS + 50)) for i in range(MAX_LIST_ITEMS + 10)],
        "assumptions": [f"A-{i}" for i in range(MAX_LIST_ITEMS + 5)],
        "report": {
            "changes": [f"C-{i}" for i in range(MAX_LIST_ITEMS + 5)],
            "evidence": [f"E-{i}" for i in range(MAX_LIST_ITEMS + 5)],
            "kpis": [{"label": f"kpi-{i}", "value": i} for i in range(MAX_KPIS + 5)],
            "table": {
                "columns": [f"col-{c}" for c in range(MAX_TABLE_COLS + 4)],
                "rows": [[("z" * (MAX_CELL_CHARS + 20)) for _ in range(MAX_TABLE_COLS + 4)] for _ in range(MAX_TABLE_ROWS + 6)],
            },
        },
    }
    report = Report(summary="ok", partial=False, stop_reason="finish", steps=5, usd=0.1, session="s-big")
    card = card_from_finish(params, report, "s-big", seconds=10)

    assert card["truncated"] is True
    assert len(card["summary"]) <= MAX_SUMMARY_CHARS
    assert len(card["changes"]) <= MAX_LIST_ITEMS
    assert len(card["evidence"]) <= MAX_LIST_ITEMS
    assert len(card["limitations"]) <= MAX_LIST_ITEMS
    assert len(card["assumptions"]) <= MAX_LIST_ITEMS
    assert len(card["kpis"]) <= MAX_KPIS
    assert len(card["table"]["columns"]) <= MAX_TABLE_COLS
    assert len(card["table"]["rows"]) <= MAX_TABLE_ROWS
    for row in card["table"]["rows"]:
        assert len(row) <= MAX_TABLE_COLS
        assert all(len(cell) <= MAX_CELL_CHARS for cell in row)

    raw_json = card_to_json(card)
    assert len(raw_json.encode("utf-8")) <= MAX_CARD_BYTES
    parsed = json.loads(raw_json)
    assert parsed["truncated"] is True

    # Multibyte payload directly passed to card_to_json also stays <= 64 KiB.
    oversized = {
        "version": 1,
        "session": "s-multi",
        "status": "finish",
        "summary": "Б" * 4000,
        "changes": ["Ж" * 500 for _ in range(32)],
        "evidence": ["Д" * 500 for _ in range(32)],
        "limitations": ["О" * 500 for _ in range(32)],
        "assumptions": ["П" * 500 for _ in range(32)],
        "kpis": [{"label": "steps", "value": 1}],
        "table": {"columns": ["К"] * 8, "rows": [["Я" * 500 for _ in range(8)] for _ in range(20)]},
        "metrics": {"steps": 1, "seconds": 2, "usd": 0.0},
        "generated_at": "2026-12-13T00:00:00Z",
        "truncated": False,
    }
    bounded_json = card_to_json(oversized)
    assert len(bounded_json.encode("utf-8")) <= MAX_CARD_BYTES
    assert json.loads(bounded_json)["truncated"] is True


def test_render_html_xss_protection_csp_determinism_and_empty_sections() -> None:
    xss_payloads = [
        '<script>alert("xss")</script>',
        '<img src=x onerror="alert(1)">',
        '<iframe src="https://evil.example"></iframe>',
        '<a href="javascript:alert(1)">click</a>',
        '<link rel="stylesheet" href="https://evil.example/x.css">',
        '<form action="https://evil.example"><button onclick="pwn()">Go</button></form>',
        'Quotes "\' & Unicode — Привет 🌍',
    ]
    report = Report(summary=xss_payloads[0], partial=False, stop_reason="finish", steps=2, usd=0.01, session='s-"1"<x>')
    card = card_from_finish(
        {
            "summary": xss_payloads[0],
            "limitations": xss_payloads[1:3],
            "assumptions": [xss_payloads[3], xss_payloads[6]],
            "report": {
                "changes": [xss_payloads[4]],
                "evidence": [xss_payloads[5]],
                "kpis": [{"label": '<script>kpi</script>', "value": '"quoted" & <tag>'}],
                "table": {"columns": ['<th onerror=1>'], "rows": [['<td onclick="x">val']]},
            },
        },
        report,
        's-"1"<x>',
        seconds=5,
        generated_at="2026-12-13T10:00:00Z",
    )

    html_a = render_html(card)
    html_b = render_html(card)
    assert html_a == html_b
    assert "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'" in html_a

    # Dynamic tags must never appear unescaped.
    assert "<script" not in html_a.lower()
    assert "<iframe" not in html_a.lower()
    assert "<img" not in html_a.lower()
    assert "<link" not in html_a.lower()
    assert "<form" not in html_a.lower()
    assert "<button" not in html_a.lower()
    assert "<a " not in html_a.lower()

    parsed = _parse_html(html_a)
    tags = {tag for tag, _ in parsed.nodes}
    assert not tags.intersection({"script", "iframe", "a", "link", "img", "form", "button"})
    for tag, attrs in parsed.nodes:
        for attr_name, attr_val in attrs:
            assert not attr_name.startswith("on"), (tag, attr_name)
            if attr_val is not None and attr_name not in ("http-equiv", "content", "name", "charset"):
                assert "javascript:" not in attr_val.lower()

    # Empty sections are omitted cleanly.
    empty_card = card_from_finish({"summary": "Clean"}, Report(summary="Clean", partial=False, stop_reason="finish", steps=1, usd=0.0, session="s-empty"), "s-empty")
    empty_html = render_html(empty_card)
    assert "<ul>" not in empty_html
    assert "<table>" not in empty_html


def test_loop_writes_atomic_0600_summary_card_and_journal_event(cfg) -> None:
    model = FakeModel([
        act("finish", summary="All done", report={"changes": ["a.py"], "evidence": ["pytest ok"]}, limitations="none"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "do task", "s1")

    assert (report.stop_reason, report.partial, report.exit_code) == ("finish", False, 0)
    card_path = Path(cfg.session.dir) / "s1" / SUMMARY_CARD_FILENAME
    assert card_path.is_file()
    assert stat.S_IMODE(card_path.stat().st_mode) == 0o600
    assert not list((Path(cfg.session.dir) / "s1").glob("*.tmp"))

    data = json.loads(card_path.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["session"] == "s1"
    assert data["status"] == "finish"
    assert data["summary"] == "All done"
    assert data["changes"] == ["a.py"]
    assert data["evidence"] == ["pytest ok"]
    assert data["limitations"] == ["none"]
    assert data["metrics"]["steps"] == 1

    events = [row for row in _journal(cfg, "s1") if row.get("kind") == "summary_card"]
    assert len(events) == 1
    assert events[0]["path"] == SUMMARY_CARD_FILENAME
    assert events[0]["bytes"] == card_path.stat().st_size


def test_loop_partial_finish_and_ephemeral_and_stop(cfg) -> None:
    # Partial finish writes summary-card.json with status == "partial".
    model = FakeModel([act("finish", summary="Partial result", partial=True, limitations="Timeout soon")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "do partial", "s-part")
    assert (report.stop_reason, report.partial, report.exit_code) == ("finish", True, 1)
    card_path = Path(cfg.session.dir) / "s-part" / SUMMARY_CARD_FILENAME
    assert card_path.is_file()
    assert json.loads(card_path.read_text(encoding="utf-8"))["status"] == "partial"

    # Ephemeral MemorySession never creates summary-card.json.
    eph_model = FakeModel([act("finish", summary="Ephemeral done")])
    eph_deps, _ = make_deps(eph_model, FakeBridge())
    eph_deps = replace(eph_deps, session_factory=MemorySession, ephemeral=True)
    eph_report = run_task(cfg, eph_deps, "do ephemeral", "s-eph")
    assert eph_report.stop_reason == "finish"
    assert not (Path(cfg.session.dir) / "s-eph").exists()

    # Non-finish stop reason (e.g. protocol_errors) does not write summary-card.json.
    err_model = FakeModel(["not json"] * 5)
    err_deps, _ = make_deps(err_model, FakeBridge())
    err_report = run_task(cfg, err_deps, "fail", "s-err")
    assert err_report.stop_reason == "protocol_errors"
    assert not (Path(cfg.session.dir) / "s-err" / SUMMARY_CARD_FILENAME).exists()


def test_loop_summary_card_write_failure_is_best_effort(cfg, monkeypatch) -> None:
    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("sqwidix.loop.atomic_write_bytes", boom)
    model = FakeModel([act("finish", summary="Completed despite card write failure")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "do task", "s-fail")

    assert (report.stop_reason, report.partial, report.exit_code) == ("finish", False, 0)
    assert report.summary == "Completed despite card write failure"
    assert not (Path(cfg.session.dir) / "s-fail" / SUMMARY_CARD_FILENAME).exists()

    failed_events = [row for row in _journal(cfg, "s-fail") if row.get("kind") == "summary_card_failed"]
    assert len(failed_events) == 1
    assert failed_events[0]["error"] == "OSError"


def test_loop_summary_card_os_replace_failure_leaves_report_intact(cfg, monkeypatch) -> None:
    import sqwidix.atomic_write as aw

    orig_replace = aw.os.replace

    def fail_on_card(src, dst, *args, **kwargs):
        if dst == SUMMARY_CARD_FILENAME:
            raise OSError("simulated replace failure")
        return orig_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(aw.os, "replace", fail_on_card)
    model = FakeModel([act("finish", summary="Clean report preserved")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "do task", "s-rep-fail")

    assert (report.stop_reason, report.partial, report.exit_code) == ("finish", False, 0)
    assert report.summary == "Clean report preserved"
    assert not (Path(cfg.session.dir) / "s-rep-fail" / SUMMARY_CARD_FILENAME).exists()
    failed_events = [row for row in _journal(cfg, "s-rep-fail") if row.get("kind") == "summary_card_failed"]
    assert len(failed_events) == 1
    assert failed_events[0]["error"] == "ToolError"
