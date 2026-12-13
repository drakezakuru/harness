"""Typed public desktop resource profile; the owner API is the only authority."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID


LIMIT_BOUNDS = {"tasks_max": (32, 1024), "memory_max_mib": (512, 6144), "cpu_quota_percent": (25, 400)}
MAX_REVISION = 9_223_372_036_854_775_807


def revision(value: Any) -> str:
    if (type(value) is not str or re.fullmatch(r"[1-9][0-9]{0,18}", value) is None
            or int(value) > MAX_REVISION):
        raise ValueError("invalid revision")
    return value


def command_id(value: Any) -> str:
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValueError("invalid command UUID") from None
    return value


def exact_object(value: Any, keys: set[str]) -> dict:
    if type(value) is not dict or set(value) != keys:
        raise ValueError("invalid object fields")
    return value


def bounded_int(value: Any, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("integer outside bounds")
    return value


def timestamp(value: Any, *, nullable: bool = True) -> Any:
    if value is None and nullable:
        return None
    if type(value) is not str or len(value) > 40 or "T" not in value:
        raise ValueError("invalid UTC timestamp")
    try:
        if datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset() != timedelta(0):
            raise ValueError
    except ValueError:
        raise ValueError("invalid UTC timestamp") from None
    return value


def limits(value: Any) -> dict:
    exact_object(value, set(LIMIT_BOUNDS))
    return {key: bounded_int(value[key], *bounds) for key, bounds in LIMIT_BOUNDS.items()}


def profile(value: Any) -> dict:
    exact_object(value, {"schema_version", "revision", "limits", "updated_at"})
    if value["schema_version"] != "0.2":
        raise ValueError("invalid schema")
    return {"schema_version": "0.2", "revision": revision(value["revision"]),
            "limits": limits(value["limits"]), "updated_at": timestamp(value["updated_at"])}


def update(expected_revision: str, identifier: str, value: Any) -> dict:
    return {"expected_revision": revision(expected_revision), "command_id": command_id(identifier), "limits": limits(value)}
