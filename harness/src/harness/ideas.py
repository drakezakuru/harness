"""Read-only research subagent idea pipeline with explicit owner selection gate (`LATE-01`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from harness.safety import READ_ONLY_TOOLS, redact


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
        card = IdeaCard(
            idea_id=iid,
            title=redact(str(raw.get("title") or "")).strip()[:160],
            rationale=redact(str(raw.get("rationale") or "")).strip()[:500],
            risks=[redact(str(r)).strip()[:200] for r in (raw.get("risks") or [])],
            estimated_scope=str(raw.get("estimated_scope") or "small"),
            source_role=str(raw.get("source_role") or "idea-architect"),
            selected=False,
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
