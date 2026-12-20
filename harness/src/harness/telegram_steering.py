"""Strict opt-in remote steering via Telegram (allowlist user_id, `0600` config, no PermissionCard bypass).

Pure Python standard library only.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


def _write_0600(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


class TelegramAccessError(PermissionError):
    """Raised when remote steering is disabled or sender is not allowlisted."""


@dataclass(frozen=True)
class TelegramSteeringConfig:
    enabled: bool = False
    allowlist_user_ids: frozenset[int] = frozenset()

    def save(self, path: Path | str) -> Path:
        target = Path(path)
        payload = {
            "enabled": bool(self.enabled),
            "allowlist_user_ids": sorted(self.allowlist_user_ids),
        }
        _write_0600(target, json.dumps(payload, indent=2))
        return target

    @classmethod
    def load(cls, path: Path | str) -> TelegramSteeringConfig:
        target = Path(path)
        mode = os.stat(target).st_mode & 0o777
        if mode & 0o077:
            raise PermissionError(f"Telegram steering config must be 0600, got {oct(mode)}")
        raw = json.loads(target.read_text(encoding="utf-8"))
        return cls(
            enabled=bool(raw.get("enabled", False)),
            allowlist_user_ids=frozenset(int(uid) for uid in raw.get("allowlist_user_ids", [])),
        )


def authorize_telegram_command(
    config: TelegramSteeringConfig,
    user_id: int,
    command: str,
) -> dict[str, object]:
    """Authorize a Telegram steering command without ever bypassing PermissionCard."""
    if not config.enabled:
        raise TelegramAccessError("telegram steering is disabled (strict opt-in)")
    if user_id not in config.allowlist_user_ids:
        raise TelegramAccessError(f"user_id {user_id} is not allowlisted")
    normalized = command.strip()
    if normalized.lower().startswith("/approve"):
        # PermissionCard approvals cannot be bypassed remotely via Telegram text.
        return {"ok": False, "reason": "permission_card_bypass_forbidden"}
    return {"ok": True, "user_id": user_id, "command": normalized}


__all__ = [
    "TelegramAccessError",
    "TelegramSteeringConfig",
    "authorize_telegram_command",
]
