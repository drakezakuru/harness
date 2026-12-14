"""Adapt edit-tool hints and schemas to the active model family (string match on model id)."""

from __future__ import annotations

import re
from typing import Any

_FAMILIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("claude", re.compile(r"claude|anthropic|sonnet|opus|haiku")),
    ("gpt", re.compile(r"gpt|codex|openai|(?:^|[-_/:.])o[134](?:$|[-_/:.])")),
    ("gemini", re.compile(r"gemini|gemma")),
    ("qwen", re.compile(r"qwen|qwq")),
    ("deepseek", re.compile(r"deepseek")),
    ("llama", re.compile(r"llama")),
)

_HINTS = {
    "claude": "Use exact-match string replacement edits; include enough surrounding lines to be unique.",
    "gpt": "Prefer patch-style edits with explicit context lines; keep hunks small.",
    "gemini": "Use search/replace edits; quote the old text exactly, preserving whitespace.",
    "qwen": "Use small search/replace blocks; copy the old text verbatim.",
    "deepseek": "Use search/replace blocks; copy the old text verbatim and keep edits minimal.",
    "llama": "Use small search/replace blocks; repeat the old text verbatim.",
    "default": "Use exact search/replace edits; the old text must match the file verbatim.",
}
_STYLE = {
    "claude": "string_replace",
    "gpt": "patch",
    "gemini": "search_replace",
    "qwen": "search_replace",
    "deepseek": "search_replace",
    "llama": "search_replace",
    "default": "search_replace",
}


def model_family(model_id: str) -> str:
    low = (model_id or "").lower()
    for family, pattern in _FAMILIES:
        if pattern.search(low):
            return family
    return "default"


def edit_hint(model_id: str) -> str:
    return _HINTS[model_family(model_id)]


def edit_style(model_id: str) -> str:
    return _STYLE[model_family(model_id)]


def adapt_schema(schema: dict[str, Any], model_id: str) -> dict[str, Any]:
    """Return a copy of an edit tool schema with the family hint appended to its description."""
    out = dict(schema)
    hint = edit_hint(model_id)
    base = str(out.get("description", "")).rstrip()
    out["description"] = base if hint in base else (base + " " + hint).strip()
    out["x_edit_style"] = edit_style(model_id)
    return out
