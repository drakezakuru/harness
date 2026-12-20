"""VPS env snapshot, fail-closed SSH Takeover, interactive terminal handover (`ctrl+t`), and one-time pair links.

Pure Python standard library only. File name avoids `remote_` prefix per wheel contract.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class VpsEnvSnapshot:
    host_id: str
    cwd: str
    os_name: str
    python_version: str
    captured_ts: float


def capture_env_snapshot(host_id: str, cwd: str, os_name: str, python_version: str) -> VpsEnvSnapshot:
    if not host_id or " " in host_id:
        raise ValueError(f"invalid host_id: {host_id!r}")
    return VpsEnvSnapshot(
        host_id=host_id,
        cwd=cwd,
        os_name=os_name,
        python_version=python_version,
        captured_ts=time.time(),
    )


def plan_ssh_takeover(*, host_id: str, host_verified: bool, tty_available: bool) -> dict[str, object]:
    """Fail-closed SSH Takeover planner with interactive terminal handover (`ctrl+t`)."""
    if not host_id or not host_verified:
        return {"ok": False, "reason": "host_not_verified"}
    if not tty_available:
        return {"ok": False, "reason": "tty_unavailable"}
    return {
        "ok": True,
        "host_id": host_id,
        "handover_key": "ctrl+t",
        "mode": "interactive_takeover",
    }


@dataclass
class PairLinkRecord:
    link_id: str
    token_hash: str
    expires_ts: float
    used: bool = False
    revoked: bool = False


class PairLinkRegistry:
    """One-time, TTL-bound, revocable pairing links storing only SHA-256 token hashes."""

    def __init__(self) -> None:
        self._links: dict[str, PairLinkRecord] = {}

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create(self, *, ttl_s: float = 300.0, now_ts: float | None = None) -> tuple[str, str]:
        if ttl_s <= 0:
            raise ValueError("pair link TTL must be positive")
        ts = time.time() if now_ts is None else now_ts
        link_id = f"pair-{secrets.token_hex(6)}"
        token = secrets.token_urlsafe(24)
        self._links[link_id] = PairLinkRecord(
            link_id=link_id,
            token_hash=self._hash_token(token),
            expires_ts=ts + ttl_s,
        )
        return link_id, token

    def consume(self, link_id: str, token: str, *, now_ts: float | None = None) -> tuple[bool, str]:
        ts = time.time() if now_ts is None else now_ts
        rec = self._links.get(link_id)
        if rec is None:
            return False, "not_found"
        if rec.revoked:
            return False, "revoked"
        if rec.used:
            return False, "already_used"
        if ts > rec.expires_ts:
            return False, "expired"
        if not secrets.compare_digest(rec.token_hash, self._hash_token(token)):
            return False, "invalid_token"
        rec.used = True
        return True, "ok"

    def revoke(self, link_id: str) -> bool:
        rec = self._links.get(link_id)
        if rec is None:
            return False
        rec.revoked = True
        return True


def build_takeover_command(env: Mapping[str, str]) -> list[str]:
    """Build sanitized handover command metadata without copying secret env vars."""
    safe_keys = ("TERM", "LANG", "LC_ALL")
    return [f"{k}={env[k]}" for k in safe_keys if k in env]


__all__ = [
    "PairLinkRecord",
    "PairLinkRegistry",
    "VpsEnvSnapshot",
    "build_takeover_command",
    "capture_env_snapshot",
    "plan_ssh_takeover",
]
