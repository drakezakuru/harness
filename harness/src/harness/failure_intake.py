"""Fingerprinted failure intake & dedup by stack-trace to avoid duplicate workers.

Pure Python standard library only.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

_LINE_NUM_RE = re.compile(r":\d+\b")
_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")
_WS_RE = re.compile(r"\s+")


def fingerprint_failure(error_type: str, trace_text: str) -> str:
    """Compute a stable SHA-256 fingerprint normalizing volatile line numbers and addresses."""
    norm = _ADDR_RE.sub("0xADDR", trace_text or "")
    norm = _LINE_NUM_RE.sub(":N", norm)
    norm = _WS_RE.sub(" ", norm).strip().lower()
    raw = f"{(error_type or '').strip().lower()}|{norm[-2000:]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class FailureRecord:
    fingerprint: str
    error_type: str
    count: int = 1
    worker_id: str | None = None


class FailureDeduplicator:
    """Tracks fingerprinted failures so retries do not spawn duplicate repair workers."""

    def __init__(self) -> None:
        self._records: dict[str, FailureRecord] = {}

    def intake(self, error_type: str, trace_text: str, *, worker_id: str | None = None) -> tuple[FailureRecord, bool]:
        """Return `(record, is_new)` for the normalized failure fingerprint."""
        fp = fingerprint_failure(error_type, trace_text)
        existing = self._records.get(fp)
        if existing is not None:
            existing.count += 1
            return existing, False
        rec = FailureRecord(fingerprint=fp, error_type=error_type, count=1, worker_id=worker_id)
        self._records[fp] = rec
        return rec, True

    def records(self) -> list[FailureRecord]:
        return list(self._records.values())


__all__ = ["FailureDeduplicator", "FailureRecord", "fingerprint_failure"]
