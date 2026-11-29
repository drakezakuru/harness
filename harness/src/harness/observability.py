"""Read-only projections of one already-authorized session's existing JSONL records.

No file/network access, auth decisions or new wire contract. `started` records execution
history, not a live worker heartbeat. Callers must not mix sessions or expose raw logs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any


def agent_events(records: Iterable[Mapping[str, Any]], agent_id: str) -> list[dict[str, Any]]:
    """Select exactly one agent (not its descendants), preserving journal order."""
    return [deepcopy(dict(record)) for record in records if record.get("agent") == agent_id]


def agent_summaries(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One summary per observed agent, in first-seen order; legacy metadata is unknown.

    A start after a report (resume) resets terminal details. No start event means we
    cannot infer role/parent/depth from an ID or claim that an old agent is running.
    """
    agents: dict[str, dict[str, Any]] = {}
    for record in records:
        agent_id = record.get("agent")
        if not isinstance(agent_id, str) or not agent_id:
            continue
        view = agents.setdefault(agent_id, {
            "agent": agent_id, "parent": None, "role": None, "depth": None,
            "goal": None, "phase": "unknown", "steps": 0,
            "partial": None, "stop_reason": None, "summary": None,
        })
        if record.get("kind") == "agent_started":
            for key in ("parent", "role", "depth", "goal"):
                view[key] = deepcopy(record.get(key))
            view.update(phase="started", partial=None, stop_reason=None, summary=None)
        step = record.get("step", record.get("steps"))
        if isinstance(step, int) and not isinstance(step, bool) and step >= 0:
            view["steps"] = max(view["steps"], step)
        if record.get("kind") == "report":
            view.update(phase="reported", partial=record.get("partial"),
                        stop_reason=record.get("stop_reason"), summary=record.get("summary"))
    return deepcopy(list(agents.values()))
