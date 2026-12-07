"""Серверный путь: failed/partial ребёнок обязан стать actionable отчётом, а не тихой строкой."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FakeModel, RecordingNotifier, act, make_config, make_deps

from sqwidix.breakage_report import REVIEWER, WATCHDOG, BreakageReporter, action_for
from sqwidix.limits import Limits
from sqwidix.loop import _build, run_task
from sqwidix.server_children import (
    ChildOutcome,
    ServerChildren,
    SpawnReceipt,
    WaitResult,
)
from sqwidix.session import Session


class FakeTransport:
    def __init__(self) -> None:
        self.children: dict[str, dict] = {}

    def spawn(self, key, role, goal):
        ch = self.children.get(key)
        if ch is None:
            ch = self.children[key] = {"id": f"task-{len(self.children) + 1}", "role": role, "outcome": None}
        return SpawnReceipt(ch["id"], key, ch["role"], goal, False)

    def finish(self, key, outcome, summary, attempt=1):
        self.children[key].update(outcome=outcome, summary=summary, attempt=attempt)

    def collect(self, child_ids):
        out = []
        for cid in child_ids:
            key, ch = next((k, c) for k, c in self.children.items() if c["id"] == cid)
            out.append(ChildOutcome(cid, key, ch["role"], ch["outcome"] is not None, ch["outcome"],
                                    ch["summary"], (), f"res-{cid}", ch["attempt"]))
        return tuple(out)

    def wait(self, child_ids):
        return WaitResult(False, self.collect(child_ids))


def reporter():
    rows: list[dict] = []
    sent: list[str] = []

    def publish(text: str) -> bool:
        sent.append(text)
        return True

    r = BreakageReporter(publish, rows.append, sleep=lambda _s: None)
    return r, sent, rows


def make_children(transport, breakage, owner="root"):
    return ServerChildren(transport, Limits(), depth=0, parent_rights=frozenset({"spawn", "wait_children"}),
                          owner=owner, breakage=breakage)


def test_action_for_server_outcomes_is_actionable():
    assert "журнал" in action_for("failed")
    assert action_for("partial") != action_for("failed")
    assert "ограничения" in action_for("partial")


def test_failed_child_becomes_actionable_watchdog_report():
    transport, r, sent, rows = FakeTransport(), *reporter()
    children = make_children(transport, r)
    children.spawn("coder", "work")
    transport.finish("root.1", "failed", "модель не ответила")
    children.wait_children()

    assert len(rows) == 1 and len(sent) == 1
    rec = rows[0]
    assert rec["kind"] == "breakage_report" and rec["source"] == WATCHDOG and rec["agent"] == "root"
    assert rec["cause"] == "failed" and rec["detail"] == "модель не ответила"
    assert rec["action"] == action_for("failed") and "журнал" in rec["action"]
    assert rec["delivered"] is True and r.emitted == 1
    for line in ("причина: failed", "деталь: модель не ответила", "действие: "):
        assert line in sent[0]


def test_reviewer_failure_is_tagged_as_reviewer():
    _transport, r, _sent, rows = FakeTransport(), *reporter()
    children = make_children(_transport, r)
    children._observed["root.1"] = {"child_id": "task-1", "role": REVIEWER, "goal": "проверить"}
    children._queue.append("root.1")
    outcome = ChildOutcome("task-1", "root.1", REVIEWER, True, "failed", "ревью недоступно", (), "res-1", 1)
    children._project([outcome])
    assert len(rows) == 1 and rows[0]["source"] == REVIEWER


def test_partial_reports_but_success_and_cancel_are_quiet():
    for outcome, expected in (("partial", 1), ("completed", 0), ("cancelled", 0)):
        transport, r, _sent, rows = FakeTransport(), *reporter()
        children = make_children(transport, r)
        children.spawn("coder", "work")
        transport.finish("root.1", outcome, "итог")
        children.wait_children()
        assert (len(rows), r.emitted) == (expected, expected), outcome
        if expected:
            assert rows[0]["cause"] == outcome


def test_failed_child_reported_exactly_once_across_repeated_waits():
    transport, r, _sent, rows = FakeTransport(), *reporter()
    children = make_children(transport, r)
    children.spawn("coder", "work")
    transport.finish("root.1", "failed", "упал")
    children.wait_children()
    children.wait_children()
    children.resume_wait()
    assert len(rows) == 1 and r.emitted == 1 and r.duplicates == 0


def test_no_reporter_keeps_old_quiet_behaviour():
    transport = FakeTransport()
    children = make_children(transport, None)
    children.spawn("coder", "work")
    transport.finish("root.1", "failed", "упал")
    assert "failed" in children.wait_children()


def test_build_wires_reporter_into_server_children_and_journal(tmp_path):
    cfg = make_config(tmp_path)
    transport = FakeTransport()
    notifier = RecordingNotifier()
    deps, _lines = make_deps(FakeModel([]), notifier=notifier, children=transport)
    session = Session(cfg.session.dir, "s1").create()
    loop = _build(cfg, deps, session)
    loop._make_port()

    assert loop.children is not None and isinstance(loop.children, ServerChildren)
    assert loop.children._breakage is loop.s.breakage
    loop.children.spawn("coder", "work")
    transport.finish("root.1", "failed", "серверный ребёнок упал")
    loop.children.wait_children()

    rows = [json.loads(line) for line in (Path(session.dir) / "session.jsonl").read_text().splitlines()]
    breakages = [row for row in rows if row.get("kind") == "breakage_report"]
    assert len(breakages) == 1
    assert breakages[0]["source"] == WATCHDOG and breakages[0]["cause"] == "failed"
    assert breakages[0]["detail"] == "серверный ребёнок упал" and breakages[0]["action"]
    assert notifier.sent == []  # чат не спамим: отчёт идёт в журнал для observer панели


def test_server_mode_child_breakage_through_run_task(tmp_path):
    cfg = make_config(tmp_path)
    transport = FakeTransport()
    notifier = RecordingNotifier()

    def model(messages):
        count = sum(m["role"] == "assistant" for m in messages)
        if count == 0:
            return act("spawn", role="coder", goal="work")
        if count == 1:
            return act("wait_children")
        return act("finish", summary="done")

    deps, _lines = make_deps(FakeModel(model), notifier=notifier, children=transport)

    def first_wait(child_ids):
        transport.finish("root.1", "failed", "SERVEr FAIL")
        return WaitResult(False, transport.collect(child_ids))

    transport.wait = first_wait
    report = run_task(cfg, deps, "parent", "s1")
    assert report.exit_code == 0
    rows = [json.loads(line) for line in (Path(cfg.session.dir) / "s1" / "session.jsonl").read_text().splitlines()]
    breakages = [row for row in rows if row.get("kind") == "breakage_report"]
    assert len(breakages) == 1 and breakages[0]["cause"] == "failed"
    assert breakages[0]["detail"] == "SERVEr FAIL" and breakages[0]["action"]
