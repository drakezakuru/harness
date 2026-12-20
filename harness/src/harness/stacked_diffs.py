"""Stacked diffs tracker and inline diff comment delivery via `midflight_steer`.

Pure Python standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass

from .midflight_steer import MidFlightSteerQueue, SteeringNote


@dataclass(frozen=True)
class DiffStackEntry:
    branch: str
    parent_branch: str
    title: str
    commit_sha: str
    files_changed: tuple[str, ...] = ()


class StackedDiffs:
    """Maintains an ordered stack of dependent review branches."""

    def __init__(self) -> None:
        self._entries: list[DiffStackEntry] = []

    def push(self, entry: DiffStackEntry) -> None:
        if any(e.branch == entry.branch for e in self._entries):
            raise ValueError(f"branch {entry.branch!r} is already in stack")
        self._entries.append(entry)

    def list_stack(self) -> list[DiffStackEntry]:
        return list(self._entries)

    def children_of(self, parent_branch: str) -> list[DiffStackEntry]:
        return [e for e in self._entries if e.parent_branch == parent_branch]


@dataclass(frozen=True)
class InlineDiffComment:
    path: str
    line: int
    body: str
    author: str = "owner"


def deliver_inline_comment(
    queue: MidFlightSteerQueue,
    worker_id: str,
    comment: InlineDiffComment,
) -> SteeringNote:
    """Route an inline diff comment straight to a running worker via `midflight_steer`."""
    instruction = f"[inline-diff {comment.path}:{comment.line} from {comment.author}] {comment.body}"
    return queue.push(worker_id, instruction, stop_early=False)


__all__ = ["DiffStackEntry", "InlineDiffComment", "StackedDiffs", "deliver_inline_comment"]
