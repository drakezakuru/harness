"""H08-S09-08: Clean-room per-session SecretManager with opaque placeholders.

Isolates raw credential values from the model context:
* Values are registered behind opaque placeholder tokens (prefix + name + hex id).
* Placeholders are resolved to raw values only at the host execution boundary.
* Tool outputs are scrubbed so any occurrence of a raw value is replaced
  back with its placeholder before returning to the model.
* Session teardown wipes all stored entries and closes the manager.

Pure Python standard library only.
"""

from __future__ import annotations

import re
import secrets
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_PLACEHOLDER_PREFIX = "{{" + "SECRET" + ":"
_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PLACEHOLDER_RE = re.compile(
    re.escape(_PLACEHOLDER_PREFIX) + r"([A-Za-z0-9][A-Za-z0-9_.-]{0,63}):([0-9a-f]{8,32})\}\}"
)


from .secret_tags import ApprovalHook, SecretMasker, scrub_pairs


class SecretValidationError(ValueError):
    """Raised when a secret name or value violates validation rules."""


class SecretSessionClosedError(RuntimeError):
    """Raised when attempting to use a wiped/closed SecretManager session."""


@dataclass(frozen=True)
class SecretEntry:
    """Public metadata for a registered secret (never carries the raw value)."""

    name: str
    secret_id: str
    placeholder: str


class SecretManager:
    """Isolated per-session secret substitution and output-scrubbing store."""

    def __init__(self, *, session_id: str | None = None, approval: ApprovalHook | None = None) -> None:
        self._session_id = session_id or secrets.token_hex(8)
        self._lock = threading.RLock()
        self._closed = False
        self._bound = SecretMasker(approval)
        # placeholder -> raw secret value
        self._by_placeholder: dict[str, str] = {}
        # secret name -> SecretEntry
        self._by_name: dict[str, SecretEntry] = {}

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_placeholder)

    def __repr__(self) -> str:
        with self._lock:
            state = "closed" if self._closed else "active"
            count = len(self._by_placeholder)
        return f"SecretManager(session_id={self._session_id!r}, secrets={count}, state={state!r})"

    def __str__(self) -> str:
        return repr(self)

    def __enter__(self) -> SecretManager:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.wipe()

    def _ensure_open(self) -> None:
        if self._closed:
            raise SecretSessionClosedError(f"secret session {self._session_id!r} is wiped/closed")

    def register(self, name: str, raw_value: str) -> str:
        """Register *raw_value* under *name* and return its opaque placeholder."""
        if not isinstance(name, str) or _SECRET_NAME_RE.fullmatch(name) is None:
            raise SecretValidationError("secret name must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
        if not isinstance(raw_value, str) or not raw_value:
            raise SecretValidationError("secret value must be a non-empty string")
        with self._lock:
            self._ensure_open()
            existing = self._by_name.get(name)
            if existing is not None:
                # Re-registering updates the raw value behind a fresh opaque id.
                self._by_placeholder.pop(existing.placeholder, None)
            secret_id = secrets.token_hex(6)
            placeholder = f"{{{{SECRET:{name}:{secret_id}}}}}"
            entry = SecretEntry(name=name, secret_id=secret_id, placeholder=placeholder)
            self._by_name[name] = entry
            self._by_placeholder[placeholder] = raw_value
            return placeholder

    def register_many(self, secrets_map: Mapping[str, str]) -> dict[str, str]:
        """Register multiple secrets and return ``{name: placeholder}``."""
        with self._lock:
            self._ensure_open()
            return {name: self.register(name, value) for name, value in secrets_map.items()}

    def placeholder_for(self, name: str) -> str | None:
        """Return the opaque placeholder for *name*, or ``None`` if unregistered."""
        with self._lock:
            if self._closed:
                return None
            entry = self._by_name.get(name)
            return entry.placeholder if entry is not None else None

    def entries(self) -> tuple[SecretEntry, ...]:
        """Return public metadata entries (never raw values)."""
        with self._lock:
            if self._closed:
                return ()
            return tuple(self._by_name.values())

    def resolve_text(self, text: str) -> str:
        """Host-boundary resolution: replace registered placeholders with raw values."""
        if not isinstance(text, str):
            raise SecretValidationError("resolve_text expects a string")
        with self._lock:
            self._ensure_open()
            if not self._by_placeholder or "{{SECRET:" not in text:
                return text
            mapping = dict(self._by_placeholder)

        def _replace(match: re.Match[str]) -> str:
            token = match.group(0)
            return mapping.get(token, token)

        return _PLACEHOLDER_RE.sub(_replace, text)

    def resolve_mapping(self, values: Mapping[str, str]) -> dict[str, str]:
        """Resolve placeholders in a string-to-string mapping (e.g. env/headers)."""
        with self._lock:
            self._ensure_open()
            return {str(k): self.resolve_text(str(v)) for k, v in values.items()}

    def resolve_value(self, value: Any) -> Any:
        """Recursively resolve placeholders in strings, mappings, lists, and tuples."""
        with self._lock:
            self._ensure_open()
            if isinstance(value, str):
                return self.resolve_text(value)
            if isinstance(value, Mapping):
                return {k: self.resolve_value(v) for k, v in value.items()}
            if isinstance(value, list):
                return [self.resolve_value(item) for item in value]
            if isinstance(value, tuple):
                return tuple(self.resolve_value(item) for item in value)
            return value

    @property
    def bound_masker(self) -> SecretMasker:
        """Destination-bound mode for local tool boundaries, not generic resolve_value."""
        with self._lock:
            self._ensure_open()
            return self._bound

    def scrub_text(self, text: str) -> str:
        """Scrub any raw secret values from *text* back to their opaque placeholders."""
        if not isinstance(text, str):
            return text
        with self._lock:
            if self._closed:
                return text
            pairs = [(raw, token) for token, raw in self._by_placeholder.items()]
            return self._bound.scrub_text(scrub_pairs(text, pairs))

    def scrub_value(self, value: Any) -> Any:
        """Recursively scrub raw secret values from strings, mappings, lists, and tuples."""
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, Mapping):
            return {k: self.scrub_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.scrub_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.scrub_value(item) for item in value)
        return value

    def wipe(self) -> None:
        """Teardown the session: clear all secret mappings and mark session closed."""
        with self._lock:
            self._by_placeholder.clear()
            self._by_name.clear()
            self._bound.wipe()
            self._closed = True

    close = wipe


__all__ = [
    "SecretEntry",
    "SecretManager",
    "SecretSessionClosedError",
    "SecretValidationError",
]
