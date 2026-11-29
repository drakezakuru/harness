import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeModel, act, make_deps

from harness.breakage_report import REVIEWER, WATCHDOG, BreakageReporter
from harness.jev import Verdict
from harness.loop import run_task


@pytest.mark.parametrize("operation", ["ask", "scheduled", "dangerous"])
@pytest.mark.parametrize("failure", ["none", "exception"])
def test_jev_failure_has_actionable_report(cfg, operation, failure):
    class Unavailable:
        def classify(self, _request):
            if failure == "exception":
                raise OSError("transport disconnected")

    # A path outside the workspace triggers a mandatory check, while the
    # scheduled check for an ordinary write should not change admission.
    path = "../outside.txt" if operation == "dangerous" else "ordinary.txt"
    request = (act("jev_ask", question="allowed?") if operation == "ask"
               else act("write", path=path, content="written"))
    replies = iter((request, act("finish", summary="done")))
    deps, _ = make_deps(FakeModel(lambda _: next(replies)), bridge=Unavailable())
    observed = []
    deps.observer = lambda *event: observed.append(event)
    cfg = replace(cfg, jev=replace(cfg.jev, every_n_steps=1))
    result = run_task(cfg, deps, "report failed check", "jev-down")
    assert result.stop_reason == "finish"
    rows = [json.loads(line) for line in (Path(cfg.session.dir) / "jev-down" / "session.jsonl").read_text().splitlines()]
    row, = [row for row in rows if row.get("kind") == "breakage_report"]
    assert row["source"] == (REVIEWER if operation == "ask" else WATCHDOG)
    assert row["cause"] == "jev_unavailable" and row["step"] == 1
    assert row["detail"] and "JEV" in row["action"]
    if failure == "exception":
        assert "OSError" in row["detail"]
    assert any(kind == "breakage_report" and row["action"] in text for _, kind, text in observed)
    workspace = Path(cfg.workspace.root)
    assert (workspace / "ordinary.txt").exists() == (operation == "scheduled")
    assert not (workspace.parent / "outside.txt").exists()


def test_jev_success_is_not_a_breakage(cfg):
    class Available:
        def classify(self, _request):
            return Verdict(0.9)

    replies = iter((act("jev_ask", question="allowed?"), act("finish", summary="done")))
    deps, _ = make_deps(FakeModel(lambda _: next(replies)), bridge=Available())
    result = run_task(cfg, deps, "negative verdict isn't an outage", "jev-ok")
    assert result.stop_reason == "finish"
    assert "breakage_report" not in (Path(cfg.session.dir) / "jev-ok" / "session.jsonl").read_text()


def test_failed_journal_keeps_original_report_in_fallback_log(caplog):
    def write(_record):
        raise OSError("do not log the sink exception body")

    reporter = BreakageReporter(None, write)
    with caplog.at_level(logging.ERROR, logger="harness.breakage_report"):
        assert reporter.report(REVIEWER, "review_failed", "invalid verdict", "inspect the review service")
        assert not reporter.report(REVIEWER, "review_failed", "invalid verdict", "inspect the review service")
    message, = caplog.messages
    assert "OSError" in message and "do not log the sink exception body" not in message
    assert "причина: review_failed" in message
    assert "деталь: invalid verdict" in message
    assert "действие: inspect the review service" in message
    assert reporter.delivery_failures == 1
