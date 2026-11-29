"""Target-issued execution policy: POLICY-1 and POLICY-2 of the verified spec."""

from __future__ import annotations

import hashlib
import json
import re
from contextvars import ContextVar, Token
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Optional

POLICY_VERSION = 1
MAX_POLICY_TOOLSETS = 128
MAX_POLICY_ITERATIONS = (1 << 53) - 1
POLICY_FIELDS = frozenset(
    {"version", "target_profile", "enabled_toolsets", "approval_mode", "max_iterations", "policy_digest"}
)
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class RoomExecutionPolicyError(ValueError):
    """Malformed, stale, or non-current execution policy."""


def compact_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def policy_digest(unsigned: Mapping[str, Any]) -> str:
    return hashlib.sha256(compact_json(unsigned).encode("utf-8")).hexdigest()


def _identifier(value: Any, *, field: str) -> str:
    text = str(value or "").strip()
    if not text or not _IDENTIFIER.fullmatch(text):
        raise RoomExecutionPolicyError(f"{field} is invalid")
    return text


@dataclass(frozen=True)
class RoomExecutionPolicy:
    version: int
    target_profile: str
    enabled_toolsets: tuple[str, ...]
    approval_mode: str
    max_iterations: int
    policy_digest: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "RoomExecutionPolicy":
        if not isinstance(value, Mapping) or set(value) != POLICY_FIELDS:
            raise RoomExecutionPolicyError("execution policy fields are invalid")
        if value["version"] != POLICY_VERSION:
            raise RoomExecutionPolicyError("execution policy version is unsupported")
        profile = _identifier(value["target_profile"], field="target_profile")
        raw_toolsets = value["enabled_toolsets"]
        if not isinstance(raw_toolsets, list) or not 1 <= len(raw_toolsets) <= MAX_POLICY_TOOLSETS:
            raise RoomExecutionPolicyError("enabled_toolsets are invalid")
        toolsets = tuple(sorted(_identifier(item, field="enabled_toolset") for item in raw_toolsets))
        if len(set(toolsets)) != len(toolsets) or "bot_room" not in toolsets:
            raise RoomExecutionPolicyError("enabled_toolsets are invalid")
        approval_mode = str(value["approval_mode"] or "").strip().lower()
        if approval_mode not in {"manual", "smart", "off"}:
            raise RoomExecutionPolicyError("approval_mode is invalid")
        raw_limit = value["max_iterations"]
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not 1 <= raw_limit <= MAX_POLICY_ITERATIONS:
            raise RoomExecutionPolicyError("max_iterations is invalid")
        unsigned = {
            "version": POLICY_VERSION,
            "target_profile": profile,
            "enabled_toolsets": list(toolsets),
            "approval_mode": approval_mode,
            "max_iterations": raw_limit,
        }
        supplied = str(value["policy_digest"] or "").strip().lower()
        if supplied != policy_digest(unsigned):
            raise RoomExecutionPolicyError("policy_digest does not match the execution policy")
        return cls(
            version=POLICY_VERSION,
            target_profile=profile,
            enabled_toolsets=toolsets,
            approval_mode=approval_mode,
            max_iterations=raw_limit,
            policy_digest=supplied,
        )

    def as_mapping(self) -> dict[str, Any]:
        return {**asdict(self), "enabled_toolsets": list(self.enabled_toolsets)}


def build_policy(
    *,
    target_profile: str,
    enabled_toolsets: list[str],
    approval_mode: str = "manual",
    max_iterations: int = 20,
) -> dict[str, Any]:
    """Build a signed policy for the SERVED profile (never the launch profile)."""
    unsigned = {
        "version": POLICY_VERSION,
        "target_profile": _identifier(target_profile, field="target_profile"),
        "enabled_toolsets": sorted(set(enabled_toolsets) | {"bot_room"}),
        "approval_mode": approval_mode,
        "max_iterations": max_iterations,
    }
    value = {**unsigned, "policy_digest": policy_digest(unsigned)}
    return RoomExecutionPolicy.from_mapping(value).as_mapping()


_CURRENT: ContextVar[Optional[RoomExecutionPolicy]] = ContextVar("hermesrooms_policy", default=None)


def bind_policy(policy: RoomExecutionPolicy) -> Token:
    return _CURRENT.set(policy)


def reset_policy(token: Token) -> None:
    _CURRENT.reset(token)


def current_policy() -> RoomExecutionPolicy | None:
    return _CURRENT.get()
