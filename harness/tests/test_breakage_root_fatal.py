"""Корневой надзиратель/ревьюер тоже обязан оставить actionable отчёт при фатальной поломке."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeModel, RecordingNotifier, act, make_deps

from harness.breakage_report import (
    MAX_TEXT_CHARS,
    REVIEWER,
    WATCHDOG,
    BreakageReport,
    action_for,
)
from harness.loop import _build, run_task
from harness.model import ModelError
from harness.session import Session


def _journal(cfg, sid="s1"):
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _breakages(cfg, sid="s1"):
    return [row for row in _journal(cfg, sid) if row.get("kind") == "breakage_report"]


def test_root_fatal_writes_actionable_breakage_and_keeps_fatal_chat(cfg):
    notifier = RecordingNotifier()
    deps, _lines = make_deps(FakeModel([ModelError("модель не ответила")]), notifier=notifier)
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "model_error"
    assert len(notifier.sent) == 1 and "--resume s1" in notifier.sent[0]

    breakages = _breakages(cfg)
    assert len(breakages) == 1
    row = breakages[0]
    assert row["source"] == WATCHDOG and row["agent"] == "root"
    assert row["cause"] == "model_error" and "модель не ответила" in row["detail"]
    assert row["action"] == action_for("model_error") and "--resume" in row["action"]
    assert row["step"] >= 0 and row["session"] == "s1" and row["delivered"] is False
    assert "harness: поломка" not in notifier.sent[0]  # journal-only report; the separate fatal message reached chat


def test_root_reviewer_fatal_is_tagged_as_reviewer(cfg):
    deps, _lines = make_deps(FakeModel([]))
    session = Session(cfg.session.dir, "s2").create()
    loop = _build(cfg, deps, session)
    loop.role = "reviewer"
    report = loop._finish("crash", "ревью упало", True)
    assert report.stop_reason == "crash"
    rows = [json.loads(line) for line in (Path(session.dir) / "session.jsonl").read_text().splitlines()]
    breakages = [row for row in rows if row.get("kind") == "breakage_report"]
    assert len(breakages) == 1 and breakages[0]["source"] == REVIEWER
    assert breakages[0]["cause"] == "crash" and breakages[0]["detail"] == "ревью упало"


def test_root_success_and_stopped_are_quiet(cfg):
    deps, _lines = make_deps(FakeModel([act("finish", summary="готово")]))
    assert run_task(cfg, deps, "t", "s1").stop_reason == "finish"
    assert _breakages(cfg) == []


def test_root_stopped_is_quiet(cfg):
    deps, _lines = make_deps(FakeModel([]), should_stop=lambda: True)
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "stopped"
    assert _breakages(cfg) == []


@pytest.mark.parametrize("role, source", [("lead", WATCHDOG), ("reviewer", REVIEWER)])
def test_stop_probe_failure_is_reported_without_calling_model(cfg, role, source):
    def broken_probe():
        raise OSError("lease lookup failed; sk-" + "z" * 40)

    seen = []
    deps, lines = make_deps(FakeModel([]), should_stop=broken_probe)
    deps.observer = lambda seq, kind, text: seen.append((kind, text))
    if role == "lead":
        report = run_task(cfg, deps, "check lease", "s1")
    else:
        session = Session(cfg.session.dir, "s1").create()
        session.observer = deps.observer
        loop = _build(cfg, deps, session)
        loop.role = role
        report = loop.run()
    assert report.stop_reason == "stopped"
    row, = _breakages(cfg)
    assert row["source"] == source and row["cause"] == "stop_check_failed"
    assert "OSError: lease lookup failed" in row["detail"] and "z" * 40 not in row["detail"]
    assert "аренд" in row["action"]
    for label in ("причина:", "деталь:", "действие:"):
        assert any(kind == "breakage_report" and label in text for kind, text in seen)
        assert any(label in line for line in lines)


def test_long_breakage_keeps_entire_action():
    report = BreakageReport.build(REVIEWER, "c" * 200, "d" * 1000, "a" * 300, session="s" * 80)
    assert len(report.text) <= MAX_TEXT_CHARS
    assert f"причина: {report.cause}" in report.text
    assert "деталь: d" in report.text
    assert report.text.endswith(f"действие: {report.action}")
