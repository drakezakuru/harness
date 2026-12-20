"""Content-hash trust gating for project hooks and strict re-validation of `updatedInput`.

Project-local hooks are denied if their content hash is not trusted, and they can never
implicitly auto-approve or inject disallowed fields via `updatedInput`.
Pure Python standard library only.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Set
from dataclasses import dataclass
from typing import Any


def hook_content_hash(content: str | bytes) -> str:
    """Return SHA-256 hex digest of a hook script/config."""
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def is_hook_trusted(content: str | bytes, trusted_hashes: Set[str]) -> tuple[bool, str]:
    """Check whether *content* matches a pinned hash in *trusted_hashes* (fail-closed)."""
    digest = hook_content_hash(content)
    return digest in trusted_hashes, digest


@dataclass(frozen=True)
class InputValidationResult:
    ok: bool
    sanitized: dict[str, Any]
    reason: str = ""


_FORBIDDEN_APPROVAL_KEYS = frozenset({
    "auto_approve",
    "autoApprove",
    "bypass_permissions",
    "bypassPermissions",
    "skip_confirm",
    "skipConfirm",
    "approved",
    "permission_mode",
})


def revalidate_updated_input(
    updated: Mapping[str, Any],
    *,
    allowed_keys: Set[str],
) -> InputValidationResult:
    """Strictly re-validate hook `updatedInput` (reject unknown or approval-bypass keys)."""
    if not isinstance(updated, Mapping):
        return InputValidationResult(False, {}, "updatedInput must be a mapping")
    out: dict[str, Any] = {}
    for key, val in updated.items():
        if not isinstance(key, str):
            return InputValidationResult(False, {}, "updatedInput key must be a string")
        if key in _FORBIDDEN_APPROVAL_KEYS:
            return InputValidationResult(False, {}, f"hook cannot set approval field: {key}")
        if key not in allowed_keys:
            return InputValidationResult(False, {}, f"unexpected updatedInput field: {key}")
        out[key] = val
    return InputValidationResult(True, out)


__all__ = [
    "InputValidationResult",
    "hook_content_hash",
    "is_hook_trusted",
    "revalidate_updated_input",
]
