import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeModel, act, make_config, make_deps

from sqwidix.breakage_report import REVIEWER, WATCHDOG, BreakageReporter
from sqwidix.jev import Verdict
from sqwidix.loop import run_task


@pytest.mark.parametrize("operation", ["ask", "scheduled", "dangerous"])
@pytest.mark.parametrize("failure", ["none", "exception"])
def test_jev_failure_has_actionable_report(tmp_path, operation, failure):
    # Мост включён явно: с 0.1.4.0 JEV по умолчанию off (решение владельца 2026-12-11).
    cfg = make_config(tmp_path, jev={"mode": "on"})
    class Unavailable:
        def classify(self, _request):
            if failure == "exception":
                raise OSError("transport disconnected")

    # Owner confirmation lets an in-workspace script reach the mandatory JEV check.
    # The scheduled check of an ordinary write does not need confirmation in ultra.
    path = "maintenance.sh" if operation == "dangerous" else "ordinary.txt"
    content = "# sudo is a placeholder in this fixture\n" if operation == "dangerous" else "written"
    request = (act("jev_ask", question="allowed?") if operation == "ask"
               else act("write", path=path, content=content))
    confirmations = []

    def confirm(label, reason):
        confirmations.append((label, reason))
        return True

    deps, _ = make_deps(FakeModel([request, act("finish", summary="done")]),
                        bridge=Unavailable(), confirm=confirm)
    observed = []
    deps.observer = lambda *event: observed.append(event)
    if operation == "scheduled":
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
    assert (workspace / path).exists() == (operation == "scheduled")
    if operation == "dangerous":
        assert confirmations == [(f'write "{path}"', "опасная команда в исполняемом файле")]
        assert "обязательная проверка, действие заблокировано" in row["detail"]
        assert any(step.get("action") == "write" and step.get("note") == "JEV: блок (недоступен)"
                   for step in rows)
    else:
        assert confirmations == []


def test_unconfirmed_outside_write_stops_before_jev(cfg):
    class Bridge:
        def classify(self, _request):
            pytest.fail("JEV must not see a write rejected by the owner guard")

    deps, _ = make_deps(FakeModel([
        act("write", path="../outside.txt", content="not written"),
        act("finish", summary="done"),
    ]), bridge=Bridge())
    cfg = replace(cfg, jev=replace(cfg.jev, every_n_steps=1))
    result = run_task(cfg, deps, "check guard priority", "guard-first")
    assert result.stop_reason == "finish"
    rows = [json.loads(line) for line in (Path(cfg.session.dir) / "guard-first" / "session.jsonl").read_text().splitlines()]
    assert any(row.get("action") == "write" and row.get("note") == "отказ владельца (запись вне рабочей папки)"
               for row in rows)
    assert not any(row.get("kind") == "breakage_report" for row in rows)
    assert not (Path(cfg.workspace.root).parent / "outside.txt").exists()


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
