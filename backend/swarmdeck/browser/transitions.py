"""Единая таблица переходов lifecycle C13."""

from __future__ import annotations

from swarmdeck.wire.c13_browser import BrowserState
from swarmdeck.wire.errors import ErrorCode, SwarmError

TRANSITIONS: dict[BrowserState, frozenset[BrowserState]] = {
    BrowserState.allocating: frozenset({BrowserState.active_agent, BrowserState.lost, BrowserState.closing}),
    BrowserState.active_agent: frozenset({BrowserState.handoff_pending, BrowserState.suspended, BrowserState.lost, BrowserState.closing}),
    BrowserState.handoff_pending: frozenset({BrowserState.active_owner, BrowserState.lost, BrowserState.closing}),
    BrowserState.active_owner: frozenset({BrowserState.resume_pending, BrowserState.lost, BrowserState.closing}),
    BrowserState.resume_pending: frozenset({BrowserState.active_agent, BrowserState.active_owner, BrowserState.lost, BrowserState.closing}),
    BrowserState.suspended: frozenset({BrowserState.active_agent, BrowserState.lost, BrowserState.closing}),
    BrowserState.lost: frozenset({BrowserState.closing, BrowserState.closed}),
    BrowserState.closing: frozenset({BrowserState.closed}),
    BrowserState.closed: frozenset(),
}


def transition(current: BrowserState | str, target: BrowserState) -> None:
    state = BrowserState(current)
    if target not in TRANSITIONS[state]:
        raise SwarmError(ErrorCode.state_conflict)
