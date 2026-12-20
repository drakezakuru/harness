"""Synchronous Adversary Mode and Idle-time task queue / Recipes.

Pure Python standard library only.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class AdversaryFinding:
    check: str
    severity: str  # "blocker" | "warning"
    detail: str


def run_adversary_check(diff_text: str, *, tests_exit_code: int) -> list[AdversaryFinding]:
    """Lightweight synchronous adversary checks guarding against regressions or skipped tests."""
    findings: list[AdversaryFinding] = []
    if tests_exit_code != 0:
        findings.append(AdversaryFinding("tests", "blocker", f"exit_code={tests_exit_code}"))
    if "@pytest.mark.skip" in diff_text or "it.skip(" in diff_text:
        findings.append(AdversaryFinding("skipped_tests", "warning", "diff introduces skipped test"))
    if "TODO: fix" in diff_text:
        findings.append(AdversaryFinding("unresolved_todo", "warning", "diff adds unresolved TODO"))
    return findings


@dataclass(frozen=True)
class IdleTaskItem:
    task_id: str
    recipe: str
    goal: str
    tags: tuple[str, ...] = field(default_factory=tuple)


class IdleTaskQueue:
    """FIFO queue for deferred idle-time maintenance and recipes."""

    def __init__(self) -> None:
        self._items: deque[IdleTaskItem] = deque()

    def enqueue(self, item: IdleTaskItem) -> None:
        self._items.append(item)

    def dequeue(self) -> IdleTaskItem | None:
        return self._items.popleft() if self._items else None

    def __len__(self) -> int:
        return len(self._items)


__all__ = ["AdversaryFinding", "IdleTaskItem", "IdleTaskQueue", "run_adversary_check"]
