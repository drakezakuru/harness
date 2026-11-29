"""Интерактивные UI-карточки результатов тулов (MCP Apps / Generative UI / Flecten pattern)."""

from __future__ import annotations

import html
import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CardAction:
    id: str
    label: str
    action_type: str = "prompt"  # prompt | open_file | command
    payload: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "type": self.action_type, "payload": self.payload}


@dataclass(frozen=True)
class InteractiveCard:
    title: str
    summary: str
    metrics: dict[str, str | int | float] = field(default_factory=dict)
    actions: tuple[CardAction, ...] = ()
    html_body: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "interactive_card",
            "title": self.title,
            "summary": self.summary,
            "metrics": dict(self.metrics),
            "actions": [a.to_dict() for a in self.actions],
            "html": self.render_safe_html(),
        }

    def render_safe_html(self) -> str:
        """Сгенерировать безопасный HTML-фрагмент карточки без inline-скриптов."""
        if self.html_body:
            return self.html_body
        tiles = "".join(
            f'<div class="kpi"><span class="kpi-k">{html.escape(str(k))}</span>'
            f'<span class="kpi-v">{html.escape(str(v))}</span></div>'
            for k, v in self.metrics.items()
        )
        btns = "".join(
            f'<button data-action-id="{html.escape(a.id)}" data-action-type="{html.escape(a.action_type)}" '
            f'data-payload="{html.escape(a.payload)}">{html.escape(a.label)}</button>'
            for a in self.actions
        )
        return (
            f'<section class="harness-card">'
            f'<h4>{html.escape(self.title)}</h4>'
            f'<p>{html.escape(self.summary)}</p>'
            f'<div class="kpi-grid">{tiles}</div>'
            f'<div class="card-actions">{btns}</div>'
            f"</section>"
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)
