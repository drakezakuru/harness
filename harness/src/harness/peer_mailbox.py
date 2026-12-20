"""Scoped peer mailboxes (`0600`) isolated strictly to participants of one task.

Pure Python standard library only.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any


class MailboxAccessError(PermissionError):
    """Raised when a worker outside a task scope attempts mailbox access."""


class PeerMailbox:
    """Task-scoped JSONL mailbox persisted with `0600` permissions."""

    def __init__(self, root_dir: Path | str, task_id: str, participants: Sequence[str]) -> None:
        self.task_id = task_id
        self._participants = frozenset(participants)
        if not self._participants:
            raise ValueError("PeerMailbox requires at least one participant")
        self._dir = Path(root_dir) / task_id
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        self._lock = threading.Lock()

    def _check_member(self, worker_id: str) -> None:
        if worker_id not in self._participants:
            raise MailboxAccessError(f"worker {worker_id!r} is not a participant of task {self.task_id!r}")

    def _inbox_path(self, recipient: str) -> Path:
        safe = recipient.replace("/", "_").replace("..", "_")
        return self._dir / f"{safe}.jsonl"

    def send(self, sender: str, recipient: str, body: str, *, kind: str = "note") -> dict[str, Any]:
        self._check_member(sender)
        self._check_member(recipient)
        record = {
            "task_id": self.task_id,
            "sender": sender,
            "recipient": recipient,
            "kind": kind,
            "body": body,
            "ts": time.time(),
        }
        path = self._inbox_path(recipient)
        with self._lock:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
        return record

    def read(self, worker_id: str) -> list[dict[str, Any]]:
        self._check_member(worker_id)
        path = self._inbox_path(worker_id)
        if not path.exists():
            return []
        with self._lock:
            lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    @property
    def inbox_dir(self) -> Path:
        return self._dir


__all__ = ["MailboxAccessError", "PeerMailbox"]
