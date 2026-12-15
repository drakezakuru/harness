"""Ephemeral `/btw <question>` side-question runner (`H08-S01-11` + `H08-S04-16`).

Reuses the exact current system prompt, normalized conversation history, and
tool schemas with a ``_DenyAllToolset`` (all tool calls denied) and a step-only
cap (``max_steps=2``, A20: no token limits) so the provider prompt cache stays
warm while keeping the side-question completely ephemeral (zero mutation to
session history, checkpoint files, or worker state).

Pure Python standard library only.
"""

from __future__ import annotations

import copy
import inspect
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .session import SESSION_ID

DEFAULT_BTW_MAX_STEPS = 2

_BTW_PROMPT_TAG = (
    "[/btw side-question — answer directly using existing context in plain text. "
    "Do NOT use the JSON action protocol (no {\"action\": ...} envelope, no finish) "
    "and do NOT call tools: tools are disabled]"
)
# Keys of a protocol envelope that carry the human-readable answer (W045-10).
_ANSWER_KEYS = ("summary", "answer", "text", "content", "message")
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


class _DenyAllToolset:
    """Preserves the exact tool schemas for prompt-cache warmth while denying every call."""

    def __init__(self, tool_schemas: Sequence[Mapping[str, Any]] = ()) -> None:
        self._schemas: list[dict[str, Any]] = [
            copy.deepcopy(dict(schema)) for schema in tool_schemas
        ]
        self._denied_calls: list[str] = []

    @property
    def schemas(self) -> list[dict[str, Any]]:
        """Return a deep copy of the preserved tool schemas."""
        return copy.deepcopy(self._schemas)

    @property
    def denied_calls(self) -> tuple[str, ...]:
        return tuple(self._denied_calls)

    def execute(self, tool_name: str, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Deny any tool call attempted during an ephemeral `/btw` turn."""
        del args
        name = str(tool_name or "unknown")
        self._denied_calls.append(name)
        return {
            "ok": False,
            "denied": True,
            "tool": name,
            "error": f"tool_denied_in_btw: tool '{name}' is disabled during ephemeral /btw side-questions",
        }

    call = execute


@dataclass(frozen=True)
class BtwContext:
    """Immutable snapshot of context reused by `/btw` to keep provider prompt cache warm."""

    system_prompt: str = ""
    history: tuple[dict[str, Any], ...] = ()
    tool_schemas: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class BtwResult:
    """Result of an ephemeral `/btw` side-question."""

    question: str
    answer: str
    steps: int
    denied_tool_calls: tuple[str, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    ephemeral: bool = True
    cache_prefix_preserved: bool = True


def normalize_history_messages(
    history: Sequence[Mapping[str, Any] | str],
) -> list[dict[str, Any]]:
    """Normalize conversation history into deep-copied chat messages without mutating input."""
    normalized: list[dict[str, Any]] = []
    for item in history:
        if isinstance(item, str):
            text = item.strip()
            if text:
                normalized.append({"role": "user", "content": text})
            continue
        if isinstance(item, Mapping):
            msg = copy.deepcopy(dict(item))
            role = str(msg.get("role") or "user")
            msg["role"] = role
            if "content" not in msg:
                msg["content"] = ""
            normalized.append(msg)
    return normalized


def build_btw_messages(
    *,
    system_prompt: str,
    history: Sequence[Mapping[str, Any] | str],
    question: str,
) -> list[dict[str, Any]]:
    """Build ephemeral `/btw` messages preserving exact system prompt and history prefix."""
    messages: list[dict[str, Any]] = []
    norm_history = normalize_history_messages(history)
    has_leading_system = bool(norm_history and norm_history[0].get("role") == "system")
    if system_prompt and not has_leading_system:
        messages.append({"role": "system", "content": system_prompt})
    messages.extend(norm_history)
    messages.append({"role": "user", "content": f"{_BTW_PROMPT_TAG}\n{question.strip()}"})
    return messages


def load_session_btw_context(
    session_dir: Path | str,
    session_id: str | None,
    *,
    fallback_history: Sequence[Mapping[str, Any] | str] = (),
    system_prompt: str = "",
    tool_schemas: Sequence[Mapping[str, Any]] = (),
) -> BtwContext:
    """Read-only snapshot of active session context for `/btw` (never mutates disk or inputs)."""
    resolved_system = system_prompt
    resolved_history: list[dict[str, Any]] = []
    resolved_schemas: list[dict[str, Any]] = [
        copy.deepcopy(dict(s)) for s in tool_schemas
    ]

    if session_id and SESSION_ID.fullmatch(session_id):
        cp_path = Path(session_dir) / session_id / "checkpoint.json"
        if cp_path.is_file():
            try:
                data = json.loads(cp_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    msgs = data.get("messages")
                    if isinstance(msgs, list) and msgs:
                        resolved_history = normalize_history_messages(msgs)
                        if (
                            not resolved_system
                            and resolved_history
                            and resolved_history[0].get("role") == "system"
                        ):
                            resolved_system = str(resolved_history[0].get("content") or "")
                    if not resolved_schemas and isinstance(data.get("tool_schemas"), list):
                        resolved_schemas = [
                            copy.deepcopy(dict(s))
                            for s in data["tool_schemas"]
                            if isinstance(s, Mapping)
                        ]
            except (OSError, ValueError):
                pass

    if not resolved_history and fallback_history:
        resolved_history = normalize_history_messages(fallback_history)

    return BtwContext(
        system_prompt=resolved_system,
        history=tuple(resolved_history),
        tool_schemas=tuple(resolved_schemas),
    )


def _protocol_object(text: str) -> dict[str, Any] | None:
    """Parse a JSON protocol envelope (optionally inside a ```json fence); ``None`` for plain text."""
    raw = text.strip()
    fenced = _FENCE_RE.match(raw)
    if fenced:
        raw = fenced.group(1).strip()
    if not (raw.startswith("{") and raw.endswith("}")):
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _answer_from(obj: Mapping[str, Any]) -> str:
    """Human-readable text of a protocol envelope: top-level keys, then ``params``/``args``."""
    for scope in (obj, obj.get("params"), obj.get("args"), obj.get("arguments")):
        if not isinstance(scope, Mapping):
            continue
        for key in _ANSWER_KEYS:
            val = scope.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_tool_call(reply: Any) -> tuple[str, dict[str, Any]] | None:
    """Detect whether a model reply attempted a tool call (attribute or JSON action envelope)."""
    tool_calls = getattr(reply, "tool_calls", None)
    if isinstance(tool_calls, Sequence) and not isinstance(tool_calls, (str, bytes)) and tool_calls:
        first = tool_calls[0]
        if isinstance(first, Mapping):
            fn = first.get("function") if isinstance(first.get("function"), Mapping) else first
            name = str(fn.get("name") or first.get("tool") or first.get("action") or "unknown")
            args = fn.get("arguments") or first.get("args") or {}
            return name, dict(args) if isinstance(args, Mapping) else {}
        name = str(getattr(first, "name", None) or getattr(first, "tool", "unknown"))
        return name, {}

    obj = _protocol_object(str(getattr(reply, "text", reply) or ""))
    if obj is not None:
        action = obj.get("action") or obj.get("tool")
        if isinstance(action, str) and action and action.lower() not in ("finish", "answer", "reply"):
            args = obj.get("args") or obj.get("arguments") or obj.get("params") or {}
            return action, dict(args) if isinstance(args, Mapping) else {}
    return None


def _extract_reply_text(reply: Any) -> str:
    """Plain answer text; a protocol envelope (``finish``+``summary``, ``{"text": ...}``) is unwrapped."""
    text = str(getattr(reply, "text", reply) or "").strip()
    obj = _protocol_object(text)
    if obj is None:
        return text
    action = str(obj.get("action") or "").lower()
    if action and action not in ("finish", "answer", "reply"):
        return text
    return _answer_from(obj) or text


def _call_model(
    model: Any,
    messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
) -> Any:
    """Invoke ``model.complete(...)``, forwarding ``tools=`` when supported by the model."""
    complete = model.complete
    try:
        sig = inspect.signature(complete)
        params = sig.parameters
        accepts_tools = "tools" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_tools = False

    if accepts_tools:
        return complete(messages, tools=tool_schemas)
    return complete(messages)


def run_btw(
    question: str,
    *,
    model: Any,
    system_prompt: str = "",
    history: Sequence[Mapping[str, Any] | str] = (),
    tool_schemas: Sequence[Mapping[str, Any]] = (),
    max_steps: int = DEFAULT_BTW_MAX_STEPS,
) -> BtwResult:
    """Execute an ephemeral `/btw <question>` side-question without mutating session state.

    Reuses the exact ``system_prompt``, normalized ``history``, and ``tool_schemas``
    under a ``_DenyAllToolset`` with a step cap of ``max_steps`` (default ``2``,
    A20: step-based only, no token limits).
    """
    cleaned_question = str(question or "").strip()
    if not cleaned_question:
        raise ValueError("question must be a non-empty string")
    if model is None:
        raise ValueError("model is required for /btw")
    if type(max_steps) is not int or max_steps < 1:
        raise ValueError("max_steps must be a positive integer")

    toolset = _DenyAllToolset(tool_schemas)
    # Local ephemeral message buffer only — caller history is never mutated.
    ephemeral_messages = build_btw_messages(
        system_prompt=system_prompt,
        history=history,
        question=cleaned_question,
    )

    total_in = 0
    total_out = 0
    last_answer = ""
    steps_taken = 0

    for step in range(1, max_steps + 1):
        steps_taken = step
        reply = _call_model(model, ephemeral_messages, toolset.schemas)
        total_in += int(getattr(reply, "input_tokens", 0) or 0)
        total_out += int(getattr(reply, "output_tokens", 0) or 0)

        attempted = _extract_tool_call(reply)
        if attempted is not None:
            tool_name, tool_args = attempted
            denial = toolset.execute(tool_name, tool_args)
            ephemeral_messages.append(
                {"role": "assistant", "content": str(getattr(reply, "text", "") or "")}
            )
            ephemeral_messages.append(
                {
                    "role": "user",
                    "content": (
                        f"{denial['error']}. "
                        "Answer the /btw question directly in plain text, without the JSON action protocol and without calling tools."
                    ),
                }
            )
            continue

        last_answer = _extract_reply_text(reply)
        break

    if not last_answer:
        if toolset.denied_calls:
            denied_list = ", ".join(toolset.denied_calls)
            last_answer = (
                f"Не удалось ответить без инструментов (запрещены в /btw: {denied_list})."
            )
        else:
            last_answer = "(пустой ответ модели)"

    return BtwResult(
        question=cleaned_question,
        answer=last_answer,
        steps=steps_taken,
        denied_tool_calls=toolset.denied_calls,
        input_tokens=total_in,
        output_tokens=total_out,
        ephemeral=True,
        cache_prefix_preserved=bool(system_prompt and tool_schemas
                                    and ephemeral_messages[0].get("content") == system_prompt),
    )


__all__ = [
    "BtwContext",
    "BtwResult",
    "DEFAULT_BTW_MAX_STEPS",
    "_DenyAllToolset",
    "build_btw_messages",
    "load_session_btw_context",
    "normalize_history_messages",
    "run_btw",
]
