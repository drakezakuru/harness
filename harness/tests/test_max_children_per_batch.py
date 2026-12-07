"""Tests for per-batch `max_children` enforcement in `ChildManager`."""

from __future__ import annotations

import pytest

from sqwidix.children import ChildManager, ChildReport, ROLES
from sqwidix.limits import Limits
from sqwidix.port import ToolError


def test_max_children_enforced_per_batch_and_allows_subsequent_batch() -> None:
    ran: list[str] = []

    def runner(cid, role, goal, depth, rights, *, limits=None):
        ran.append(cid)
        return ChildReport(cid, role, f"ok {goal}", False, "finish")

    mgr = ChildManager(runner, Limits(max_children=2), depth=0, parent_rights=ROLES["lead"])
    mgr.spawn("researcher", "a")
    mgr.spawn("researcher", "b")
    with pytest.raises(ToolError, match="не более 2"):
        mgr.spawn("researcher", "c")

    out1 = mgr.wait_children()
    assert "root.1" in out1 and "root.2" in out1

    # Next batch is permitted because max_children is per batch, not lifetime.
    mgr.spawn("researcher", "d")
    mgr.spawn("researcher", "e")
    out2 = mgr.wait_children()
    assert "root.3" in out2 and "root.4" in out2
    assert ran == ["root.1", "root.2", "root.3", "root.4"]
