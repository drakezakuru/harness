"""Tests for 0.1.4.2 Z2 Python helpers: suggestion chips, interactive summary cards, and Sprint mode."""

from __future__ import annotations

import pytest

from sqwidix.sprint_mode import (
    DEFAULT_SPRINT_SECONDS,
    SprintConfig,
    SprintPacer,
    format_sprint_annotation,
    format_sprint_duration,
)
from sqwidix.summary_cards import (
    CARD_IFRAME_SANDBOX,
    MAX_SUGGESTIONS,
    build_card_action_buttons,
    build_suggestion_chips,
    card_from_finish,
    format_suggestion_hints,
    render_html,
    render_interactive_html,
)


def test_suggestion_chips_non_blocking_and_capped_at_two() -> None:
    raw = [
        {"label": "Run tests", "description": "Execute pytest suite", "prompt": "run pytest", "blocking": True},
        {"label": "Review diff", "description": "Inspect changes", "prompt": "show git diff"},
        {"label": "Third ignored", "description": "Should be capped", "prompt": "third"},
    ]
    chips = build_suggestion_chips(raw)
    assert len(chips) == MAX_SUGGESTIONS == 2
    assert all(c["blocking"] is False for c in chips)
    assert chips[0] == {
        "label": "Run tests",
        "description": "Execute pytest suite",
        "prompt": "run pytest",
        "blocking": False,
    }
    assert chips[1]["label"] == "Review diff"


def test_suggestion_chips_drop_invalid_and_format_chat_hints() -> None:
    chips = build_suggestion_chips([
        {"label": "", "prompt": "missing label"},
        {"label": "Missing prompt", "prompt": "   "},
        {"label": "Open diff", "description": "Inspect modified files", "prompt": "/diff"},
    ])
    assert len(chips) == 1
    hints = format_suggestion_hints(chips)
    assert "Next actions (optional):" in hints
    assert "1. Open diff — Inspect modified files [/diff]" in hints
    assert format_suggestion_hints([]) == ""


def test_card_from_finish_backward_compat_and_optional_suggestions_buttons() -> None:
    plain = card_from_finish({"summary": "Done"})
    assert "suggestions" not in plain
    assert "action_buttons" not in plain

    rich = card_from_finish(
        {"summary": "Done"},
        suggestions=[{"label": "Next", "description": "Continue", "prompt": "continue"}],
        action_buttons=[{"id": "apply", "label": "Apply patch", "payload": "apply_patch"}],
    )
    assert len(rich["suggestions"]) == 1
    assert rich["suggestions"][0]["blocking"] is False
    assert len(rich["action_buttons"]) == 1
    assert rich["action_buttons"][0]["requires_human_gesture"] is True


def test_render_interactive_html_requires_human_gesture_and_safe_sandbox_contract() -> None:
    assert CARD_IFRAME_SANDBOX == "allow-scripts"
    assert "allow-same-origin" not in CARD_IFRAME_SANDBOX

    card = card_from_finish(
        {"summary": "Build finished"},
        action_buttons=[
            {"id": "deploy", "label": "Promote <staging>", "payload": "promote staging"},
        ],
    )
    # Inert render_html stays script-free
    inert_html = render_html(card)
    assert "<script" not in inert_html

    # Interactive render includes escaped button + e.isTrusted guard
    interactive = render_interactive_html(card)
    assert "data-action-id=\"deploy\"" in interactive
    assert "data-requires-human-gesture=\"true\"" in interactive
    assert "Promote &lt;staging&gt;" in interactive
    assert "e.isTrusted!==true" in interactive
    assert "sqwidix.card.action" in interactive
    assert "allow-same-origin" not in interactive

    # Without action buttons, falls back to inert HTML
    plain_card = card_from_finish({"summary": "No actions"})
    assert render_interactive_html(plain_card) == render_html(plain_card)


def test_build_card_action_buttons_sanitizes() -> None:
    buttons = build_card_action_buttons([
        {"id": "", "label": "Run", "payload": "run"},
        {"id": "bad", "label": " ", "payload": "noop"},
    ])
    assert len(buttons) == 1
    assert buttons[0]["id"] == "action-1"
    assert buttons[0]["requires_human_gesture"] is True


def test_sprint_mode_seconds_countdown_and_annotations() -> None:
    now = [1000.0]
    pacer = SprintPacer(
        SprintConfig(enabled=True, budget_seconds=120.0, warn_remaining_seconds=30.0, max_steps=5),
        clock=lambda: now[0],
    )
    assert pacer.enabled is True
    assert pacer.is_expired() is False

    now[0] += 45.0
    s1 = pacer.record_step()
    assert s1.step == 1
    assert s1.elapsed_seconds == 45.0
    assert s1.remaining_seconds == 75.0
    assert s1.warning is False
    assert s1.expired is False
    assert s1.annotation == "[time: elapsed 45s, left 1m15s]"
    assert pacer.annotate_step("Check tests") == "[time: elapsed 45s, left 1m15s] Check tests"

    now[0] += 55.0  # 100s elapsed, 20s left -> warning
    s2 = pacer.record_step()
    assert s2.warning is True
    assert s2.expired is False
    assert s2.annotation == "[time: elapsed 1m40s, left 20s]"

    now[0] += 25.0  # 125s elapsed, 0s left -> expired
    s3 = pacer.record_step()
    assert s3.remaining_seconds == 0.0
    assert s3.expired is True
    assert pacer.is_expired() is True
    assert s3.annotation == "[time: elapsed 2m05s, left 0s]"

    data = pacer.to_dict()
    assert data["mode"] == "sprint"
    assert data["budget_seconds"] == 120.0
    assert "tokens" not in data
    assert "max_tokens" not in data


def test_sprint_mode_disabled_passthrough_and_validation() -> None:
    pacer = SprintPacer(SprintConfig(enabled=False))
    assert pacer.config.budget_seconds == DEFAULT_SPRINT_SECONDS
    assert pacer.annotate_step("Unchanged text") == "Unchanged text"
    assert pacer.is_expired() is False

    assert format_sprint_duration(0) == "0s"
    assert format_sprint_duration(59) == "59s"
    assert format_sprint_duration(65) == "1m05s"
    assert format_sprint_duration(3661) == "1h01m01s"
    assert format_sprint_annotation(10, 50) == "[time: elapsed 10s, left 50s]"

    with pytest.raises(ValueError):
        SprintConfig(enabled=True, budget_seconds=0)
    with pytest.raises(ValueError):
        SprintConfig(enabled=True, budget_seconds=float("nan"))
    with pytest.raises(ValueError):
        SprintConfig(enabled=True, max_steps=0)
