"""Resolve renamed environment variables without mutating the environment."""

from __future__ import annotations

import os
import warnings
from collections.abc import Mapping


def getenv(suffix: str, environ: Mapping[str, str] | None = None) -> str | None:
    """Prefer a set SQWIDIX_ name, including an explicit empty value."""
    env = os.environ if environ is None else environ
    current, legacy = f"SQWIDIX_{suffix}", f"HARNESS_{suffix}"
    if current in env:
        return env[current]
    value = env.get(legacy)
    if value is not None:
        warnings.warn(f"{legacy} is deprecated; use {current} instead", DeprecationWarning, stacklevel=2)
    return value
