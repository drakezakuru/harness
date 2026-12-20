"""Session forking metadata (CoW + worktree) and 2-candidate Arena worktree race (A20).

Pure Python standard library only. Compares candidates strictly by test results
and diff cleanliness — never by token or USD budgets (A20).
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SessionFork:
    fork_id: str
    parent_session_id: str
    base_sha: str
    worktree_path: str
    created_ts: float


def plan_session_fork(parent_session_id: str, base_sha: str, worktree_root: Path | str) -> SessionFork:
    """Create deterministic metadata for a CoW worktree session fork."""
    fork_id = f"fork-{uuid.uuid4().hex[:10]}"
    return SessionFork(
        fork_id=fork_id,
        parent_session_id=parent_session_id,
        base_sha=base_sha,
        worktree_path=str(Path(worktree_root) / fork_id),
        created_ts=time.time(),
    )


@dataclass(frozen=True)
class ArenaCandidate:
    candidate_id: str
    worktree_path: str
    tests_passed: bool
    failed_checks: int
    diff_lines: int
    elapsed_s: float


@dataclass(frozen=True)
class ArenaVerdict:
    winner_id: str | None
    loser_id: str | None
    reason: str


def evaluate_arena_race(a: ArenaCandidate, b: ArenaCandidate) -> ArenaVerdict:
    """Compare two Arena candidates strictly by correctness, minimal diff, and wall time (A20)."""
    if a.tests_passed and not b.tests_passed:
        return ArenaVerdict(a.candidate_id, b.candidate_id, "passed_tests")
    if b.tests_passed and not a.tests_passed:
        return ArenaVerdict(b.candidate_id, a.candidate_id, "passed_tests")
    if not a.tests_passed and not b.tests_passed:
        if a.failed_checks != b.failed_checks:
            winner, loser = (a, b) if a.failed_checks < b.failed_checks else (b, a)
            return ArenaVerdict(winner.candidate_id, loser.candidate_id, "fewer_failed_checks")
        return ArenaVerdict(None, None, "both_failed_equally")

    if a.diff_lines != b.diff_lines:
        winner, loser = (a, b) if a.diff_lines < b.diff_lines else (b, a)
        return ArenaVerdict(winner.candidate_id, loser.candidate_id, "smaller_diff")
    winner, loser = (a, b) if a.elapsed_s <= b.elapsed_s else (b, a)
    return ArenaVerdict(winner.candidate_id, loser.candidate_id, "faster_elapsed")


__all__ = ["ArenaCandidate", "ArenaVerdict", "SessionFork", "evaluate_arena_race", "plan_session_fork"]
