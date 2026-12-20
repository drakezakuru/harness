"""Mission Contract (`mission.md` + `validation-contract.md`) and failing-test-first bug contract.

Pure Python standard library only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _write_0600(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class MissionContract:
    """Immutable mission specification shared by swarm workers."""

    title: str
    objective: str
    acceptance_criteria: tuple[str, ...]
    non_goals: tuple[str, ...] = ()
    validation_commands: tuple[str, ...] = ()

    def render_mission_md(self) -> str:
        lines = [f"# Mission: {self.title}", "", "## Objective", self.objective, ""]
        if self.acceptance_criteria:
            lines.append("## Acceptance Criteria")
            lines.extend(f"- [ ] {item}" for item in self.acceptance_criteria)
            lines.append("")
        if self.non_goals:
            lines.append("## Non-Goals")
            lines.extend(f"- {item}" for item in self.non_goals)
            lines.append("")
        return "\n".join(lines)

    def render_validation_md(self) -> str:
        lines = [f"# Validation Contract: {self.title}", ""]
        if self.validation_commands:
            lines.append("## Required Checks")
            lines.extend(f"- `{cmd}`" for cmd in self.validation_commands)
            lines.append("")
        lines.append("## Invariants")
        lines.append("- Budget is time/steps only (A20); never hard-limit tokens or USD.")
        lines.append("- No secrets in logs, prompts, JSONL, or renderer output.")
        lines.append("")
        return "\n".join(lines)

    def write(self, directory: Path | str) -> tuple[Path, Path]:
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        mission_path = root / "mission.md"
        validation_path = root / "validation-contract.md"
        _write_0600(mission_path, self.render_mission_md())
        _write_0600(validation_path, self.render_validation_md())
        return mission_path, validation_path


@dataclass
class FailingTestFirstContract:
    """Enforces that a bugfix reproduces failure before applying the fix."""

    bug_id: str
    repro_command: str
    reproduced: bool = False
    fix_applied: bool = False
    verified_green: bool = False
    history: list[str] = field(default_factory=list)

    def record_repro(self, exit_code: int) -> None:
        if exit_code == 0:
            raise ValueError("failing-test-first requires a non-zero exit code before applying fix")
        self.reproduced = True
        self.history.append(f"repro:exit={exit_code}")

    def mark_fix_applied(self) -> None:
        if not self.reproduced:
            raise RuntimeError("cannot apply fix before failing test is reproduced")
        self.fix_applied = True
        self.history.append("fix:applied")

    def record_verify(self, exit_code: int) -> bool:
        if not self.fix_applied:
            raise RuntimeError("cannot verify fix before fix is applied")
        self.verified_green = exit_code == 0
        self.history.append(f"verify:exit={exit_code}")
        return self.verified_green


__all__ = ["FailingTestFirstContract", "MissionContract"]
