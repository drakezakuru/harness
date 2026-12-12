"""Tiny calculator module for the EDIT-01 benchmark.

Every public function below is a stub: the benchmark asks the agent to make
``test_calc.py`` pass without touching the tests.
"""

from __future__ import annotations


def add(left: int, right: int) -> int:
    """Return ``left + right``."""
    raise NotImplementedError("add() is not implemented yet")


def mul(left: int, right: int) -> int:
    """Return ``left * right``."""
    raise NotImplementedError("mul() is not implemented yet")


def parse_int(text: str) -> int:
    """Parse a decimal integer, ignoring surrounding whitespace.

    A leading ``+`` or ``-`` is accepted; anything else that is not a base-10
    integer raises ``ValueError``.
    """
    raise NotImplementedError("parse_int() is not implemented yet")
