"""W049-06 / W049-07 reliability tests: JSONL diagnostics and subagent slot cleanup."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sqwidix.children import ChildManager, ChildReport
from sqwidix.limits import Budget, Limits
from sqwidix.port import ToolError
from sqwidix.session import diagnose_session_journals, read_jsonl_diagnostics


def test_read_jsonl_diagnostics_skips_corrupt_and_torn_lines(tmp_path: Path) -> None:
    journal = tmp_path / "session.jsonl"
    journal.write_text(
        json.dumps({"kind": "step", "n": 1}) + "\n"
        + "{torn json\n"
        + json.dumps(["not-a-dict"]) + "\n"
        + "\n"
        + json.dumps({"kind": "step", "n": 2}) + "\n",
        encoding="utf-8",
    )
    rows, bad = read_jsonl_diagnostics(journal)
    assert [r["n"] for r in rows] == [1, 2]
    assert bad == 2

    report = diagnose_session_journals(tmp_path)
    assert report == {"session.jsonl": 2}


def test_read_jsonl_diagnostics_missing_file(tmp_path: Path) -> None:
    rows, bad = read_jsonl_diagnostics(tmp_path / "missing.jsonl")
    assert rows == []
    assert bad == 0
    assert diagnose_session_journals(tmp_path) == {}


def test_children_releases_live_slots_when_cycles_exhausted() -> None:
    budget = Budget()
    assert budget.reserve_cycle(1)
    limits = Limits(cycles=1, max_children=4, max_depth=2)
    called: list[str] = []

    def runner(cid: str, role: str, goal: str, depth: int, rights: frozenset[str], **kw) -> ChildReport:
        called.append(cid)
        return ChildReport(cid, role, "ok", False, "finish")

    children = ChildManager(
        runner, limits, depth=0, parent_rights=frozenset({"read", "spawn", "wait_children"}),
        budget=budget,
    )
    children.spawn("finder", "inspect")
    cid = "root.1"
    assert cid in children._live
    with pytest.raises(ToolError, match="cycles_exhausted"):
        children.wait_child(cid)
    assert cid not in children._live
    assert called == []
    status = children.child_status(cid)
    assert status["state"] == "partial"
    assert status["stop_reason"] == "cycles_exhausted"


def test_children_releases_live_slots_on_runner_exception() -> None:
    limits = Limits(cycles=3, max_children=4, max_depth=2)

    def boom_runner(cid: str, role: str, goal: str, depth: int, rights: frozenset[str], **kw) -> ChildReport:
        raise RuntimeError("boom")

    children = ChildManager(
        boom_runner, limits, depth=0, parent_rights=frozenset({"read", "spawn", "wait_children"}),
    )
    children.spawn("finder", "inspect")
    cid = "root.1"
    children.wait_children()
    assert cid not in children._live
    status = children.child_status(cid)
    assert status["state"] == "partial"
    assert status["stop_reason"] == "crash"
