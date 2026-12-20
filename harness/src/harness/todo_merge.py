"""Smart TODO list merge: never silently drop open items when an agent sends a shorter list.

Open items (`pending`, `in_progress`, `blocked`) remain until explicitly marked
`done`/`completed` or `cancelled`/`skipped`. Pure Python standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_CLOSED_STATUSES = frozenset({"done", "completed", "cancelled", "canceled", "skipped", "failed"})
_ID_KEYS = ("id", "key", "title", "content", "text")


def _item_key(item: Mapping[str, Any]) -> str:
    for key in _ID_KEYS:
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def _status_of(item: Mapping[str, Any]) -> str:
    raw = item.get("status", "pending")
    return str(raw).strip().lower() if raw is not None else "pending"


def merge_todos(
    existing: Sequence[Mapping[str, Any]],
    incoming: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Merge *incoming* TODO items into *existing* without dropping open items."""
    merged: list[dict[str, Any]] = []
    index_by_key: dict[str, int] = {}

    for raw in existing:
        item = dict(raw)
        key = _item_key(item)
        if key and key in index_by_key:
            merged[index_by_key[key]] = item
            continue
        if key:
            index_by_key[key] = len(merged)
        merged.append(item)

    for raw in incoming:
        item = dict(raw)
        key = _item_key(item)
        if key and key in index_by_key:
            merged[index_by_key[key]] = item
            continue
        if key:
            index_by_key[key] = len(merged)
        merged.append(item)

    return merged


def dropped_open_items(
    existing: Sequence[Mapping[str, Any]],
    incoming: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return open items present in *existing* that were omitted from *incoming*."""
    incoming_keys = {_item_key(item) for item in incoming if _item_key(item)}
    kept: list[dict[str, Any]] = []
    for raw in existing:
        key = _item_key(raw)
        if not key or key in incoming_keys:
            continue
        if _status_of(raw) not in _CLOSED_STATUSES:
            kept.append(dict(raw))
    return kept


__all__ = ["dropped_open_items", "merge_todos"]
