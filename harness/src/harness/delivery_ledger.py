"""Durable delivery ledger (`0600`) with ACK and `recovered` marker for crash-safe reports.

Pure Python standard library only.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any


class DeliveryLedger:
    """Append-safe JSONL delivery ledger with `0600` permissions and ACK tracking."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._records: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        if not self._path.exists() or self._path.is_symlink():
            return
        for raw_line in self._path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("delivery_id"), str):
                self._records[rec["delivery_id"]] = rec

    def _append_0600(self, record: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.is_symlink():
            raise ValueError(f"refusing to write delivery ledger symlink: {self._path}")
        flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(str(self._path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)

    def enqueue(self, delivery_id: str, payload_digest: str, *, source: str = "") -> dict[str, Any]:
        with self._lock:
            existing = self._records.get(delivery_id)
            if existing is not None:
                return dict(existing)
            rec = {
                "delivery_id": delivery_id,
                "payload_digest": payload_digest,
                "source": source,
                "status": "pending",
                "recovered": False,
                "ts": time.time(),
            }
            self._append_0600(rec)
            self._records[delivery_id] = rec
            return dict(rec)

    def ack(self, delivery_id: str, *, recovered: bool = False) -> dict[str, Any]:
        with self._lock:
            existing = self._records.get(delivery_id)
            if existing is None:
                raise ValueError(f"cannot ack unknown delivery_id: {delivery_id!r}")
            base = dict(existing)
            base["status"] = "acked"
            base["recovered"] = bool(recovered or base.get("recovered"))
            base["acked_at"] = time.time()
            self._append_0600(base)
            self._records[delivery_id] = base
            return dict(base)

    def pending(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._records.values() if r.get("status") != "acked"]

    def mark_all_pending_recovered(self) -> list[dict[str, Any]]:
        """Mark pending entries from a prior run as `recovered=True` so UI/caller can surface them."""
        recovered: list[dict[str, Any]] = []
        with self._lock:
            for did, rec in list(self._records.items()):
                if rec.get("status") != "acked" and not rec.get("recovered"):
                    updated = dict(rec)
                    updated["recovered"] = True
                    self._append_0600(updated)
                    self._records[did] = updated
                    recovered.append(dict(updated))
        return recovered


__all__ = ["DeliveryLedger"]
