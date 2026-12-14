"""Destination-bound ephemeral secret masking.

Secrets are replaced in model context by HMAC-SHA256 tags derived from a random
per-process key that is never persisted. A tag is restored to the real value
locally, only immediately before tool execution, only for the destination
(host/tool) it was bound to, and only after a human-approval callback allows it.
Without an approval callback the restore fails closed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
from typing import Any, Callable

ApprovalHook = Callable[[str, str, str], bool]  # (tag, destination, tool) -> approved

_TAG_RE = re.compile(r"\[\[SQX:([0-9a-f]{16})\]\]")


def scrub_pairs(text: str, pairs: list[tuple[str, str]]) -> str:
    """Mask registered literals in one pass without rewriting emitted tags."""
    substitutions = {raw: replacement for raw, replacement in pairs if raw}
    if not substitutions:
        return text
    pattern = re.compile("|".join(re.escape(raw) for raw in sorted(substitutions, key=len, reverse=True)))
    return pattern.sub(lambda match: substitutions[match.group(0)], text)


class RestoreRefused(Exception):
    """Raised when a tag cannot be restored (unknown, wrong destination, or unapproved)."""


class SecretMasker:
    def __init__(self, approval: ApprovalHook | None = None, *, require_approval: bool = True) -> None:
        self._key = os.urandom(32)  # memory only, never written anywhere
        self._approval = approval
        self._require_approval = require_approval
        self._vault: dict[str, tuple[str, str, str]] = {}  # tag -> (secret, destination, tool)
        self._lock = threading.Lock()

    def _tag(self, secret: str, destination: str, tool: str) -> str:
        msg = "\x00".join((destination, tool, secret)).encode("utf-8")
        return "[[SQX:" + hmac.new(self._key, msg, hashlib.sha256).hexdigest()[:16] + "]]"

    def mask(self, secret: str, *, destination: str, tool: str = "") -> str:
        """Register ``secret`` bound to destination/tool and return its stand-in tag."""
        if not secret:
            raise ValueError("secret must be non-empty")
        if not destination:
            raise ValueError("destination must be non-empty")
        tag = self._tag(secret, destination, tool)
        with self._lock:
            self._vault[tag] = (secret, destination, tool)
        return tag

    def mask_text(
        self,
        text: str,
        *,
        destination: str | None = None,
        tool: str | None = None,
    ) -> str:
        """Replace registered secrets in ``text`` with their tags (for model context)."""
        with self._lock:
            items = sorted(self._vault.items(), key=lambda kv: -len(kv[1][0]))
        return scrub_pairs(text, [
            (secret, tag) for tag, (secret, dest, bound_tool) in items
            if (destination is None or hmac.compare_digest(dest.encode(), destination.encode()))
            and (tool is None or hmac.compare_digest(bound_tool.encode(), tool.encode()))
        ])

    def restore(self, text: str, *, destination: str, tool: str = "") -> str:
        """Restore tags just before tool execution. Refuses on any mismatch."""
        def sub(m: re.Match[str]) -> str:
            tag = m.group(0)
            with self._lock:
                entry = self._vault.get(tag)
            if entry is None:
                raise RestoreRefused("unknown tag")
            secret, dest, bound_tool = entry
            if not (hmac.compare_digest(dest.encode(), destination.encode()) and hmac.compare_digest(bound_tool.encode(), tool.encode())):
                raise RestoreRefused("destination mismatch")
            if self._require_approval:
                if self._approval is None:
                    raise RestoreRefused("no approval hook (fail-closed)")
                try:
                    ok = self._approval(tag, destination, tool)
                except Exception as exc:  # fail closed
                    raise RestoreRefused("approval hook failed") from exc
                if ok is not True:
                    raise RestoreRefused("approval denied")
            return secret
        return _TAG_RE.sub(sub, text)

    def restore_args(self, payload: Any, *, destination: str, tool: str = "") -> Any:
        """Recursively restore tags in nested tool arguments just before execution."""
        if isinstance(payload, str):
            return self.restore(payload, destination=destination, tool=tool)
        if isinstance(payload, dict):
            return {k: self.restore_args(v, destination=destination, tool=tool) for k, v in payload.items()}
        if isinstance(payload, list):
            return [self.restore_args(v, destination=destination, tool=tool) for v in payload]
        if isinstance(payload, tuple):
            return tuple(self.restore_args(v, destination=destination, tool=tool) for v in payload)
        return payload

    def scrub_text(self, text: str) -> str:
        return self.mask_text(text)

    def wipe(self) -> None:
        self.clear()

    def clear(self) -> None:
        with self._lock:
            self._vault.clear()
