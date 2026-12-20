"""Incremental delta review & anti-reward-hacking failure taxonomy for Persistent Reviewer.

Tags: `bug` | `security` | `architecture` | `fyi`.
Failure taxonomy: `behavioral` | `environment` | `reward-hacking`.
Pure Python standard library only.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .bugfix_spec import BugfixSpec

REVIEW_TAGS = frozenset({"bug", "security", "architecture", "fyi"})
FAILURE_TAXONOMY = frozenset({"behavioral", "environment", "reward-hacking"})

_WEAKENED_TEST_RE = re.compile(
    r"^\+.*(?:\bpytest\.mark\.skip\b|\b\.skip\(|\bassert\s+True\b|\bxfail\b|\bexpect\(true\)\.toBe\(true\))",
    re.MULTILINE | re.IGNORECASE,
)
_HARDCODE_ENV_RE = re.compile(
    r"\b(?:ConnectionRefusedError|ModuleNotFoundError|PermissionError|FileNotFoundError|ENOSPC|ENOMEM)\b"
)


@dataclass(frozen=True)
class DeltaReviewFinding:
    tag: str
    path: str
    message: str
    taxonomy: str = "behavioral"


class DeltaReviewTracker:
    """Computes incremental file digests so background Reviewer only re-reviews changed deltas."""

    def __init__(self) -> None:
        self._last_digests: dict[str, str] = {}

    def compute_delta(self, file_contents: Mapping[str, str | bytes]) -> list[str]:
        changed: list[str] = []
        for path, content in sorted(file_contents.items()):
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            digest = hashlib.sha256(data).hexdigest()
            if self._last_digests.get(path) != digest:
                changed.append(path)
                self._last_digests[path] = digest
        return changed


def classify_failure(diff_text: str, error_text: str = "") -> str:
    """Classify a failure/diff into `reward-hacking`, `environment`, or `behavioral`."""
    if _WEAKENED_TEST_RE.search(diff_text or ""):
        return "reward-hacking"
    if _HARDCODE_ENV_RE.search(error_text or ""):
        return "environment"
    return "behavioral"


def build_reviewer_context(
    *,
    goal: str,
    delta_files: Sequence[str],
    diff_text: str,
    bugfix_spec: BugfixSpec | None = None,
) -> dict[str, object]:
    """Assemble compact read-only Reviewer context including optional Bugfix Spec Trio."""
    findings: list[DeltaReviewFinding] = []
    if _WEAKENED_TEST_RE.search(diff_text or ""):
        findings.append(DeltaReviewFinding(
            tag="bug",
            path="",
            message="Possible weakened test assertion or skipped test detected in diff.",
            taxonomy="reward-hacking",
        ))
    return {
        "goal": goal[:1000],
        "delta_files": list(delta_files),
        "bugfix_spec": bugfix_spec.to_dict() if bugfix_spec is not None else None,
        "auto_findings": [
            {"tag": f.tag, "path": f.path, "message": f.message, "taxonomy": f.taxonomy}
            for f in findings
        ],
    }


__all__ = [
    "FAILURE_TAXONOMY",
    "REVIEW_TAGS",
    "DeltaReviewFinding",
    "DeltaReviewTracker",
    "build_reviewer_context",
    "classify_failure",
]
