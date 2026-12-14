"""H08-S09-06: Truncated/malformed JSON diagnostic repair on a copy.

STRICT SCOPE (B29 & S139-12):
- Diagnostics ONLY: operates strictly on a copy of the raw payload and NEVER mutates
  the original string, NEVER executes repaired tool calls, and NEVER performs implicit
  non-streaming retries.
- Pinpoints which field/token was cut off and produces an accurate model hint.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*(?:```)?$", re.IGNORECASE | re.DOTALL)
_THINK_RE = re.compile(r"^(?:\s*<think>.*?</think>)+", re.IGNORECASE | re.DOTALL)
_INCOMPLETE_LITERALS: tuple[tuple[str, str], ...] = (
    ("true", "true"),
    ("false", "false"),
    ("null", "null"),
)


@dataclass(frozen=True)
class JsonRepairDiagnosis:
    """Diagnostic result of inspecting a possibly truncated/malformed JSON payload."""

    valid: bool
    repaired: bool
    repaired_text: str | None
    parsed: Any
    closed_tokens: tuple[str, ...]
    truncated_field: str | None
    intended_action: str | None
    error: str
    hint: str


def _strip_wrappers(raw: str) -> str:
    text = _THINK_RE.sub("", raw or "", count=1).strip()
    if text.startswith("```"):
        match = _FENCE_RE.fullmatch(text)
        if match is not None:
            text = match.group(1).strip()
    return text


def _scan_json_state(body: str) -> tuple[list[str], bool, bool, list[str], str | None]:
    """Scan `body` character by character to track open containers, string state, and key path.

    Returns ``(stack, in_string, trailing_escape, key_path, current_key)``.
    """
    stack: list[str] = []
    in_string = False
    escape = False
    string_buf: list[str] = []
    expecting_key_stack: list[bool] = []
    key_path: list[str] = []
    last_string: str | None = None
    last_string_was_key = False

    for ch in body:
        if in_string:
            if escape:
                string_buf.append(ch)
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
                token = "".join(string_buf)
                string_buf.clear()
                last_string = token
                if stack and stack[-1] == "{" and expecting_key_stack and expecting_key_stack[-1]:
                    last_string_was_key = True
                else:
                    last_string_was_key = False
            else:
                string_buf.append(ch)
            continue

        if ch == '"':
            in_string = True
            escape = False
            string_buf.clear()
        elif ch == "{":
            stack.append("{")
            expecting_key_stack.append(True)
        elif ch == "[":
            stack.append("[")
            expecting_key_stack.append(False)
        elif ch == ":":
            if stack and stack[-1] == "{" and last_string is not None and last_string_was_key:
                key_path.append(last_string)
                if expecting_key_stack:
                    expecting_key_stack[-1] = False
                last_string_was_key = False
        elif ch == ",":
            if stack and stack[-1] == "{":
                if key_path:
                    key_path.pop()
                if expecting_key_stack:
                    expecting_key_stack[-1] = True
            last_string_was_key = False
        elif ch == "}":
            if stack and stack[-1] == "{":
                stack.pop()
                if expecting_key_stack:
                    expecting_key_stack.pop()
                if key_path:
                    key_path.pop()
            last_string_was_key = False
        elif ch == "]":
            if stack and stack[-1] == "[":
                stack.pop()
                if expecting_key_stack:
                    expecting_key_stack.pop()
            last_string_was_key = False

    current_key = ".".join(key_path) if key_path else (last_string if last_string_was_key else None)
    return stack, in_string, escape, key_path, current_key


def repair_json_copy(raw: str) -> tuple[str, tuple[str, ...]]:
    """Repair unclosed quotes, trailing commas/colons, and unclosed brackets/braces in a copy.

    Never mutates `raw`; returns ``(repaired_copy, closed_tokens)``.
    """
    body = _strip_wrappers(raw)
    if not body:
        return body, ()

    stack, in_string, trailing_escape, _, _ = _scan_json_state(body)
    buf = body
    closed: list[str] = []

    if in_string:
        if trailing_escape and buf.endswith("\\"):
            buf = buf[:-1]
        buf += '"'
        closed.append('"')
    else:
        trimmed = buf.rstrip()
        # Complete truncated boolean/null literal at the end (e.g. `{"ok": tru`)
        lit_match = re.search(r"([a-z]+)$", trimmed)
        if lit_match is not None:
            frag = lit_match.group(1)
            for full, replacement in _INCOMPLETE_LITERALS:
                if full.startswith(frag) and frag != full:
                    trimmed = trimmed[: lit_match.start()] + replacement
                    closed.append(replacement[len(frag) :])
                    break
        # Handle dangling colon (`"key":`)
        if trimmed.endswith(":"):
            trimmed += " null"
            closed.append("null")
        # Handle dangling trailing comma (`{"a": 1,`)
        elif trimmed.endswith(","):
            trimmed = trimmed[:-1].rstrip()
        # Handle bare key without colon inside object (`{"a": 1, "b"`)
        elif stack and stack[-1] == "{" and re.search(r'"[^"\\]*"\s*$', trimmed):
            # Check whether this string is a key (preceded by { or ,)
            prefix = re.sub(r'"[^"\\]*"\s*$', "", trimmed).rstrip()
            if prefix.endswith("{") or prefix.endswith(","):
                trimmed += ": null"
                closed.append(": null")
        buf = trimmed

    # Close remaining open containers in reverse order
    for opener in reversed(stack):
        closer = "}" if opener == "{" else "]"
        buf += closer
        closed.append(closer)

    return buf, tuple(closed)


def diagnose_truncated_json(raw: str) -> JsonRepairDiagnosis:
    """Diagnose truncated or malformed JSON tool arguments on a copy without mutating `raw`."""
    body = _strip_wrappers(raw)
    if not body:
        return JsonRepairDiagnosis(
            valid=False,
            repaired=False,
            repaired_text=None,
            parsed=None,
            closed_tokens=(),
            truncated_field=None,
            intended_action=None,
            error="empty JSON payload",
            hint="JSON payload is empty; emit a single complete JSON object.",
        )

    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        orig_error = str(exc)
    else:
        action = parsed.get("action") if isinstance(parsed, dict) and isinstance(parsed.get("action"), str) else None
        return JsonRepairDiagnosis(
            valid=True,
            repaired=False,
            repaired_text=body,
            parsed=parsed,
            closed_tokens=(),
            truncated_field=None,
            intended_action=action,
            error="",
            hint="",
        )

    _, in_string, _, _, current_key = _scan_json_state(body)
    repaired_text, closed_tokens = repair_json_copy(body)

    repaired_obj: Any = None
    repaired_ok = False
    try:
        repaired_obj = json.loads(repaired_text)
        repaired_ok = True
    except json.JSONDecodeError:
        repaired_obj = None
        repaired_ok = False

    intended_action: str | None = None
    if isinstance(repaired_obj, dict) and isinstance(repaired_obj.get("action"), str):
        intended_action = repaired_obj["action"]
    else:
        m = re.search(r'"action"\s*:\s*"([a-zA-Z0-9_.-]+)"', body)
        if m is not None:
            intended_action = m.group(1)

    parts: list[str] = []
    if intended_action:
        parts.append(f"action `{intended_action}`")
    if current_key:
        parts.append(f"field `{current_key}`")
    if in_string:
        parts.append("unclosed string literal")
    if closed_tokens:
        parts.append(f"missing closing tokens `{''.join(closed_tokens)}`")

    if parts:
        hint = (
            "[json-repair-diagnostic] Truncated/malformed JSON detected ("
            + ", ".join(parts)
            + "); resend a complete, compact JSON object."
        )
    else:
        hint = f"[json-repair-diagnostic] Malformed JSON ({orig_error}); resend a single valid JSON object."

    return JsonRepairDiagnosis(
        valid=False,
        repaired=repaired_ok,
        repaired_text=repaired_text if repaired_ok else None,
        parsed=repaired_obj if repaired_ok else None,
        closed_tokens=closed_tokens,
        truncated_field=current_key,
        intended_action=intended_action,
        error=orig_error,
        hint=hint,
    )


__all__ = [
    "JsonRepairDiagnosis",
    "diagnose_truncated_json",
    "repair_json_copy",
]
