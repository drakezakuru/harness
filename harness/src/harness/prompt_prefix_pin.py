"""Prompt prefix pinning and undeclared drift detection (`H08-S06-06`).

Keeps provider KV prompt caches stable by pinning the initial prompt prefix
components (system prompt and optional context block) and distinguishing
legitimate transitions (`change:model`, `change:mode`, `change:goal`,
`reset:compaction`) from undeclared `drift:<component>`.

Rules:
- Undeclared drift NEVER silently replaces the pinned baseline: the old pin is
  preserved so repeated drift stays visible until an explicit legitimate
  transition occurs.
- Rebuilding the system prompt from disk is strictly forbidden while the active
  tool loop is running.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

REASON_CHANGE_MODEL = "change:model"
REASON_CHANGE_MODE = "change:mode"
REASON_CHANGE_GOAL = "change:goal"
REASON_RESET_COMPACTION = "reset:compaction"

LEGITIMATE_TRANSITION_REASONS = frozenset({
    REASON_CHANGE_MODEL,
    REASON_CHANGE_MODE,
    REASON_CHANGE_GOAL,
    REASON_RESET_COMPACTION,
})


class PromptRebuildForbiddenError(RuntimeError):
    """Raised when code attempts to rebuild the system prompt from disk inside the active tool loop."""


@dataclass(frozen=True)
class PrefixEvent:
    kind: str           # "pin" | "transition" | "drift" | "disk_rebuild_blocked"
    reason: str         # e.g. "change:model" or "drift:system_prompt"
    step: int
    old_hash: str
    new_hash: str
    accepted: bool


@dataclass(frozen=True)
class PrefixCheckResult:
    ok: bool
    drifted_components: tuple[str, ...]
    reasons: tuple[str, ...]
    pinned_hash: str
    observed_hash: str


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _combined_hash(components: dict[str, str]) -> str:
    payload = "\n".join(f"{name}={components[name]}" for name in sorted(components))
    return _sha256(payload)


class PromptPrefixPin:
    """Tracks the pinned prompt prefix and detects undeclared drift."""

    def __init__(
        self,
        *,
        system_prompt: str,
        context_block: str | None = None,
        model: str = "",
        mode: str = "",
        goal: str = "",
    ) -> None:
        self._pinned_system_prompt = system_prompt
        self._pinned_context_block = context_block
        self._model = model
        self._mode = mode
        self._goal = goal
        self._components: dict[str, str] = {"system_prompt": _sha256(system_prompt)}
        if context_block is not None:
            self._components["context_block"] = _sha256(context_block)
        self._pinned_hash = _combined_hash(self._components)
        self._in_tool_loop = False
        self._drift_count = 0
        self.events: list[PrefixEvent] = [
            PrefixEvent(
                kind="pin",
                reason="init",
                step=0,
                old_hash="",
                new_hash=self._pinned_hash,
                accepted=True,
            )
        ]

    @property
    def pinned_hash(self) -> str:
        return self._pinned_hash

    @property
    def component_hashes(self) -> dict[str, str]:
        return dict(self._components)

    @property
    def pinned_system_prompt(self) -> str:
        return self._pinned_system_prompt

    @property
    def pinned_context_block(self) -> str | None:
        return self._pinned_context_block

    @property
    def in_tool_loop(self) -> bool:
        return self._in_tool_loop

    @property
    def drift_count(self) -> int:
        return self._drift_count

    def enter_tool_loop(self) -> None:
        self._in_tool_loop = True

    def exit_tool_loop(self) -> None:
        self._in_tool_loop = False

    @contextmanager
    def active_tool_loop(self) -> Iterator[None]:
        prev = self._in_tool_loop
        self._in_tool_loop = True
        try:
            yield
        finally:
            self._in_tool_loop = prev

    def assert_disk_rebuild_allowed(self, *, source: str = "disk", step: int = 0) -> None:
        """Forbid rebuilding the system prompt from disk while inside the active tool loop."""
        if self._in_tool_loop:
            self.events.append(
                PrefixEvent(
                    kind="disk_rebuild_blocked",
                    reason=f"forbidden_rebuild:{source}",
                    step=step,
                    old_hash=self._pinned_hash,
                    new_hash=self._pinned_hash,
                    accepted=False,
                )
            )
            raise PromptRebuildForbiddenError(
                f"rebuilding system prompt from {source} is forbidden inside the active tool loop"
            )

    def verify(
        self,
        *,
        system_prompt: str,
        context_block: str | None = None,
        step: int = 0,
    ) -> PrefixCheckResult:
        """Verify current prefix against the pin.

        On undeclared drift, records `drift:<component>` and KEEPS the old pin
        (never silently accepts drift as a new baseline).
        """
        observed_components = dict(self._components)
        observed_components["system_prompt"] = _sha256(system_prompt)
        if context_block is not None:
            observed_components["context_block"] = _sha256(context_block)

        drifted: list[str] = []
        for name, expected_hash in self._components.items():
            if observed_components.get(name) != expected_hash:
                drifted.append(name)
        if context_block is not None and "context_block" not in self._components:
            drifted.append("context_block")

        observed_hash = _combined_hash(observed_components)
        if not drifted:
            return PrefixCheckResult(
                ok=True,
                drifted_components=(),
                reasons=(),
                pinned_hash=self._pinned_hash,
                observed_hash=observed_hash,
            )

        reasons = tuple(f"drift:{name}" for name in drifted)
        self._drift_count += 1
        self.events.append(
            PrefixEvent(
                kind="drift",
                reason=",".join(reasons),
                step=step,
                old_hash=self._pinned_hash,
                new_hash=observed_hash,
                accepted=False,
            )
        )
        # Keep self._components and self._pinned_hash unchanged!
        return PrefixCheckResult(
            ok=False,
            drifted_components=tuple(drifted),
            reasons=reasons,
            pinned_hash=self._pinned_hash,
            observed_hash=observed_hash,
        )

    def transition(
        self,
        reason: str,
        *,
        system_prompt: str | None = None,
        context_block: str | None = None,
        model: str | None = None,
        mode: str | None = None,
        goal: str | None = None,
        step: int = 0,
    ) -> PrefixEvent:
        """Accept a legitimate prefix transition and update the pinned baseline."""
        if reason not in LEGITIMATE_TRANSITION_REASONS:
            raise ValueError(
                f"undeclared prefix transition reason {reason!r}; "
                f"expected one of {sorted(LEGITIMATE_TRANSITION_REASONS)}"
            )
        old_hash = self._pinned_hash
        if system_prompt is not None:
            self._pinned_system_prompt = system_prompt
            self._components["system_prompt"] = _sha256(system_prompt)
        if context_block is not None:
            self._pinned_context_block = context_block
            self._components["context_block"] = _sha256(context_block)
        if model is not None:
            self._model = model
        if mode is not None:
            self._mode = mode
        if goal is not None:
            self._goal = goal
        self._pinned_hash = _combined_hash(self._components)
        event = PrefixEvent(
            kind="transition",
            reason=reason,
            step=step,
            old_hash=old_hash,
            new_hash=self._pinned_hash,
            accepted=True,
        )
        self.events.append(event)
        return event
