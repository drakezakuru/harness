"""Named check presets and their client-side bounds.

This is the single catalog shared by the CLI parser, the TUI slash command and the owner API client. The server keeps
its own authoritative copy (``dontdo.guards.harness_operations.PRESETS`` and the wire DTO); the client validates first so
an invalid managed task is refused locally instead of being sent and rejected later.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime

CHECK_PRESETS: frozenset[str] = frozenset({"pytest", "typecheck", "test", "build", "git-status", "git-diff"})
GIT_PRESETS: frozenset[str] = frozenset({"git-status", "git-diff"})
MAX_CHECK_DEADLINE_S = 600
MAX_CLEANUP_KEEP = 100
_DIGEST64 = re.compile(r"[0-9a-f]{64}")


def preset_name(value: object) -> str:
    """A preset must be one of the six managed names; an unknown label is a local usage error."""
    if not isinstance(value, str) or value not in CHECK_PRESETS:
        raise ValueError("preset must be one of: " + ", ".join(sorted(CHECK_PRESETS)))
    return value


def deadline_s(value: object) -> int:
    """Deadline is a plain integer from 1 to MAX_CHECK_DEADLINE_S (bools are not integers here)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_CHECK_DEADLINE_S:
        raise ValueError(f"deadline_s must be an integer in 1..{MAX_CHECK_DEADLINE_S}")
    return value


def cleanup_keep(value: object) -> int:
    """Cleanup keeps 0..MAX_CLEANUP_KEEP newest items; anything else is refused before the preview is requested."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_CLEANUP_KEEP:
        raise ValueError(f"keep must be an integer in 0..{MAX_CLEANUP_KEEP}")
    return value


def cleanup_preview_identity(preview: object) -> tuple[str, str, str]:
    """The exact identity execute is allowed to consume: operation id, decimal revision and preview digest.

    A destructive command must not be sent for a half-formed preview: a non-decimal revision or a digest that is not
    64 lowercase hex bytes can never identify a stored preview, so such a call is refused locally.
    """
    if not isinstance(preview, Mapping):
        raise TypeError("preview must be a completed cleanup preview")
    operation_id, revision, observation = (preview.get("operation_id"), preview.get("revision"), preview.get("observation"))
    if not isinstance(operation_id, str) or not operation_id:
        raise ValueError("preview must carry an operation_id")
    if not isinstance(revision, str) or not revision.isdigit():
        raise ValueError("preview revision must be a decimal string")
    if not isinstance(observation, Mapping):
        raise TypeError("preview must carry an observation")
    digest = observation.get("digest")
    if not isinstance(digest, str) or _DIGEST64.fullmatch(digest) is None:
        raise ValueError("preview digest must be 64 lowercase hex characters")
    return operation_id, revision, digest


def observation_time(value: object) -> str:
    """A node metrics snapshot must carry a parseable, offset-aware ISO-8601 observation time, not merely a string.

    A time that cannot be parsed has no age, and a naive time has no unambiguous instant (the doctor's age
    calculation would depend on the local timezone). Neither is an observation instant the client may present.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("observation time must be a nonempty ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("observation time must be a parseable ISO-8601 timestamp") from None
    if parsed.tzinfo is None:
        raise ValueError("observation time must carry a UTC offset")
    return value
