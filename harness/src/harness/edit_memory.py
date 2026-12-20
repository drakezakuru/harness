"""Owner edit memory ('before -> after') promoted only after >= 2 distinct chats.

Stored as `0600` JSON with view and delete APIs. Pure Python standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MIN_DISTINCT_CHATS = 2


def _pair_key(before: str, after: str) -> str:
    raw = f"{before.strip()}\x00{after.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class EditPattern:
    id: str
    before: str
    after: str
    context: str
    chat_ids: list[str] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)

    @property
    def promoted(self) -> bool:
        return len(set(self.chat_ids)) >= MIN_DISTINCT_CHATS

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "before": self.before,
            "after": self.after,
            "context": self.context,
            "chat_ids": sorted(set(self.chat_ids)),
            "promoted": self.promoted,
            "updated_at": self.updated_at,
        }


class OwnerEditMemory:
    """Tracks recurring owner corrections ('was -> became') across distinct chats."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else None
        self._patterns: dict[str, EditPattern] = {}
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists() or self._path.is_symlink():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            self._patterns[item["id"]] = EditPattern(
                id=str(item["id"]),
                before=str(item.get("before", "")),
                after=str(item.get("after", "")),
                context=str(item.get("context", "")),
                chat_ids=list(item.get("chat_ids", [])),
                updated_at=float(item.get("updated_at", time.time())),
            )

    def _save_0600(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.is_symlink():
            raise ValueError(f"refusing to write edit memory symlink: {self._path}")
        payload = json.dumps([p.to_dict() for p in self._patterns.values()], ensure_ascii=False, indent=2) + "\n"
        encoded = payload.encode("utf-8")
        flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(str(self._path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)

    def record(self, *, chat_id: str, before: str, after: str, context: str = "") -> EditPattern:
        b = (before or "").strip()
        a = (after or "").strip()
        if not chat_id or not b or not a or b == a:
            raise ValueError("record requires chat_id and distinct non-empty before/after values")
        pid = _pair_key(b, a)
        existing = self._patterns.get(pid)
        if existing is None:
            existing = EditPattern(id=pid, before=b, after=a, context=context[:300], chat_ids=[chat_id])
            self._patterns[pid] = existing
        else:
            if chat_id not in existing.chat_ids:
                existing.chat_ids.append(chat_id)
            if context:
                existing.context = context[:300]
            existing.updated_at = time.time()
        self._save_0600()
        return existing

    def list_all(self, *, promoted_only: bool = False) -> list[dict[str, Any]]:
        items = self._patterns.values()
        if promoted_only:
            items = [p for p in items if p.promoted]
        return [p.to_dict() for p in sorted(items, key=lambda x: x.updated_at, reverse=True)]

    def delete(self, pattern_id: str) -> bool:
        removed = self._patterns.pop(pattern_id, None) is not None
        if removed:
            self._save_0600()
        return removed


__all__ = ["MIN_DISTINCT_CHATS", "EditPattern", "OwnerEditMemory"]
