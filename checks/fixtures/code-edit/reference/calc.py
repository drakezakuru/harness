"""Reference solution for the EDIT-01 benchmark (not copied into the workdir)."""

from __future__ import annotations


def add(left: int, right: int) -> int:
    """Return ``left + right``."""
    return left + right


def mul(left: int, right: int) -> int:
    """Return ``left * right``."""
    return left * right


def parse_int(text: str) -> int:
    """Parse a decimal integer, ignoring surrounding whitespace."""
    return int(text.strip())
