"""Unified tool repetition and churn guard (`H08-S06-12` + `H08-S10-08`).

Detects:
- Exact repeated rounds (`max_identical_rounds`, A20 steps) across unordered
  parallel tool rounds, hashing both shown-to-model text and raw tool output
  (`shown`/`returned`) and stripping display-only fields such as `description`.
- Periodic cycles of period `1..10` with `>= 3` consecutive repeats.
- Mutating churn patterns (`>= 4` calls of a mutating tool within a 16-call window).

Repeat state resets ONLY on real workspace tree mutation (`note_tree_moved()`).
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

DISPLAY_ONLY_FIELDS = frozenset({
    "description",
    "display_name",
    "label",
    "comment",
    "explanation",
})

DEFAULT_MUTATING_TOOLS = frozenset({
    "write",
    "edit",
    "str_replace",
    "patch",
    "delete",
    "remove",
    "rename",
    "move",
    "mkdir",
})


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def strip_display_fields(
    value: Any,
    *,
    display_only_fields: frozenset[str] = DISPLAY_ONLY_FIELDS,
) -> Any:
    """Recursively strip display-only keys (e.g. `description`) from mappings."""
    if isinstance(value, Mapping):
        return {
            str(k): strip_display_fields(v, display_only_fields=display_only_fields)
            for k, v in value.items()
            if str(k) not in display_only_fields
        }
    if isinstance(value, (list, tuple)):
        return [strip_display_fields(item, display_only_fields=display_only_fields) for item in value]
    return value


def canonical_call_signature(
    tool: str,
    params: Mapping[str, Any] | None = None,
    *,
    display_only_fields: frozenset[str] = DISPLAY_ONLY_FIELDS,
) -> str:
    """Deterministic SHA-256 signature of a tool call with display-only fields stripped."""
    cleaned = strip_display_fields(params or {}, display_only_fields=display_only_fields)
    canonical = json.dumps(
        {"tool": tool, "params": cleaned},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return _sha256(canonical)


@dataclass(frozen=True)
class ToolCallObservation:
    """One tool invocation inside a round, with both shown and raw returned text."""

    tool: str
    params: Mapping[str, Any] = field(default_factory=dict)
    shown: str = ""
    returned: str = ""
    mutating: bool | None = None


@dataclass(frozen=True)
class RepeatVerdict:
    triggered: bool
    kind: str | None = None          # None | "identical_rounds" | "periodic_cycle" | "mutating_churn"
    streak: int = 0
    period: int | None = None
    tool: str | None = None
    round_signature: str = ""
    detail: str = ""


class RepeatGuard:
    """Tracks tool rounds and detects identical rounds, periodic cycles (1..10), and mutating churn."""

    def __init__(
        self,
        *,
        max_identical_rounds: int = 3,
        min_cycle_repeats: int = 3,
        max_cycle_period: int = 10,
        churn_window: int = 16,
        churn_threshold: int = 4,
        mutating_tools: frozenset[str] = DEFAULT_MUTATING_TOOLS,
        display_only_fields: frozenset[str] = DISPLAY_ONLY_FIELDS,
    ) -> None:
        self.max_identical_rounds = max(2, int(max_identical_rounds))
        self.min_cycle_repeats = max(2, int(min_cycle_repeats))
        self.max_cycle_period = max(1, int(max_cycle_period))
        self.churn_window = max(1, int(churn_window))
        self.churn_threshold = max(2, int(churn_threshold))
        self.mutating_tools = frozenset(mutating_tools)
        self.display_only_fields = frozenset(display_only_fields)

        self._last_round_sig: str | None = None
        self._identical_streak: int = 0
        self._round_history: list[str] = []
        self._max_history = self.max_cycle_period * self.min_cycle_repeats + 32
        self._call_window: deque[tuple[str, bool]] = deque(maxlen=self.churn_window)
        self._tree_moves: int = 0

    @property
    def identical_streak(self) -> int:
        return self._identical_streak

    @property
    def tree_moves(self) -> int:
        return self._tree_moves

    @property
    def history_len(self) -> int:
        return len(self._round_history)

    def note_tree_moved(self) -> None:
        """Reset all repeat streaks and windows on a real workspace tree mutation."""
        self._tree_moves += 1
        self._last_round_sig = None
        self._identical_streak = 0
        self._round_history.clear()
        self._call_window.clear()

    def round_signature(self, calls: Sequence[ToolCallObservation]) -> str:
        """Order-independent signature for a parallel tool round hashing call + shown + returned."""
        entries: list[str] = []
        for item in calls:
            call_sig = canonical_call_signature(
                item.tool, item.params, display_only_fields=self.display_only_fields
            )
            shown_hash = _sha256(item.shown)
            returned_hash = _sha256(item.returned)
            entries.append(f"{call_sig}:{shown_hash}:{returned_hash}")
        entries.sort()
        return _sha256("\n".join(entries))

    def _detect_periodic_cycle(self) -> tuple[int, int] | None:
        history = self._round_history
        max_p = min(self.max_cycle_period, len(history) // self.min_cycle_repeats)
        for period in range(1, max_p + 1):
            needed = period * self.min_cycle_repeats
            tail = history[-needed:]
            pattern = tail[:period]
            if tail == pattern * self.min_cycle_repeats:
                # Count how many full consecutive repeats of `pattern` end the history.
                repeats = self.min_cycle_repeats
                pos = len(history) - needed - period
                while pos >= 0 and history[pos : pos + period] == pattern:
                    repeats += 1
                    pos -= period
                return period, repeats
        return None

    def _detect_mutating_churn(self) -> tuple[str, int] | None:
        counts = Counter(tool for tool, is_mut in self._call_window if is_mut)
        if not counts:
            return None
        tool, count = counts.most_common(1)[0]
        if count >= self.churn_threshold:
            return tool, count
        return None

    def record_round(self, calls: Sequence[ToolCallObservation]) -> RepeatVerdict:
        """Record one (possibly parallel) round of tool calls and evaluate all repeat rules."""
        if not calls:
            return RepeatVerdict(triggered=False)

        sig = self.round_signature(calls)
        if sig == self._last_round_sig:
            self._identical_streak += 1
        else:
            self._last_round_sig = sig
            self._identical_streak = 1

        self._round_history.append(sig)
        if len(self._round_history) > self._max_history:
            self._round_history = self._round_history[-self._max_history :]

        for item in calls:
            is_mut = item.mutating if item.mutating is not None else (item.tool in self.mutating_tools)
            self._call_window.append((item.tool, bool(is_mut)))

        # 1. Exact identical consecutive rounds
        if self._identical_streak >= self.max_identical_rounds:
            return RepeatVerdict(
                triggered=True,
                kind="identical_rounds",
                streak=self._identical_streak,
                round_signature=sig,
                detail=f"{self._identical_streak} identical tool rounds in a row",
            )

        # 2. Periodic cycles of period 1..10 (>= 3 repeats)
        cycle = self._detect_periodic_cycle()
        if cycle is not None:
            period, repeats = cycle
            return RepeatVerdict(
                triggered=True,
                kind="periodic_cycle",
                streak=repeats,
                period=period,
                round_signature=sig,
                detail=f"periodic tool cycle of period {period} repeated {repeats} times",
            )

        # 3. Mutating churn (>= 4 repeats of a mutating tool within 16-call window)
        churn = self._detect_mutating_churn()
        if churn is not None:
            tool, count = churn
            return RepeatVerdict(
                triggered=True,
                kind="mutating_churn",
                streak=count,
                tool=tool,
                round_signature=sig,
                detail=f"mutating tool {tool!r} churned {count} times in last {len(self._call_window)} calls",
            )

        return RepeatVerdict(
            triggered=False,
            streak=self._identical_streak,
            round_signature=sig,
        )

    def record_call(
        self,
        tool: str,
        params: Mapping[str, Any] | None = None,
        *,
        shown: str = "",
        returned: str = "",
        mutating: bool | None = None,
    ) -> RepeatVerdict:
        """Convenience wrapper for a single-tool round."""
        return self.record_round([
            ToolCallObservation(
                tool=tool,
                params=params or {},
                shown=shown,
                returned=returned,
                mutating=mutating,
            )
        ])
