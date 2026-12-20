"""Pre-mutation editable plan gate before multi-file writes or swarm fan-out.

Pure Python standard library only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field


@dataclass
class EditablePlanGate:
    """Holds a mutable plan that must be explicitly approved before multi-file mutation."""

    steps: list[str]
    target_files: list[str] = field(default_factory=list)
    approved: bool = False
    revision: int = 1

    def requires_gate(self) -> bool:
        return len(self.target_files) > 1 or len(self.steps) > 1

    def edit(self, new_steps: Sequence[str], *, new_target_files: Sequence[str] | None = None) -> None:
        self.steps = [s.strip() for s in new_steps if s and s.strip()]
        if new_target_files is not None:
            self.target_files = [f.strip() for f in new_target_files if f and f.strip()]
        self.revision += 1
        self.approved = False

    def approve(self, *, expected_revision: int | None = None) -> None:
        if expected_revision is not None and expected_revision != self.revision:
            raise ValueError(f"plan revision mismatch: expected {expected_revision}, got {self.revision}")
        if not self.steps:
            raise ValueError("cannot approve an empty plan")
        self.approved = True

    def can_mutate(self) -> bool:
        return self.approved or not self.requires_gate()


__all__ = ["EditablePlanGate"]
