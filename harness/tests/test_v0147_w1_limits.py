"""Targeted tests for v0.1.4.7 W1: configurable subagent/loop limits and todo.updated."""

from __future__ import annotations

import pytest

from sqwidix.children import ChildManager, ChildReport
from sqwidix.config import ConfigError, parse
from sqwidix.cycle_protocol import EVENT_SPECIFIC_FIELDS, validate_event
from sqwidix.limits import (
    Limits,
    child_limits,
    effective_no_progress_steps,
    effective_repeated_actions,
)
from sqwidix.port import ToolError


def _dummy_runner(child_id, role, goal, depth, rights, **kwargs):
    return ChildReport(child_id=child_id, role=role, summary="ok", stop_reason="finish", partial=False)


def test_subagents_config_parsed_and_validated():
    cfg = parse({"subagents": {"max_parallel": 8, "max_spawns_per_call": 12, "max_live": 40}})
    assert cfg.subagents.max_parallel == 8
    assert cfg.subagents.max_spawns_per_call == 12
    assert cfg.subagents.max_live == 40

    with pytest.raises(ConfigError, match="max_parallel"):
        parse({"subagents": {"max_parallel": 0}})
    with pytest.raises(ConfigError, match="max_spawns_per_call"):
        parse({"subagents": {"max_spawns_per_call": 100}})
    with pytest.raises(ConfigError, match="max_live"):
        parse({"subagents": {"max_live": True}})


def test_child_manager_respects_custom_caps_and_mentions_config():
    mgr = ChildManager(
        _dummy_runner,
        Limits(max_depth=1),
        depth=0,
        parent_rights=frozenset({"read", "spawn", "wait_children"}),
        max_parallel=2,
        max_spawns_per_call=2,
        max_live=2,
    )
    mgr.spawn("researcher", "a")
    mgr.spawn("researcher", "b")
    with pytest.raises(ToolError, match=r"\[subagents\]\.max_spawns_per_call"):
        mgr.spawn("researcher", "c")

    deep = ChildManager(
        _dummy_runner,
        Limits(max_depth=1),
        depth=1,
        parent_rights=frozenset({"read", "spawn", "wait_children"}),
    )
    with pytest.raises(ToolError, match=r"\[limits\]\.max_depth"):
        deep.spawn("researcher", "nested")


def test_no_progress_and_repeated_actions_read_only_overrides():
    lim = Limits(no_progress_steps=6, repeated_actions=3)
    assert effective_no_progress_steps(lim, "build") == 6
    assert effective_no_progress_steps(lim, "plan") == 16
    assert effective_repeated_actions(lim, read_only=False) == 3
    assert effective_repeated_actions(lim, read_only=True) == 3

    cfg = parse({
        "limits": {
            "no_progress_steps": 6,
            "no_progress_read_only_steps": 25,
            "repeated_actions": 3,
            "repeated_actions_read_only": 7,
        }
    })
    assert effective_no_progress_steps(cfg.limits, "plan") == 25
    assert effective_no_progress_steps(cfg.limits, "build") == 6
    assert effective_repeated_actions(cfg.limits, read_only=True) == 7
    assert effective_repeated_actions(cfg.limits, read_only=False) == 3

    merged = child_limits(cfg.limits, Limits(no_progress_read_only_steps=12, repeated_actions_read_only=5))
    assert merged.no_progress_read_only_steps == 12
    assert merged.repeated_actions_read_only == 5


def test_todo_updated_protocol_event_allowed():
    assert "todo.updated" in EVENT_SPECIFIC_FIELDS
    ev = {
        "v": 1,
        "event": "todo.updated",
        "event_id": "evt-todo-1",
        "seq": 1,
        "cycle": "cyc-1",
        "session": "sess-1",
        "agent": "root",
        "ts": "2026-12-19T14:00:00Z",
        "items": [{"content": "Check limits", "status": "completed", "priority": "high"}],
        "counts": {"pending": 0, "in_progress": 0, "completed": 1},
    }
    validate_event(ev)
