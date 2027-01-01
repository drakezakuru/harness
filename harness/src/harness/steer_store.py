"""Durable local steer queue (`ENG-03` / `ENGINE-PLAN.md §5`).

Thread-safe between sidecar/REPL reader threads and AgentLoop execution thread.
Redacts secret substrings before appending, fsyncs every record, enforces capacity,
and separates durable `fetch` delivery from durable `applied` ACK.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.safety import redact

VALID_WIRE_KINDS = frozenset({"steer", "note", "goal"})


class SteerQueueFullError(RuntimeError):
    """Raised when active unapplied steer queue reaches capacity (`steer_queue_full`)."""


class SteerConflictError(ValueError):
    """Raised when `override_id` is reused with a different `(kind, text)` (`invalid_request`)."""


@dataclass(frozen=True)
class SteerItem:
    override_id: str
    kind: str  # "steer" | "goal"
    text: str


def _normalize_kind(kind: str) -> str:
    if kind not in VALID_WIRE_KINDS:
        raise ValueError(f"invalid steer kind: {kind!r}")
    return "goal" if kind == "goal" else "steer"


class SteerStore:
    """Append-only durable `steer.jsonl` store."""

    def __init__(self, session_dir: Path, *, max_pending: int = 32) -> None:
        self.session_dir = Path(session_dir)
        self.path = self.session_dir / "steer.jsonl"
        self.max_pending = int(max_pending)
        self._lock = threading.Lock()
        self._items_by_id: dict[str, SteerItem] = {}
        self._order: list[str] = []
        self._applied: set[str] = set()
        self.warnings: list[str] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        raw = self.path.read_bytes()
        if not raw:
            return
        ends_with_nl = raw.endswith(b"\n")
        lines = raw.splitlines()
        for idx, line_bytes in enumerate(lines):
            is_last = idx == len(lines) - 1
            if not line_bytes.strip():
                continue
            try:
                if is_last and not ends_with_nl:
                    raise ValueError("incomplete trailing line without newline")
                rec = json.loads(line_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                if is_last:
                    self.warnings.append(f"truncated steer record ignored: {type(exc).__name__}")
                    break
                raise ValueError(f"corrupt steer record at line {idx + 1}") from exc
            if not isinstance(rec, dict):
                continue
            op = rec.get("op")
            if op == "submit":
                oid = str(rec["override_id"])
                kind = _normalize_kind(str(rec["kind"]))
                text = str(rec["text"])
                if oid not in self._items_by_id:
                    self._items_by_id[oid] = SteerItem(override_id=oid, kind=kind, text=text)
                    self._order.append(oid)
            elif op == "ack":
                for oid in rec.get("override_ids") or []:
                    self._applied.add(str(oid))

    def _append_record(self, payload: dict[str, Any]) -> None:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

    def submit(self, override_id: str, kind: str, text: str) -> SteerItem:
        """Durably enqueue steer item (`fsync` before returning). Idempotent on same payload."""
        oid = str(override_id).strip()
        if not oid:
            raise SteerConflictError("invalid_request: empty override_id")
        norm_kind = _normalize_kind(kind)
        clean_text = redact(str(text)).strip()
        if not clean_text:
            raise SteerConflictError("invalid_request: empty steer text")
        with self._lock:
            existing = self._items_by_id.get(oid)
            if existing is not None:
                if (existing.kind, existing.text) != (norm_kind, clean_text):
                    raise SteerConflictError("invalid_request: override_id reused with different payload")
                return existing
            pending_count = sum(1 for x in self._order if x not in self._applied)
            if pending_count >= self.max_pending:
                raise SteerQueueFullError(f"steer_queue_full: limit {self.max_pending} reached")
            item = SteerItem(override_id=oid, kind=norm_kind, text=clean_text)
            ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            self._append_record({"op": "submit", "override_id": oid, "kind": norm_kind, "text": clean_text, "ts": ts})
            self._items_by_id[oid] = item
            self._order.append(oid)
            return item

    def pending(self) -> list[SteerItem]:
        with self._lock:
            return [self._items_by_id[oid] for oid in self._order if oid not in self._applied]

    def fetch(self) -> list[SteerItem]:
        return self.pending()

    def applied(self, override_ids: Sequence[str]) -> tuple[str, ...]:
        ids = [str(i) for i in override_ids if str(i)]
        if not ids:
            return ()
        with self._lock:
            fresh = list(dict.fromkeys(i for i in ids if i not in self._applied))
            if not fresh:
                return ()
            ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            self._append_record({"op": "ack", "override_ids": fresh, "ts": ts})
            self._applied.update(fresh)
            return tuple(fresh)


class LocalSteerTransport:
    """`SteerTransport` adapter backed by `SteerStore`."""

    def __init__(self, store: SteerStore, *, on_applied: Callable[[Sequence[str]], None] | None = None) -> None:
        self.store = store
        self._on_applied = on_applied
        self._notified: set[str] = set()

    def fetch(self) -> Sequence[SteerItem]:
        return self.store.fetch()

    def applied(self, override_ids: Sequence[str]) -> None:
        self.store.applied(override_ids)
        pending = list(dict.fromkeys(i for i in override_ids if i not in self._notified))
        if pending and self._on_applied is not None:
            self._on_applied(pending)
            self._notified.update(pending)
