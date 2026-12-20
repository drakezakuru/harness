"""Architect/Editor split and read-only Librarian subagent specification.

Pure Python standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ArchitectPlan:
    objective: str
    target_files: tuple[str, ...]
    steps: tuple[str, ...]
    constraints: tuple[str, ...] = ()

    def render_editor_prompt(self) -> str:
        lines = [f"Objective: {self.objective}", "", "Steps:"]
        lines.extend(f"{i + 1}. {s}" for i, s in enumerate(self.steps))
        if self.target_files:
            lines.append("")
            lines.append("Target files: " + ", ".join(self.target_files))
        if self.constraints:
            lines.append("")
            lines.append("Constraints: " + "; ".join(self.constraints))
        return "\n".join(lines)


LIBRARIAN_SPEC: dict[str, object] = {
    "role": "librarian",
    "read_only": True,
    "allowed_tools": ("read", "glob", "grep", "code_search"),
    "description": "Read-only repository navigation subagent for large codebases.",
}


__all__ = ["ArchitectPlan", "LIBRARIAN_SPEC"]
