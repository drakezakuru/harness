"""Skip LLM when unchanged: hash-based check for repeated verification/review passes (A20).

Pure Python standard library only.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping


class UnchangedCache:
    """Tracks the last observed digest per check key to avoid redundant LLM calls."""

    def __init__(self) -> None:
        self._digests: dict[str, str] = {}

    @staticmethod
    def digest_inputs(parts: Mapping[str, str | bytes]) -> str:
        h = hashlib.sha256()
        for key in sorted(parts):
            h.update(key.encode("utf-8"))
            h.update(b"\x00")
            val = parts[key]
            h.update(val if isinstance(val, bytes) else val.encode("utf-8"))
            h.update(b"\x00")
        return h.hexdigest()

    def should_skip(self, key: str, parts: Mapping[str, str | bytes]) -> tuple[bool, str]:
        """Return `(skip, digest)` — True if inputs match the last recorded digest for *key*."""
        digest = self.digest_inputs(parts)
        prev = self._digests.get(key)
        if prev == digest:
            return True, digest
        self._digests[key] = digest
        return False, digest

    def invalidate(self, key: str) -> None:
        self._digests.pop(key, None)


__all__ = ["UnchangedCache"]
