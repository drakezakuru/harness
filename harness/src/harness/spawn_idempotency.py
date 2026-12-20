"""Idempotent `(parent_id, spawn_key)` registry and cancel-tree propagation.

Retries never create duplicate subagent workers, and cancelling a parent deterministically
cancels all living descendants. Pure Python standard library only.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass
class SpawnNode:
    child_id: str
    parent_id: str
    spawn_key: str
    cancelled: bool = False
    children: list[str] = field(default_factory=list)


class SpawnRegistry:
    """Thread-safe idempotent spawn table with recursive cancel-tree support."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_key: dict[tuple[str, str], str] = {}
        self._nodes: dict[str, SpawnNode] = {}

    def claim(self, parent_id: str, spawn_key: str, proposed_child_id: str) -> tuple[str, bool]:
        """Register `(parent_id, spawn_key)` -> `proposed_child_id`.

        Returns `(child_id, created)`. If the key was already claimed under `parent_id`,
        returns the existing `child_id` and `created=False`.
        """
        if not parent_id or not spawn_key or not proposed_child_id:
            raise ValueError("parent_id, spawn_key, and proposed_child_id must be non-empty")
        composite = (parent_id, spawn_key)
        with self._lock:
            existing = self._by_key.get(composite)
            if existing is not None:
                return existing, False
            self._by_key[composite] = proposed_child_id
            node = SpawnNode(child_id=proposed_child_id, parent_id=parent_id, spawn_key=spawn_key)
            self._nodes[proposed_child_id] = node
            parent = self._nodes.get(parent_id)
            if parent is not None and proposed_child_id not in parent.children:
                parent.children.append(proposed_child_id)
            return proposed_child_id, True

    def cancel_tree(self, root_id: str) -> list[str]:
        """Cancel *root_id* and all descendants; return list of newly cancelled IDs."""
        cancelled: list[str] = []
        with self._lock:
            stack = [root_id]
            seen: set[str] = set()
            while stack:
                cid = stack.pop()
                if cid in seen:
                    continue
                seen.add(cid)
                node = self._nodes.get(cid)
                if node is not None:
                    if not node.cancelled:
                        node.cancelled = True
                        cancelled.append(cid)
                    stack.extend(node.children)
                else:
                    # Also cancel direct children registered with parent_id == cid even if root wasn't a node
                    for child in self._nodes.values():
                        if child.parent_id == cid and child.child_id not in seen:
                            stack.append(child.child_id)
        return cancelled

    def is_cancelled(self, child_id: str) -> bool:
        with self._lock:
            node = self._nodes.get(child_id)
            return node.cancelled if node is not None else False


__all__ = ["SpawnNode", "SpawnRegistry"]
