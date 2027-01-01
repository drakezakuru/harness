"""Read local session journals and render them for the terminal."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import format_agent_tree, format_step_line
from ..observability import agent_summaries
from ..safety import redact
from ..session import SESSION_ID, read_session_lifecycle
from ..session_export_guard import (
    SourceChangedDuringRead,
    read_session_journal,
    read_session_journal_legacy,
)


def read_session_records_with_skips(base_dir: Path, session_id: str) -> tuple[list[dict[str, Any]], int]:
    """Read session.jsonl line-by-line, skipping corrupt/truncated/non-dict lines.

    Physical boundaries are raw LF bytes (not ``str.splitlines``), so literal
    U+2028/U+2029 inside a JSON string remain part of the valid row.  This legacy
    helper keeps its historical permissive owner/mode handling for existing callers,
    but refuses symlink/FIFO/non-regular paths without following them; export/review
    use :func:`read_session_journal` for strict private no-follow reads.
    """
    parsed = read_session_journal_legacy(base_dir, session_id)
    return parsed.records, parsed.skipped_lines


def read_session_records(base_dir: Path, session_id: str) -> list[dict[str, Any]]:
    records, _ = read_session_records_with_skips(base_dir, session_id)
    return records


def list_sessions(base_dir: Path) -> list[dict[str, Any]]:
    base = Path(base_dir)
    if not base.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir() or not SESSION_ID.fullmatch(entry.name):
            continue
        jsonl = entry / "session.jsonl"
        if jsonl.is_symlink() or not jsonl.is_file():
            continue
        records = read_session_records(base, entry.name)
        summaries = agent_summaries(records)
        root_view = next((s for s in summaries if s["agent"] == "root"), summaries[0] if summaries else None)
        reports = [r for r in records if r.get("kind") == "report" and r.get("agent") == "root"]
        last_report = reports[-1] if reports else {}
        items.append(
            {
                "session_id": entry.name,
                "archived": read_session_lifecycle(entry)["archived"],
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


def render_session_markdown(session_id: str, records: list[dict[str, Any]], skipped: int) -> str:
    """Render the existing Markdown report shape with whole-artifact redaction."""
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


def export_session_markdown(base_dir: Path, session_id: str) -> str:
    journal = read_session_journal(base_dir, session_id)
    if journal.changed_during_read:
        raise SourceChangedDuringRead()
    return render_session_markdown(session_id, journal.records, journal.skipped_lines)
