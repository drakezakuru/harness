"""Bounded execution policy/settings and sanitized model catalog parsing."""

from __future__ import annotations

import json
import re
from typing import Any

from harness.desktop_resources import bounded_int, command_id, exact_object, revision, timestamp

MAX_SETTINGS_BYTES = 64 * 1024
SETTING_BOUNDS = {"context_tokens": (32000, 1000000), "primary_attempts": (1, 10), "fallback_attempts": (0, 5)}


def model_ref(value: Any) -> str:
    if type(value) is not str or re.fullmatch(r"(?:zb|own)/[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}", value) is None:
        raise ValueError("invalid model reference")
    return value


def settings(value: Any) -> dict:
    exact_object(value, {*SETTING_BOUNDS, "auto_compact", "autopilots"})
    result = {key: bounded_int(value[key], *bounds) for key, bounds in SETTING_BOUNDS.items()}
    if type(value["auto_compact"]) is not bool:
        raise ValueError("auto_compact must be boolean")
    pilots = exact_object(value["autopilots"], {"panel", "harness"})
    copied = {}
    for name in ("panel", "harness"):
        lane = exact_object(pilots[name], {"primary_model", "fallback_models"})
        primary = model_ref(lane["primary_model"])
        fallback = lane["fallback_models"]
        if type(fallback) is not list or len(fallback) > 5:
            raise ValueError("invalid fallback list")
        fallback = [model_ref(ref) for ref in fallback]
        if len(set([primary, *fallback])) != len(fallback) + 1:
            raise ValueError("duplicate model reference")
        copied[name] = {"primary_model": primary, "fallback_models": fallback}
    return {**result, "auto_compact": value["auto_compact"], "autopilots": copied}


def settings_json(text: str) -> dict:
    if len(text.encode("utf-8")) > MAX_SETTINGS_BYTES:
        raise ValueError("settings JSON too large")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def constant(_):
        raise ValueError("invalid JSON constant")

    try:
        return settings(json.loads(text, object_pairs_hook=pairs, parse_constant=constant))
    except (ValueError, RecursionError, UnicodeError):
        raise ValueError("invalid settings JSON") from None


def policy(value: Any) -> dict:
    exact_object(value, {"schema_version", "revision", "settings", "updated_at"})
    if value["schema_version"] != "0.2":
        raise ValueError("invalid schema")
    return {"schema_version": "0.2", "revision": revision(value["revision"]),
            "settings": settings(value["settings"]), "updated_at": timestamp(value["updated_at"])}


def update(expected_revision: str, identifier: str, value: Any) -> dict:
    # Selection membership is checked by the owner API AFTER exact replay. A
    # catalog preflight would incorrectly prevent replay after catalog changes.
    return {"expected_revision": revision(expected_revision), "command_id": command_id(identifier), "settings": settings(value)}


def models(value: Any) -> dict:
    exact_object(value, {"schema_version", "models", "updated_at"})
    if value["schema_version"] != "0.2" or type(value["models"]) is not list or len(value["models"]) > 10000:
        raise ValueError("invalid model catalog")
    result, seen = [], set()
    for item in value["models"]:
        exact_object(item, {"ref", "registered", "declared", "selectable", "available", "context_tokens", "output_tokens"})
        ref = model_ref(item["ref"])
        if ref in seen or any(type(item[k]) is not bool for k in ("registered", "declared", "selectable")):
            raise ValueError("invalid model catalog")
        if item["available"] is not None:
            raise ValueError("availability must be unknown")
        for key in ("context_tokens", "output_tokens"):
            if item[key] is not None:
                bounded_int(item[key], 1, 100000000)
        seen.add(ref)
        result.append(dict(item))
    return {"schema_version": "0.2", "models": result, "updated_at": timestamp(value["updated_at"], nullable=False)}
