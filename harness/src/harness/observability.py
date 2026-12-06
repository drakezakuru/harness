"""Read-only projections of one already-authorized session's existing JSONL records.

No file/network access, auth decisions or new wire contract. `started` records execution
history, not a live worker heartbeat. Callers must not mix sessions or expose raw logs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from enum import Enum
from typing import Any

from .safety import redact


class ProgressPhase(str, Enum):
    """Единые 5 состояний жизненного цикла задачи для CLI и TUI (V7-R4)."""

    QUESTION = "question"
    CHILD_RUNNING = "child_running"
    WAITING_MODEL = "waiting_model"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


_PHASE_TAG: dict[ProgressPhase, str] = {
    ProgressPhase.QUESTION: "[вопрос]",
    ProgressPhase.CHILD_RUNNING: "[дочерний агент]",
    ProgressPhase.WAITING_MODEL: "[ожидание модели]",
    ProgressPhase.CANCELLED: "[отменено]",
    ProgressPhase.COMPLETED: "[завершено]",
}


def format_progress(
    phase: ProgressPhase | str,
    *,
    step: int | None = None,
    label: str = "",
    detail: str = "",
    reason: str = "",
    next_action: str = "",
    session_id: str = "",
    report_path: str = "",
    links: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Сформировать единое событие прогресса с обязательным редактированием секретов."""
    resolved = phase if isinstance(phase, ProgressPhase) else ProgressPhase(str(phase))
    payload: dict[str, Any] = {
        "type": "progress",
        "phase": resolved.value,
        "label": redact(label) if label else "",
    }
    if step is not None:
        payload["step"] = int(step)
    if detail:
        payload["detail"] = redact(detail)
    if reason:
        payload["reason"] = redact(reason)
    if next_action:
        payload["next_action"] = redact(next_action)
    if session_id:
        payload["session_id"] = redact(session_id)
    if report_path:
        payload["report_path"] = redact(report_path)
    if links:
        clean_links = {str(k): redact(str(v)) for k, v in links.items() if k and v}
        if clean_links:
            payload["links"] = clean_links
    return payload


def render_progress_line(
    event_or_phase: Mapping[str, Any] | ProgressPhase | str,
    **kwargs: Any,
) -> str:
    """Отрендерить единую человекочитаемую строку для любого из 5 состояний."""
    if isinstance(event_or_phase, Mapping):
        data = format_progress(
            event_or_phase.get("phase", ""),
            step=event_or_phase.get("step"),
            label=str(event_or_phase.get("label") or ""),
            detail=str(event_or_phase.get("detail") or ""),
            reason=str(event_or_phase.get("reason") or ""),
            next_action=str(event_or_phase.get("next_action") or ""),
            session_id=str(event_or_phase.get("session_id") or ""),
            report_path=str(event_or_phase.get("report_path") or ""),
            links=event_or_phase.get("links") if isinstance(event_or_phase.get("links"), Mapping) else None,
        )
    else:
        data = format_progress(event_or_phase, **kwargs)

    phase = ProgressPhase(data["phase"])
    tag = _PHASE_TAG[phase]
    step = data.get("step")
    label = data.get("label") or ""
    detail = data.get("detail") or ""

    head_parts = [tag]
    if step is not None and label:
        head_parts.append(f"шаг {step}: {label}")
    elif step is not None:
        head_parts.append(f"шаг {step}")
    elif label:
        head_parts.append(label)
    if detail and detail != label:
        head_parts.append(detail)

    meta: list[str] = []
    if data.get("reason"):
        meta.append(f"причина: {data['reason']}")
    if data.get("session_id"):
        meta.append(f"сессия: {data['session_id']}")
    if data.get("report_path"):
        meta.append(f"отчёт: {data['report_path']}")
    raw_links = data.get("links")
    if isinstance(raw_links, Mapping):
        for name, target in raw_links.items():
            meta.append(f"{name}: {target}")
    if data.get("next_action"):
        meta.append(f"далее: {data['next_action']}")

    head = " ".join(head_parts)
    if not meta:
        return head
    return f"{head} | " + " | ".join(meta)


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
