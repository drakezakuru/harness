"""Auto-lint / auto-test gate inside a worker worktree + atomic step-commit argv builder.

Never uses shell=True. Pure Python standard library only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GateStepResult:
    name: str
    argv: tuple[str, ...]
    exit_code: int

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def build_step_commit_argv(worktree: Path | str, message: str, files: Sequence[str]) -> list[tuple[str, ...]]:
    """Build safe git argv list to stage *files* and create an atomic step commit."""
    wt = str(worktree)
    clean_files = [f for f in files if f and f.strip() and not f.startswith("-")]
    if not clean_files:
        raise ValueError("atomic step commit requires at least one explicit file")
    msg = (message or "").strip()
    if not msg:
        raise ValueError("atomic step commit requires a non-empty message")
    return [
        ("git", "-C", wt, "add", "--", *clean_files),
        ("git", "-C", wt, "commit", "-m", msg),
    ]


def evaluate_worktree_gate(results: Sequence[GateStepResult]) -> tuple[bool, str | None]:
    """Return `(passed, failed_step_name)` for auto-lint/auto-test checks before Reviewer."""
    for step in results:
        if not step.ok:
            return (False, step.name)
    return (True, None)


__all__ = ["GateStepResult", "build_step_commit_argv", "evaluate_worktree_gate"]
