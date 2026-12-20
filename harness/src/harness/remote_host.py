"""Fail-closed lazy adapter for opt-in `harness_remote.remote_mode`.

Keeps `sqwidix` core free of hard dependencies on `sqwidix-remote` while wiring
`remote_mode`, `SecretScope`, outbound allowlist checks, and sensitive `.env` filtering.
"""

from __future__ import annotations

from collections.abc import Mapping, Set
from typing import Any


def load_remote_mode_module() -> Any:
    """Import `harness_remote.remote_mode` or raise a fail-closed RuntimeError."""
    try:
        from harness_remote import remote_mode
    except ImportError as exc:
        raise RuntimeError(
            "remote_mode requires the optional sqwidix-remote package; failing closed"
        ) from exc
    return remote_mode


def check_remote_outbound_host(
    url_or_host: str,
    *,
    allowlist: Set[str] = frozenset(),
) -> tuple[bool, str | None]:
    """Fail-closed outbound host check delegating to `harness_remote.remote_mode`."""
    mod = load_remote_mode_module()
    return mod.check_outbound_host(url_or_host, allowlist=allowlist)


def strip_sensitive_remote_env(env: Mapping[str, str]) -> dict[str, str]:
    """Filter sensitive proxy/TLS/loader variables via `harness_remote.remote_mode`."""
    mod = load_remote_mode_module()
    return mod.filter_sensitive_env(env)


__all__ = [
    "check_remote_outbound_host",
    "load_remote_mode_module",
    "strip_sensitive_remote_env",
]
