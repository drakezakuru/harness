"""Detector for 'promised a next step and stopped without acting' after a tool call.

Pure Python standard library only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_PROMISE_PATTERNS = (
    re.compile(r"\b(now i will|i will now|i'll now|next i will|next i'll|let me now|going to run|i'll proceed to|i will proceed to)\b", re.IGNORECASE),
    re.compile(r"(сейчас я|далее я|следующим шагом|продолжу|запущу сейчас|проверю сейчас|исправлю сейчас|давайте теперь|перейду к)", re.IGNORECASE),
)

_DONE_PATTERNS = (
    re.compile(r"\b(all done|completed successfully|finished|no further changes|ready for review|summary of changes)\b", re.IGNORECASE),
    re.compile(r"(всё готово|все готово|завершено|выполнено успешно|готово к проверке|итог изменений)", re.IGNORECASE),
)


@dataclass(frozen=True)
class PromiseVerdict:
    promised_without_action: bool
    matched: str = ""
    reason: str = ""


def detect_unfulfilled_promise(
    reply_text: str,
    *,
    had_tool_call_in_turn: bool,
    emitted_next_action: bool,
) -> PromiseVerdict:
    """Flag replies that promise a follow-up step after tool work but end the turn idle."""
    if not had_tool_call_in_turn or emitted_next_action:
        return PromiseVerdict(False)
    text = (reply_text or "").strip()
    if not text:
        return PromiseVerdict(False)
    tail = text[-600:]
    for done_re in _DONE_PATTERNS:
        if done_re.search(tail):
            return PromiseVerdict(False)
    for pat in _PROMISE_PATTERNS:
        m = pat.search(tail)
        if m:
            return PromiseVerdict(
                True,
                matched=m.group(0),
                reason="promised_next_step_without_action",
            )
    return PromiseVerdict(False)


__all__ = ["PromiseVerdict", "detect_unfulfilled_promise"]
