"""Thin bridge wiring `harness.ui_cards` with strict payload validation.

Pure Python standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .ui_cards import CardAction, InteractiveCard

_ALLOWED_ACTION_TYPES = frozenset({"prompt", "open_file", "command"})


def build_validated_card(
    *,
    title: str,
    summary: str,
    metrics: Mapping[str, str | int | float] | None = None,
    actions: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate and serialize an `InteractiveCard` payload (no raw untrusted HTML)."""
    clean_title = (title or "").strip()[:200]
    clean_summary = (summary or "").strip()[:2000]
    if not clean_title:
        raise ValueError("ui_card title must be non-empty")
    clean_metrics: dict[str, str | int | float] = {}
    for k, v in (metrics or {}).items():
        if isinstance(k, str) and isinstance(v, (str, int, float)) and not isinstance(v, bool):
            clean_metrics[k[:64]] = v[:128] if isinstance(v, str) else v
    clean_actions: list[CardAction] = []
    for raw in (actions or [])[:12]:
        aid = str(raw.get("id", "")).strip()
        label = str(raw.get("label", "")).strip()
        atype = str(raw.get("type", "prompt")).strip()
        payload = str(raw.get("payload", ""))[:500]
        if not aid or not label or atype not in _ALLOWED_ACTION_TYPES:
            continue
        clean_actions.append(CardAction(id=aid[:64], label=label[:80], action_type=atype, payload=payload))
    card = InteractiveCard(
        title=clean_title,
        summary=clean_summary,
        metrics=clean_metrics,
        actions=tuple(clean_actions),
    )
    return card.to_dict()


__all__ = ["CardAction", "InteractiveCard", "build_validated_card"]
