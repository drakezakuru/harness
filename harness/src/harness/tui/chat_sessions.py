"""Read local session journals and render them for the terminal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import format_agent_tree, format_step_line
from ..observability import agent_summaries
from ..safety import redact
from ..session import SESSION_ID, SessionError


def read_session_records_with_skips(base_dir: Path, session_id: str) -> tuple[list[dict[str, Any]], int]:
    """Read session.jsonl line-by-line, skipping corrupt/truncated/non-dict lines."""
    if not SESSION_ID.match(session_id):
        raise SessionError(f"недопустимое имя сессии: {session_id!r}")
    path = Path(base_dir) / session_id / "session.jsonl"
    if not path.is_file():
        raise SessionError(f"сессия {session_id} не найдена")
    records: list[dict[str, Any]] = []
    skipped = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(obj, dict):
            skipped += 1
            continue
        records.append(obj)
    return records, skipped


def read_session_records(base_dir: Path, session_id: str) -> list[dict[str, Any]]:
    records, _ = read_session_records_with_skips(base_dir, session_id)
    return records


def list_sessions(base_dir: Path) -> list[dict[str, Any]]:
    base = Path(base_dir)
    if not base.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or not SESSION_ID.match(entry.name):
            continue
        jsonl = entry / "session.jsonl"
        if not jsonl.is_file():
            continue
        records = read_session_records(base, entry.name)
        summaries = agent_summaries(records)
        root_view = next((s for s in summaries if s["agent"] == "root"), summaries[0] if summaries else None)
        reports = [r for r in records if r.get("kind") == "report" and r.get("agent") == "root"]
        last_report = reports[-1] if reports else {}
        items.append(
            {
                "session_id": entry.name,
                "goal": (root_view or {}).get("goal") or next((r.get("task") for r in records if r.get("kind") == "start"), ""),
                "phase": (root_view or {}).get("phase", "unknown"),
                "steps": (root_view or {}).get("steps", 0),
                "agents_count": len(summaries),
                "usd": float(last_report.get("usd", 0.0)),
                "stop_reason": last_report.get("stop_reason"),
                "partial": last_report.get("partial"),
            }
        )
    return items


def export_session_markdown(base_dir: Path, session_id: str) -> str:
    records, skipped = read_session_records_with_skips(base_dir, session_id)
    lines = [
        f"# Отчёт сессии `{session_id}`",
        "",
    ]
    if skipped:
        lines += [
            "## Предупреждения",
            "",
            f"- Пропущено повреждённых строк: {skipped}",
            "",
        ]
    lines += [
        "## Дерево агентов",
        "",
        "```",
        redact(format_agent_tree(records)),
        "```",
        "",
        "## Ход выполнения",
        "",
    ]
    for rec in records:
        lines.append(f"- {redact(format_step_line(rec))}")
    return redact("\n".join(lines) + "\n")
