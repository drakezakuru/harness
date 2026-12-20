"""Opt-in remote/local host mode (`LATE-02`, hardened in v0.1.5.0 W2).

Named `remote_mode.py` (never `server_mode.py` or a metrics HTTP endpoint).
Strictly opt-in (`enabled=False` by default), fail-closed on invalid host / timeout /
blocked outbound domain, enforces `SecretScope(host_id, zones)`, filters sensitive
proxy/TLS variables from `.env`, and preserves identical secret/danger/permission boundaries.
"""

from __future__ import annotations

import hmac
import ipaddress
import re
from collections.abc import Mapping, Set
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from sqwidix.actions import Action
from sqwidix.safety import danger_reason, guard_reason, needs_confirmation, secret_reason


class RemoteModeError(PermissionError):
    """Remote mode opt-in, confirmation, or permission violation."""


# Cloud metadata endpoints blocked unconditionally (never allowed even via allowlist override).
_BLOCKED_METADATA_HOSTS = frozenset({
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
    "169.254.170.2",
    "fd00:ec2::254",
})

# Sensitive proxy/TLS/loader variables stripped from `.env` in remote/sandboxed mode.
SENSITIVE_ENV_VARS = frozenset({
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "NODE_TLS_REJECT_UNAUTHORIZED",
    "PYTHONHTTPSVERIFY",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
})

_HOST_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$", re.IGNORECASE)


@dataclass(frozen=True)
class SecretScope:
    """Restricts which zones on a given `host_id` may read scoped secrets."""

    host_id: str
    zones: frozenset[str]

    def allows(self, host_id: str, zone: str) -> bool:
        if not self.host_id or host_id != self.host_id:
            return False
        if not self.zones:
            return False
        return zone in self.zones


def filter_sensitive_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of *env* without sensitive proxy/TLS/loader overrides."""
    return {k: v for k, v in env.items() if k not in SENSITIVE_ENV_VARS}


def check_outbound_host(
    url_or_host: str,
    *,
    allowlist: Set[str] = frozenset(),
) -> tuple[bool, str | None]:
    """Fail-closed outbound host check. Always blocks cloud metadata endpoints."""
    raw = (url_or_host or "").strip()
    if not raw:
        return (False, "blocked_host")
    host = raw
    if "://" in raw:
        parsed = urlparse(raw)
        host = parsed.hostname or ""
    host = host.strip("[]").lower().rstrip(".")
    if not host:
        return (False, "blocked_host")
    if host in _BLOCKED_METADATA_HOSTS:
        return (False, "blocked_host")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local:
            return (False, "blocked_host")
    except ValueError:
        if not _HOST_LABEL_RE.fullmatch(host):
            return (False, "blocked_host")
    if not allowlist:
        return (False, "blocked_host")
    norm_allow = {a.strip().lower().rstrip(".") for a in allowlist if a and a.strip()}
    if host in norm_allow:
        return (True, None)
    for pattern in norm_allow:
        if pattern.startswith("*.") and host.endswith(pattern[1:]):
            return (True, None)
    return (False, "blocked_host")


def validate_timeout_s(timeout_s: float, *, max_timeout_s: float = 600.0) -> float:
    """Validate bounded timeout for external/remote calls (fail-closed)."""
    if not isinstance(timeout_s, (int, float)) or timeout_s <= 0 or timeout_s > max_timeout_s:
        raise RemoteModeError(f"invalid timeout_s={timeout_s!r}; expected (0, {max_timeout_s}]")
    return float(timeout_s)


@dataclass(frozen=True)
class RemoteModeConfig:
    enabled: bool = False
    bind_host: str = "127.0.0.1"
    bind_port: int = 0
    permission_mode: str = "ask"  # read_only | ask | full (careful/ultra mapping)
    require_confirmation: bool = True
    host_id: str = "local"
    outbound_allowlist: frozenset[str] = frozenset()
    timeout_s: float = 60.0


class RemoteModeController:
    """Stateful opt-in controller enforcing explicit confirmation & zero permission bypass."""

    def __init__(self, cfg: RemoteModeConfig, *, owner_secret_token: str) -> None:
        self.cfg = cfg
        self._owner_secret = owner_secret_token
        self._confirmed = False
        self._active = False

    @property
    def is_active(self) -> bool:
        return self._active

    def start(self, *, confirmation_token: str) -> None:
        if not self.cfg.enabled:
            raise RemoteModeError("remote mode is disabled (opt-in required)")
        if self.cfg.bind_host not in ("127.0.0.1", "localhost", "::1"):
            raise RemoteModeError(f"remote mode restricts bind_host to loopback, got {self.cfg.bind_host!r}")
        if not self._owner_secret or not hmac.compare_digest(confirmation_token, self._owner_secret):
            raise RemoteModeError("explicit owner confirmation token mismatch")
        self._confirmed = True
        self._active = True

    def stop(self) -> None:
        self._active = False
        self._confirmed = False

    def authorize_action(
        self,
        action: Action,
        workspace: Path,
        *,
        owner_approved_action: bool = False,
    ) -> tuple[bool, str | None]:
        """Enforce exact safety boundaries — never bypasses secret, danger, or read-only checks."""
        if not self._active or not self._confirmed:
            raise RemoteModeError("remote mode is not active/confirmed")
        if self.cfg.permission_mode == "read_only" and action.type in ("write",):
            return (False, "read_only_mode")
        approval_mode = "ultra" if self.cfg.permission_mode == "full" else "careful"
        danger = danger_reason(action, workspace)
        secret = secret_reason(action, workspace)
        guard = guard_reason(action, workspace)
        ask = guard or needs_confirmation(approval_mode, action, danger, secret)
        if ask is not None and not owner_approved_action:
            return (False, ask)
        return (True, None)
