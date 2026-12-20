"""Tiered memory blocks (read-only pinned vs mutable), conflict-superseding fact chains, and Knowledge Note proposals.

Pure Python standard library only.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(frozen=True)
class MemoryBlock:
    key: str
    content: str
    pinned_readonly: bool = False


class TieredMemory:
    """Manages pinned read-only blocks separately from mutable working memory."""

    def __init__(self) -> None:
        self._blocks: dict[str, MemoryBlock] = {}

    def put(self, key: str, content: str, *, pinned_readonly: bool = False) -> MemoryBlock:
        existing = self._blocks.get(key)
        if existing is not None and existing.pinned_readonly:
            raise PermissionError(f"memory block {key!r} is pinned read-only")
        block = MemoryBlock(key=key, content=content, pinned_readonly=pinned_readonly)
        self._blocks[key] = block
        return block

    def get(self, key: str) -> MemoryBlock | None:
        return self._blocks.get(key)


@dataclass
class FactEntry:
    fact_id: str
    topic: str
    statement: str
    ts: float = field(default_factory=time.time)
    superseded_by: str | None = None


class FactChain:
    """Append-only fact chain where newer entries on the same topic supersede older ones."""

    def __init__(self) -> None:
        self._facts: list[FactEntry] = []

    def assert_fact(self, fact_id: str, topic: str, statement: str) -> FactEntry:
        for prev in self._facts:
            if prev.topic == topic and prev.superseded_by is None:
                prev.superseded_by = fact_id
        entry = FactEntry(fact_id=fact_id, topic=topic, statement=statement)
        self._facts.append(entry)
        return entry

    def active_facts(self, topic: str | None = None) -> list[FactEntry]:
        return [
            f for f in self._facts
            if f.superseded_by is None and (topic is None or f.topic == topic)
        ]

    def history(self, topic: str) -> list[FactEntry]:
        return [f for f in self._facts if f.topic == topic]


@dataclass(frozen=True)
class KnowledgeNoteProposal:
    title: str
    summary: str
    source_session: str
    tags: tuple[str, ...] = ()


def build_knowledge_note(
    *,
    session_id: str,
    title: str,
    decisions: list[str],
    tags: tuple[str, ...] = (),
) -> KnowledgeNoteProposal:
    body = "\n".join(f"- {d}" for d in decisions) if decisions else "- (no decisions recorded)"
    return KnowledgeNoteProposal(title=title, summary=body, source_session=session_id, tags=tags)


__all__ = ["FactChain", "FactEntry", "KnowledgeNoteProposal", "MemoryBlock", "TieredMemory", "build_knowledge_note"]
