"""Bugfix Spec Trio (`Current` / `Expected` / `Unchanged Behavior`) for background Reviewer.

Pure Python standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BugfixSpec:
    current: str
    expected: str
    unchanged: str

    def is_complete(self) -> bool:
        return bool(self.current.strip() and self.expected.strip() and self.unchanged.strip())

    def to_markdown(self) -> str:
        return (
            "### Bugfix Spec\n"
            f"- **Current:** {self.current.strip()}\n"
            f"- **Expected:** {self.expected.strip()}\n"
            f"- **Unchanged Behavior:** {self.unchanged.strip()}"
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "current": self.current.strip(),
            "expected": self.expected.strip(),
            "unchanged": self.unchanged.strip(),
        }


def build_bugfix_spec(current: str, expected: str, unchanged: str) -> BugfixSpec:
    """Validate and construct a `BugfixSpec` trio."""
    spec = BugfixSpec(current=current or "", expected=expected or "", unchanged=unchanged or "")
    if not spec.is_complete():
        raise ValueError("BugfixSpec requires non-empty current, expected, and unchanged behavior")
    return spec


__all__ = ["BugfixSpec", "build_bugfix_spec"]
