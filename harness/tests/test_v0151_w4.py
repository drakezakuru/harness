"""Tests for Sqwidix v0.1.5.1 W4 swarm core contracts, DAG scheduler, mailboxes, Arena, and stacked diffs."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from sqwidix.arena_race import ArenaCandidate, evaluate_arena_race, plan_session_fork
from sqwidix.midflight_steer import MidFlightSteerQueue
from sqwidix.mission_contract import FailingTestFirstContract, MissionContract
from sqwidix.peer_mailbox import MailboxAccessError, PeerMailbox
from sqwidix.stacked_diffs import DiffStackEntry, InlineDiffComment, StackedDiffs, deliver_inline_comment
from sqwidix.wave_scheduler import CyclicDependencyError, DagLockRegistry, DagTask, schedule_waves


def test_mission_contract_and_failing_test_first(tmp_path: Path) -> None:
    contract = MissionContract(
        title="Swarm v0.1.5.1",
        objective="Close carried-over tail and harden swarm",
        acceptance_criteria=("All gates green", "Zero secret leaks"),
        validation_commands=("pytest -q",),
    )
    mp, vp = contract.write(tmp_path)
    assert mp.exists() and vp.exists()
    assert stat.S_IMODE(os.stat(mp).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(vp).st_mode) == 0o600
    assert "A20" in vp.read_text(encoding="utf-8")

    bug = FailingTestFirstContract("BUG-1", "pytest -k bug1")
    with pytest.raises(RuntimeError):
        bug.mark_fix_applied()
    with pytest.raises(ValueError):
        bug.record_repro(0)
    bug.record_repro(1)
    bug.mark_fix_applied()
    assert bug.record_verify(0) is True


def test_wave_scheduler_and_dag_lock_and_claim() -> None:
    tasks = [
        DagTask("a"),
        DagTask("b", depends_on=("a",)),
        DagTask("c", depends_on=("a",)),
        DagTask("d", depends_on=("b", "c")),
    ]
    assert schedule_waves(tasks) == [["a"], ["b", "c"], ["d"]]

    with pytest.raises(CyclicDependencyError):
        schedule_waves([DagTask("x", depends_on=("y",)), DagTask("y", depends_on=("x",))])

    reg = DagLockRegistry(tasks)
    assert reg.claim("b", "w1") is False  # dependency not completed
    assert reg.claim("a", "w1") is True
    assert reg.claim("a", "w2") is False  # already claimed
    assert reg.release("a", "w2", completed=True) is False  # wrong owner
    assert reg.release("a", "w1", completed=True) is True
    assert reg.claim("b", "w2") is True


def test_peer_mailbox_isolation_and_0600(tmp_path: Path) -> None:
    mb = PeerMailbox(tmp_path, "task-1", ["w1", "w2"])
    mb.send("w1", "w2", "ready for review")
    msgs = mb.read("w2")
    assert len(msgs) == 1 and msgs[0]["body"] == "ready for review"
    inbox_file = mb.inbox_dir / "w2.jsonl"
    assert stat.S_IMODE(os.stat(inbox_file).st_mode) == 0o600

    with pytest.raises(MailboxAccessError):
        mb.send("outsider", "w2", "spoof")
    with pytest.raises(MailboxAccessError):
        mb.read("outsider")


def test_session_fork_and_arena_race_a20(tmp_path: Path) -> None:
    fork = plan_session_fork("sess-1", "deadbeef", tmp_path)
    assert fork.parent_session_id == "sess-1"
    assert fork.fork_id.startswith("fork-")

    a = ArenaCandidate("cand-a", "/wt/a", tests_passed=True, failed_checks=0, diff_lines=40, elapsed_s=12.0)
    b = ArenaCandidate("cand-b", "/wt/b", tests_passed=False, failed_checks=1, diff_lines=10, elapsed_s=5.0)
    v1 = evaluate_arena_race(a, b)
    assert v1.winner_id == "cand-a" and v1.reason == "passed_tests"

    c = ArenaCandidate("cand-c", "/wt/c", tests_passed=True, failed_checks=0, diff_lines=20, elapsed_s=15.0)
    v2 = evaluate_arena_race(a, c)
    assert v2.winner_id == "cand-c" and v2.reason == "smaller_diff"


def test_stacked_diffs_and_inline_comment_steering() -> None:
    stack = StackedDiffs()
    stack.push(DiffStackEntry("feat/base", "main", "Base", "aaa111", ("a.py",)))
    stack.push(DiffStackEntry("feat/child", "feat/base", "Child", "bbb222", ("b.py",)))
    assert len(stack.children_of("feat/base")) == 1

    queue = MidFlightSteerQueue()
    comment = InlineDiffComment("a.py", 42, "Handle empty input")
    deliver_inline_comment(queue, "w1", comment)
    notes = queue.drain("w1")
    assert len(notes) == 1 and "a.py:42" in notes[0].instruction and "Handle empty input" in notes[0].instruction
