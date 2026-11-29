"""Anthropic-совместимый вход `/v1/messages`: перевод запроса в chat completions и ответа обратно.

Учёт, маршрутизация, бюджет и СТОП остаются в шлюзе: здесь только форма. Неподдержанное поле — явный 422
`unsupported_feature`, как и в OpenAI-входе; ошибки — конверт Wire (второго набора DTO нет).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

from swarmdeck.gateway.chat import MAX_BODY_BYTES
from swarmdeck.wire.canonical import strict_json_loads
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

SUPPORTED_FIELDS = frozenset(
    {"model", "messages", "system", "max_tokens", "temperature", "top_p", "stop_sequences", "stream", "metadata"}
)

_STOP_REASONS = {"stop": "end_turn", "length": "max_tokens"}


def _invalid(field: str, code: str = "invalid") -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def _text(content: Any, field: str) -> str:
    """Строка или список текстовых блоков; любой другой блок (картинка, tool_use, …) — отказ, а не потеря."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        raise _invalid(field)
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str):
            raise SwarmError(
                ErrorCode.unsupported_feature, field_errors=[FieldError(field=field, code="only_text_blocks")]
            )
        if set(block) - {"type", "text"}:
            raise SwarmError(
                ErrorCode.unsupported_feature, field_errors=[FieldError(field=field, code="unsupported_field")]
            )
        parts.append(block["text"])
    return "".join(parts)


def to_chat_body(raw: bytes) -> tuple[bytes, str, bool]:
    """Тело Messages API → тело chat completions. Возвращает (тело, запрошенная модель, stream)."""
    if len(raw) > MAX_BODY_BYTES:
        raise SwarmError(ErrorCode.payload_too_large)
    try:
        data = strict_json_loads(raw)
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if not isinstance(data, dict):
        raise SwarmError(ErrorCode.validation_error)
    unsupported = sorted(set(data) - SUPPORTED_FIELDS)
    if unsupported:
        raise SwarmError(
            ErrorCode.unsupported_feature,
            field_errors=[FieldError(field=name, code="unsupported_field") for name in unsupported[:20]],
        )
    model, max_tokens, stream = data.get("model"), data.get("max_tokens"), data.get("stream", False)
    if not isinstance(model, str) or not model:
        raise _invalid("model")
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1:
        raise _invalid("max_tokens")
    if not isinstance(stream, bool):
        raise _invalid("stream")
    source = data.get("messages")
    if not isinstance(source, list) or not source:
        raise _invalid("messages")

    messages: list[dict[str, str]] = []
    if (system := data.get("system")) is not None:
        messages.append({"role": "system", "content": _text(system, "system")})
    for index, item in enumerate(source):
        field = f"messages.{index}"
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant") or "content" not in item:
            raise _invalid(field)
        if set(item) - {"role", "content"}:
            raise SwarmError(
                ErrorCode.unsupported_feature, field_errors=[FieldError(field=field, code="unsupported_field")]
            )
        messages.append({"role": item["role"], "content": _text(item["content"], field + ".content")})

    body: dict[str, Any] = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": stream}
    for name in ("temperature", "top_p"):
        if (value := data.get(name)) is not None:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise _invalid(name)
            body[name] = value
    if (stops := data.get("stop_sequences")) is not None:
        if not isinstance(stops, list) or not all(isinstance(s, str) for s in stops):
            raise _invalid("stop_sequences")
        if stops:
            body["stop"] = stops
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), model, stream


def _message_id() -> str:
    return "msg_" + uuid.uuid4().hex


def _tokens(usage: Any, name: str) -> int:
    value = usage.get(name) if isinstance(usage, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def to_message(raw: bytes, model: str) -> bytes:
    """Ответ chat completions → Message. Не-текстовое содержимое (tool_calls) не выдумывается: пустой текст."""
    try:
        data = json.loads(raw)
        choice = data["choices"][0]
        content = choice.get("message", {}).get("content")
        finish = choice.get("finish_reason")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise SwarmError(ErrorCode.dependency_unavailable) from exc
    usage = data.get("usage")
    message = {
        "id": _message_id(),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": content if isinstance(content, str) else ""}],
        "stop_reason": _STOP_REASONS.get(finish, "end_turn") if isinstance(finish, str) else None,
        "stop_sequence": None,
        "usage": {
            "input_tokens": _tokens(usage, "prompt_tokens"),
            "output_tokens": _tokens(usage, "completion_tokens"),
        },
    }
    return json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _event(name: str, payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {name}\ndata: {body}\n\n".encode()


def _error_event(message: str, code: str | None) -> bytes:
    return _event("error", {"type": "error", "error": {"type": "api_error", "message": message, "code": code}})


async def _lines(chunks: AsyncIterator[bytes]) -> AsyncGenerator[str, None]:
    """Строки SSE независимо от границ чанков."""
    buffer = b""
    async for chunk in chunks:
        buffer += chunk
        while (cut := buffer.find(b"\n")) >= 0:
            line, buffer = buffer[:cut], buffer[cut + 1 :]
            yield line.rstrip(b"\r").decode("utf-8", errors="replace")
    if buffer:
        yield buffer.decode("utf-8", errors="replace")


async def _events(chunks: AsyncIterator[bytes]) -> AsyncGenerator[str, None]:
    """Данные событий SSE: строки `data:` одного события склеиваются через перевод строки, событие завершает пустая строка."""
    data: list[str] = []
    async for line in _lines(chunks):
        if line == "":
            if data:
                yield "\n".join(data).strip()
                data = []
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    if data:
        yield "\n".join(data).strip()


def _safe_error(raw: dict[str, Any]) -> bytes:
    """Ошибка из потока шлюза: известный код Wire со стандартным текстом. Текст источника клиенту не отдаётся —
    провайдер мог отразить в нём ключ или внутренние детали."""
    try:
        code = ErrorCode(raw.get("code"))
    except ValueError:
        code = ErrorCode.dependency_unavailable
    return _error_event(SwarmError(code).message, code.value)


async def to_event_stream(chunks: AsyncIterator[bytes], model: str) -> AsyncGenerator[bytes, None]:
    """Поток chat completions → поток Messages. Оборванный источник даёт `error`, а не `message_stop`."""
    yield _event(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": _message_id(), "type": "message", "role": "assistant", "model": model, "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )
    yield _event("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    stop_reason: str | None = None
    usage: Any = None
    done = False
    async for payload in _events(chunks):
        if payload == "[DONE]":
            done = True
            break
        try:
            data = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if isinstance(data.get("error"), dict):
            yield _safe_error(data["error"])
            return
        if isinstance(data.get("usage"), dict):
            usage = data["usage"]
        for choice in data.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            text = (choice.get("delta") or {}).get("content")
            if isinstance(text, str) and text:
                yield _event(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                )
            if isinstance(choice.get("finish_reason"), str):
                stop_reason = _STOP_REASONS.get(choice["finish_reason"], "end_turn")
    if not done:
        yield _error_event("Поток источника оборван.", ErrorCode.dependency_unavailable.value)
        return
    yield _event("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield _event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason or "end_turn", "stop_sequence": None},
            "usage": {"input_tokens": _tokens(usage, "prompt_tokens"), "output_tokens": _tokens(usage, "completion_tokens")},
        },
    )
    yield _event("message_stop", {"type": "message_stop"})
