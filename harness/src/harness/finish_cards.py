# SPDX-License-Identifier: MIT
"""S133-11: opt-in, non-interactive preview of an already redacted finish.

Only presentation; no runner imports or side effects.  The input can be a flat
finish, a finish action with params, or a serialized terminal Report.  No HTML
fields, actions, natively clickable URLs, or commands are part of this format.
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from math import isfinite
from typing import Any


@dataclass(frozen=True, slots=True)
class FinishCard:
    summary: str
    partial: bool
    changes: tuple[str, ...]
    evidence: tuple[str, ...]
    limitations: tuple[str, ...]
    metrics: tuple[tuple[str, int], ...]


def _lines(value: object) -> tuple[str, ...]:
    items = value if isinstance(value, (list, tuple)) else (value,)
    return tuple(s.strip() for s in items if isinstance(s, str) and s.strip())


def _incomplete(fields: dict[str, Any]) -> bool:
    return (fields.get("partial", False) is not False
            or fields.get("aborted", False) is not False
            or fields.get("stop_reason", "finish") != "finish")


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0


def _report_metrics(event: dict[str, Any]) -> tuple[tuple[str, int], ...]:
    # loop.Report has six required fields. The session journal adds kind=report;
    # a bare serialized Report has no kind. A finish action is never telemetry.
    # This validates shape, not provenance; the caller must trust the source.
    if "action" in event or "params" in event or event.get("kind", "report") != "report":
        return ()
    if not all(isinstance(event.get(key), str) and event[key].strip()
               for key in ("summary", "stop_reason", "session")):
        return ()
    if type(event.get("partial")) is not bool or not _is_count(event.get("steps")):
        return ()
    cost = event.get("usd")
    if type(cost) not in (float, int) or cost < 0 or (type(cost) is float and not isfinite(cost)):
        return ()
    if (type(event.get("aborted", False)) is not bool
            or not isinstance(event.get("limitations", ""), str)
            or not isinstance(event.get("report", ""), (str, dict))):
        return ()
    counters = (("steps", "Шаги"), ("goal_checks", "Проверки цели"),
                ("tool_timeouts", "Тайм-ауты"))
    return tuple((label, event[key]) for key, label in counters if _is_count(event.get(key)))


def finish_card(event: dict[str, Any]) -> FinishCard:
    """Project only public display fields; never dump an unknown report."""
    if not isinstance(event, dict) or event.get("action", "finish") != "finish":
        raise ValueError("expected a finish")
    if event.get("kind", "report") not in ("report", "finish"):
        raise ValueError("not a terminal report")
    if "params" in event and "action" not in event and event.get("kind") != "finish":
        raise ValueError("ambiguous finish parameters")
    payload = event.get("params", event)
    if not isinstance(payload, dict):
        raise ValueError("expected finish parameters")
    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("finish summary required")

    report = payload.get("report")
    details = report if isinstance(report, dict) else {}
    # No inner field may hide a stopped outer envelope (or vice versa).
    # Keep both layers of constraints, including a separate outer rich report.
    outer_report = event.get("report")
    outer = outer_report if isinstance(outer_report, dict) else {}
    layers = (event, outer, payload, details) if payload is not event else (event, details)
    limits = dict.fromkeys(line for layer in layers for line in _lines(layer.get("limitations")))
    incomplete = _incomplete(event) or _incomplete(payload)
    return FinishCard(
        summary.strip(), incomplete, _lines(details.get("changes")),
        _lines(details.get("evidence")), tuple(limits), _report_metrics(event),
    )


def render_finish_card(event: dict[str, Any]) -> str:
    """Build a static HTML fragment for an optional web view, not a terminal."""
    card = finish_card(event)
    title = "Частичный итог" if card.partial else "Итог"
    out = ['<article class="sq-finish" lang="ru">', f"<h2>{title}</h2>",
           f"<p>{escape(card.summary)}</p>"]
    if card.metrics:
        out.append('<dl class="sq-finish-kpis">')
        for name, value in card.metrics:
            out.append(f'<div class="sq-finish-kpi"><dt>{name}</dt><dd>{value}</dd></div>')
        out.append("</dl>")
    rows = (("Изменения", card.changes), ("Доказательства", card.evidence),
            ("Ограничения", card.limitations))
    if any(items for _, items in rows):
        out.append('<table><caption>Детали результата</caption><tbody>')
        for heading, items in rows:
            if items:
                out.append(f'<tr><th scope="row">{heading}</th><td><ul>')
                out.extend(f"<li>{escape(item)}</li>" for item in items)
                out.append("</ul></td></tr>")
        out.append("</tbody></table>")
    out.append("</article>")
    return "".join(out)


# A standalone document for offline previews. No user-controlled attributes,
# style declarations, URL values or JSON/script contexts.
_PREVIEW_HEAD = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Sqwidix · Итог</title>
<style>
:root { color-scheme: light dark; font: 1rem/1.5 system-ui, sans-serif }
body { margin: 0; padding: 1rem }
article { margin: 1rem auto; max-width: 48rem; overflow-wrap: anywhere }
h2, p { margin: 0 0 .5rem }
p, li { white-space: pre-wrap }
dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(10rem, 100%), 1fr)); gap: .75rem }
dl div { padding: .8rem; border: 1px solid GrayText; border-radius: .6rem }
dd { font-size: 1.6rem; font-weight: 650; font-variant-numeric: tabular-nums; margin: 0 }
table { width: 100%; border-collapse: collapse; table-layout: fixed }
caption { text-align: start; font-weight: 650; padding: .5rem 0 }
th, td { vertical-align: top; padding: .65rem 0; border-top: 1px solid GrayText }
th { width: 32%; text-align: start }
ul { margin: 0; padding-inline-start: 1.4rem }
</style></head><body>"""


def render_finish_page(event: dict[str, Any]) -> str:
    """Optional static document. The caller decides where to display it."""
    return _PREVIEW_HEAD + render_finish_card(event) + "</body></html>"
