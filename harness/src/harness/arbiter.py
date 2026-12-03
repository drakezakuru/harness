"""Foreground read-only arbiter escalation after 2 reviewer/implementer disagreements (`REV-03`)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from harness.safety import READ_ONLY_TOOLS, redact
from harness.subagent_registry import RoleSpec, default_registry


@dataclass(frozen=True)
class DisagreementRecord:
    topic: str
    implementer_view: str
    reviewer_view: str


@dataclass(frozen=True)
class ArbiterVerdict:
    escalated: bool
    winning_position: Literal["implementer", "reviewer", "split"]
    resolution: str
    required_action: str
    disagreement_count: int
    role_read_only: bool = True
    role_spawnable: bool = False


class ArbiterEscalator:
    """Track reviewer/implementer disagreements and trigger read-only foreground arbiter at threshold=2."""

    def __init__(self, *, threshold: int = 2) -> None:
        if threshold < 1:
            raise ValueError("threshold must be >= 1")
        self.threshold = threshold
        self._history: list[DisagreementRecord] = []

    def record_disagreement(self, topic: str, implementer_view: str, reviewer_view: str) -> int:
        self._history.append(
            DisagreementRecord(
                topic=redact(topic)[:160],
                implementer_view=redact(implementer_view)[:400],
                reviewer_view=redact(reviewer_view)[:400],
            )
        )
        return len(self._history)

    @property
    def count(self) -> int:
        return len(self._history)

    def should_escalate(self) -> bool:
        return len(self._history) >= self.threshold

    def resolve(
        self,
        judge_fn: Callable[[list[DisagreementRecord], RoleSpec, frozenset[str]], dict[str, Any]] | None = None,
    ) -> ArbiterVerdict:
        if not self.should_escalate():
            raise RuntimeError(f"arbiter requires at least {self.threshold} disagreements (got {len(self._history)})")
        spec = default_registry().get("arbiter")
        if not spec.read_only or spec.spawnable:
            raise ValueError("arbiter role must be strictly read_only=True and spawnable=False")
        allowed = READ_ONLY_TOOLS
        records = list(self._history)
        if judge_fn is not None:
            raw = judge_fn(records, spec, allowed)
            win = str(raw.get("winning_position") or "reviewer")
            if win not in ("implementer", "reviewer", "split"):
                win = "reviewer"
            res = str(raw.get("resolution") or "Follow reviewer finding")
            req = str(raw.get("required_action") or "Address cited issue cleanly")
        else:
            last = records[-1]
            win = "reviewer"
            res = f"Escalated after {len(records)} disagreements on {last.topic}; adopting conservative reviewer requirement."
            req = last.reviewer_view

        verdict = ArbiterVerdict(
            escalated=True,
            winning_position=win,  # type: ignore[arg-type]
            resolution=redact(res)[:400],
            required_action=redact(req)[:400],
            disagreement_count=len(records),
            role_read_only=spec.read_only,
            role_spawnable=spec.spawnable,
        )
        self._history.clear()
        return verdict
