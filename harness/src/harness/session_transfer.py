"""Compact `/handoff` context builder preserving decisions and open TODOs across sessions.

Pure Python standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class HandoffBundle:
    source_session: str
    goal: str
    decisions: tuple[str, ...]
    open_todos: tuple[dict[str, str], ...]
    modified_files: tuple[str, ...]

    def render_markdown(self) -> str:
        lines = [f"# Handoff from `{self.source_session}`", "", f"**Goal:** {self.goal}", ""]
        if self.decisions:
            lines.append("## Decisions")
            lines.extend(f"- {d}" for d in self.decisions)
            lines.append("")
        if self.open_todos:
            lines.append("## Open TODOs")
            lines.extend(f"- [{t.get('status', 'pending')}] {t.get('content', '')}" for t in self.open_todos)
            lines.append("")
        if self.modified_files:
            lines.append("## Modified Files")
            lines.extend(f"- `{p}`" for p in self.modified_files)
            lines.append("")
        return "\n".join(lines)


def build_handoff_bundle(
    *,
    source_session: str,
    goal: str,
    decisions: Sequence[str],
    todos: Sequence[Mapping[str, object]],
    modified_files: Sequence[str] = (),
) -> HandoffBundle:
    open_items = tuple(
        {"content": str(item.get("content", "")), "status": str(item.get("status", "pending"))}
        for item in todos
        if str(item.get("status", "pending")) not in ("completed", "cancelled", "done")
    )
    return HandoffBundle(
        source_session=source_session,
        goal=goal,
        decisions=tuple(decisions),
        open_todos=open_items,
        modified_files=tuple(modified_files),
    )


__all__ = ["HandoffBundle", "build_handoff_bundle"]
