"""Thin integration adapter wrapping `harness.secret_manager` for step/event/JSONL boundaries.

Keeps raw secret values out of model context, summaries, JSONL logs, and Desktop events.
Pure Python standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .secret_manager import SecretManager


def scrub_event_payload(manager: SecretManager | None, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of *payload* with any registered secret values scrubbed."""
    if manager is None or manager.closed:
        return dict(payload)
    return dict(manager.scrub_value(dict(payload)))


def scrub_text_safe(manager: SecretManager | None, text: str) -> str:
    """Scrub raw secrets from *text* when a live SecretManager is attached."""
    if manager is None or manager.closed or not isinstance(text, str):
        return text
    return manager.scrub_text(text)


def scrub_summary(manager: SecretManager | None, summary: Mapping[str, Any]) -> dict[str, Any]:
    """Scrub raw secrets from run/step summary dicts before emitting or persisting."""
    return scrub_event_payload(manager, summary)


def scrub_jsonl_record(manager: SecretManager | None, record: Mapping[str, Any]) -> dict[str, Any]:
    """Scrub raw secrets from a JSONL record prior to writing it to disk."""
    return scrub_event_payload(manager, record)


def scrub_exception_message(manager: SecretManager | None, exc: BaseException) -> str:
    """Format an exception message without leaking registered raw secret values."""
    msg = f"{type(exc).__name__}: {exc}"
    return scrub_text_safe(manager, msg)


__all__ = [
    "scrub_event_payload",
    "scrub_exception_message",
    "scrub_jsonl_record",
    "scrub_summary",
    "scrub_text_safe",
]
