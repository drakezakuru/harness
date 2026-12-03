"""Opt-in remote/local host mode (`LATE-02`).

Named `remote_mode.py` (never `server_mode.py` or a metrics HTTP endpoint).
Strictly opt-in (`enabled=False` by default), requires explicit owner confirmation,
and enforces identical secret/danger/permission-mode boundaries (no bypass).
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from pathlib import Path

from harness.actions import Action
from harness.safety import danger_reason, guard_reason, needs_confirmation, secret_reason


class RemoteModeError(PermissionError):
    """Remote mode opt-in, confirmation, or permission violation."""


@dataclass(frozen=True)
class RemoteModeConfig:
    enabled: bool = False
    bind_host: str = "127.0.0.1"
    bind_port: int = 0
    permission_mode: str = "ask"  # read_only | ask | full (careful/ultra mapping)
    require_confirmation: bool = True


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
