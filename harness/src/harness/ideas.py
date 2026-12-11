"""Read-only research subagent idea pipeline with explicit owner selection gate (`LATE-01`).

Since Phase H this module is also the read-only goal draft (`S137-04`): a goal
card carries the objective and its machine checks, and the owner must select
the card before `GoalDraft.to_goal()` returns a runnable `GoalSpec`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from harness.safety import READ_ONLY_TOOLS, redact

from .goal import GoalCheck, GoalError, GoalSpec, parse_checks


class IdeaSelectionRequiredError(RuntimeError):
    """Implementation attempted before the owner selected an IdeaCard."""


class IdeaPermissionError(PermissionError):
    """Idea research subagents must operate strictly read-only."""


@dataclass
class IdeaCard:
    idea_id: str
    title: str
    rationale: str
    risks: list[str] = field(default_factory=list)
    estimated_scope: str = "small"
    source_role: str = "idea-architect"
    selected: bool = False
    # S137-04: the goal-draft card carries its checks and objective.
    objective: str = ""
    checks: list[str] = field(default_factory=list)


class IdeaPipeline:
    """Collect read-only idea proposals and gate implementation on explicit owner choice."""

    def __init__(self, *, allowed_tools: frozenset[str] = READ_ONLY_TOOLS, read_only: bool = True) -> None:
        if not read_only or any(t not in READ_ONLY_TOOLS for t in allowed_tools):
            raise IdeaPermissionError("ideas pipeline must remain strictly read-only during research")
        self.allowed_tools = allowed_tools
        self.read_only = True
        self._cards: dict[str, IdeaCard] = {}
        self._selected_id: str | None = None

    def add_proposal(self, raw: dict[str, Any]) -> IdeaCard:
        iid = str(raw.get("idea_id") or f"idea-{len(self._cards) + 1}")
        raw_checks = raw.get("checks") or []
        if not isinstance(raw_checks, list):
            raise ValueError("idea checks must be a list")
        card = IdeaCard(
            idea_id=iid,
            title=redact(str(raw.get("title") or "")).strip()[:160],
            rationale=redact(str(raw.get("rationale") or "")).strip()[:500],
            risks=[redact(str(r)).strip()[:200] for r in (raw.get("risks") or [])],
            estimated_scope=str(raw.get("estimated_scope") or "small"),
            source_role=str(raw.get("source_role") or "idea-architect"),
            selected=False,
            objective=redact(str(raw.get("objective") or "")).strip()[:20_000],
            checks=[redact(str(check)).strip()[:300] for check in raw_checks],
        )
        if not card.title:
            raise ValueError("idea title is required")
        self._cards[iid] = card
        return card

    def list_cards(self) -> list[IdeaCard]:
        return list(self._cards.values())

    def select_idea(self, idea_id: str) -> IdeaCard:
        if idea_id not in self._cards:
            raise KeyError(f"unknown idea_id: {idea_id!r}")
        for cid, card in self._cards.items():
            card.selected = cid == idea_id
        self._selected_id = idea_id
        return self._cards[idea_id]

    def begin_implementation(self) -> IdeaCard:
        """Gate that blocks starting any implementation without an owner-selected IdeaCard."""
        if self._selected_id is None or self._selected_id not in self._cards:
            raise IdeaSelectionRequiredError("explicit owner selection of an IdeaCard is required before implementation")
        return self._cards[self._selected_id]


class GoalDraft(IdeaPipeline):
    """Read-only goal draft: objective + checks as cards behind an owner gate (`S137-04`).

    Drafting never writes a file and never spends model calls: it validates the
    owner's checks and renders the card.  `to_goal()` refuses until the owner
    has explicitly selected a card.
    """

    def __init__(self, *, allowed_tools: frozenset[str] = READ_ONLY_TOOLS) -> None:
        super().__init__(allowed_tools=allowed_tools, read_only=True)

    def draft(self, objective: str, checks: Any = (), *, risks: Any = ()) -> IdeaCard:
        objective = (objective or "").strip()
        if not objective:
            raise GoalError("цель требует непустой objective")
        if not isinstance(checks, str):
            checks = [check.raw if isinstance(check, GoalCheck) else check for check in checks]
        parsed = parse_checks(checks)
        risk_list = [str(risk) for risk in (risks or [])]
        if not risk_list:
            risk_list = ["owner должен явно выбрать карточку цели перед запуском"]
        return self.add_proposal({
            "idea_id": "goal-1",
            "title": objective[:160],
            "rationale": f"Цель с {len(parsed)} машинными проверками; черновик только для чтения.",
            "objective": objective[:20_000],
            "checks": [check.raw for check in parsed],
            "risks": risk_list,
            "estimated_scope": "goal",
            "source_role": "goal-draft",
        })

    def select(self, idea_id: str | None = None) -> IdeaCard:
        """Owner selection; with a single drafted card the id is implicit."""
        if idea_id is None:
            cards = self.list_cards()
            if len(cards) != 1:
                raise IdeaSelectionRequiredError("выберите карточку цели явно")
            idea_id = cards[0].idea_id
        return self.select_idea(idea_id)

    def to_goal(self) -> GoalSpec:
        card = self.begin_implementation()
        if not card.objective:
            raise GoalError("карточка цели не содержит objective")
        checks = parse_checks(card.checks)
        return GoalSpec(objective=card.objective, checks=checks, source="goal-draft")
