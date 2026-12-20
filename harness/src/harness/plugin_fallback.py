"""Plugin init-failure fallback + `--standalone` mode helper.

Ensures a single broken plugin never takes down the CLI/Desktop session, and
`--standalone` skips optional plugin loading cleanly. Pure Python stdlib only.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PluginLoadReport:
    loaded: tuple[str, ...]
    failed: tuple[tuple[str, str], ...]
    standalone: bool


def load_plugins_safe(
    loaders: dict[str, Callable[[], Any]],
    *,
    standalone: bool = False,
) -> PluginLoadReport:
    """Load optional plugins with graceful per-plugin init-failure fallback."""
    if standalone:
        return PluginLoadReport(loaded=(), failed=(), standalone=True)
    loaded: list[str] = []
    failed: list[tuple[str, str]] = []
    for name, loader in sorted(loaders.items()):
        try:
            loader()
            loaded.append(name)
        except Exception as exc:  # noqa: BLE001 — isolated plugin fallback
            failed.append((name, f"{type(exc).__name__}: {exc}"[:200]))
    return PluginLoadReport(loaded=tuple(loaded), failed=tuple(failed), standalone=False)


__all__ = ["PluginLoadReport", "load_plugins_safe"]
