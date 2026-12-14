"""Classify git argv as read-only or mutating and block mutations while another
worker's step is active in the same directory."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .file_claims import FileClaimStore

MUTATING_SUBCOMMANDS = frozenset(
    {"add", "apply", "rm", "mv", "update-index", "update-ref", "commit", "stash", "restore",
     "checkout", "switch", "reset", "rebase", "merge", "cherry-pick", "clean", "revert"}
)
_STASH_READONLY = frozenset({"list", "show"})
_GLOBAL_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix"})


@dataclass(frozen=True, slots=True)
class GitCommand:
    subcommand: str | None
    args: tuple[str, ...]
    directory: str | None  # directory implied by -C options, relative to cwd


@dataclass(frozen=True, slots=True)
class GuardDecision:
    allowed: bool
    reason: str = ""
    blocked_by: str | None = None


def parse_git_argv(argv: Sequence[str]) -> GitCommand:
    """Parse ``argv`` (with or without a leading ``git``) skipping global options."""
    items = list(argv)
    if items and os.path.basename(items[0]) == "git":
        items = items[1:]
    i = 0
    cdir: str | None = None
    while i < len(items):
        a = items[i]
        if a == "-C" and i + 1 < len(items):
            cdir = items[i + 1] if cdir is None else os.path.join(cdir, items[i + 1])
            i += 2
        elif a in _GLOBAL_WITH_VALUE and i + 1 < len(items):
            i += 2
        elif a.startswith("-"):
            i += 1  # --no-pager, --git-dir=..., -p, etc.
        else:
            return GitCommand(a.lower(), tuple(items[i + 1 :]), cdir)
    return GitCommand(None, (), cdir)


def is_mutating(argv: Sequence[str]) -> bool:
    cmd = parse_git_argv(argv)
    sub = cmd.subcommand
    if sub is None or sub not in MUTATING_SUBCOMMANDS:
        return False
    if sub == "stash":
        first = next((a for a in cmd.args if not a.startswith("-")), None)
        return first not in _STASH_READONLY
    if sub == "clean":
        return not any(a in ("-n", "--dry-run") or (a.startswith("-") and not a.startswith("--") and "n" in a) for a in cmd.args)
    return True


def check_git_command(
    store: FileClaimStore,
    argv: Sequence[str],
    cwd: str | Path,
    worker_id: str,
) -> GuardDecision:
    """Hard-block mutating git when another worker has an active step in the directory."""
    if not is_mutating(argv):
        return GuardDecision(True)
    cmd = parse_git_argv(argv)
    target = Path(cwd) / cmd.directory if cmd.directory else Path(cwd)
    others = store.other_steps_in(target, worker_id)
    if not others:
        return GuardDecision(True)
    o = others[0]
    return GuardDecision(
        False,
        f"git {cmd.subcommand} blocked: worker {o.worker_id} (tab {o.tab_id}) has an active step in {o.directory}",
        o.worker_id,
    )
