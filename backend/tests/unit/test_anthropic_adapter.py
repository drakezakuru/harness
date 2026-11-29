"""Адаптер Messages API ↔ chat completions: строгий разбор, форма ответа, поток событий."""

import json

import pytest

from swarmdeck.gateway import anthropic
from swarmdeck.wire.errors import ErrorCode, SwarmError


def body(**over):
    data = {"model": "paid-m", "max_tokens": 50, "messages": [{"role": "user", "content": "привет"}], **over}
    return json.dumps(data, ensure_ascii=False).encode()


def test_a_request_is_translated_with_system_blocks_stop_and_stream():
    raw = body(
        system=[{"type": "text", "text": "а"}, {"type": "text", "text": "б"}],
        messages=[{"role": "user", "content": [{"type": "text", "text": "q"}]}, {"role": "assistant", "content": "a"}],
        stop_sequences=["X"], temperature=0.5, stream=True, metadata={"user_id": "u"},
    )
    out, model, stream = anthropic.to_chat_body(raw)
    assert (model, stream) == ("paid-m", True)
    assert json.loads(out) == {
        "model": "paid-m", "max_tokens": 50, "stream": True, "temperature": 0.5, "stop": ["X"],
        "messages": [
            {"role": "system", "content": "аб"}, {"role": "user", "content": "q"}, {"role": "assistant", "content": "a"},
        ],
    }


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (body(tools=[]), ErrorCode.unsupported_feature),
        (body(top_k=3), ErrorCode.unsupported_feature),
        (body(messages=[{"role": "user", "content": [{"type": "image", "source": {}}]}]), ErrorCode.unsupported_feature),
        (body(messages=[{"role": "user", "content": [{"type": "text", "text": "x", "cache_control": {}}]}]), ErrorCode.unsupported_feature),
        (body(max_tokens=0), ErrorCode.validation_error),
        (body(max_tokens=True), ErrorCode.validation_error),
        (body(messages=[]), ErrorCode.validation_error),
        (body(messages=[{"role": "system", "content": "x"}]), ErrorCode.validation_error),
        (body(stream="yes"), ErrorCode.validation_error),
        (b"[]", ErrorCode.validation_error),
        (b"{", ErrorCode.validation_error),
    ],
)
def test_unsupported_or_malformed_requests_are_rejected(raw, code):
    with pytest.raises(SwarmError) as info:
        anthropic.to_chat_body(raw)
    assert info.value.code is code


def test_a_missing_max_tokens_is_rejected():
    data = json.loads(body())
    del data["max_tokens"]
    with pytest.raises(SwarmError) as info:
        anthropic.to_chat_body(json.dumps(data).encode())
    assert info.value.code is ErrorCode.validation_error


def test_a_response_becomes_a_message_with_the_requested_model_and_usage():
    raw = json.dumps({
        "model": "up", "choices": [{"message": {"content": "ответ"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3},
    }).encode()
    msg = json.loads(anthropic.to_message(raw, "paid-m"))
    assert msg["model"] == "paid-m" and msg["role"] == "assistant" and msg["id"].startswith("msg_")
    assert msg["content"] == [{"type": "text", "text": "ответ"}] and msg["stop_reason"] == "max_tokens"
    assert msg["usage"] == {"input_tokens": 7, "output_tokens": 3}


def test_a_malformed_upstream_response_is_a_dependency_error():
    with pytest.raises(SwarmError) as info:
        anthropic.to_message(b'{"choices": []}', "m")
    assert info.value.code is ErrorCode.dependency_unavailable


async def _chunks(*pieces: bytes):
    for piece in pieces:
        yield piece


def _line(data) -> bytes:
    return b"data: " + (data if isinstance(data, bytes) else json.dumps(data).encode()) + b"\n\n"


async def collect(*pieces: bytes) -> list[tuple[str, dict]]:
    out = []
    async for chunk in anthropic.to_event_stream(_chunks(*pieces), "paid-m"):
        head, data = chunk.decode().strip().split("\n", 1)
        out.append((head.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return out


async def test_a_stream_is_translated_even_when_chunks_split_lines():
    delta = _line({"choices": [{"delta": {"content": "при"}}]})
    last = _line({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    usage = _line({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 2}})
    events = await collect(delta[:10], delta[10:] + last, usage, _line(b"[DONE]"))
    assert [name for name, _ in events] == [
        "message_start", "content_block_start", "content_block_delta", "content_block_stop", "message_delta", "message_stop",
    ]
    assert events[2][1]["delta"] == {"type": "text_delta", "text": "при"}
    assert events[4][1]["delta"]["stop_reason"] == "end_turn"
    assert events[4][1]["usage"] == {"input_tokens": 9, "output_tokens": 2}


async def test_a_stream_without_done_ends_with_an_error_event_not_message_stop():
    events = await collect(_line({"choices": [{"delta": {"content": "x"}}]}))
    assert events[-1][0] == "error" and "message_stop" not in [n for n, _ in events]


async def test_an_error_event_never_echoes_the_source_text_and_keeps_only_a_known_code():
    leak = "Incorrect API key provided: sk-synthetic-leak"
    events = await collect(_line({"error": {"message": leak, "code": "invalid_api_key"}}))
    assert events[-1][0] == "error" and "sk-synthetic-leak" not in json.dumps(events, ensure_ascii=False)
    assert events[-1][1]["error"]["code"] == ErrorCode.dependency_unavailable.value
    ours = await collect(_line({"error": {"message": "текст шлюза", "type": "swarmdeck_error", "code": "system_paused"}}))
    assert ours[-1][1]["error"]["code"] == "system_paused" and ours[-1][1]["error"]["message"] == SwarmError(ErrorCode.system_paused).message


async def test_an_event_may_span_several_data_lines_and_the_last_event_may_lack_a_blank_line():
    multi = 'data: {"choices": [{"delta":\ndata: {"content": "при"}}]}\n\n'.encode()
    tail = b'data: {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 1}}\n\ndata: [DONE]'
    events = await collect(multi, tail)
    assert [name for name, _ in events][-3:] == ["content_block_stop", "message_delta", "message_stop"]
    assert [d["delta"]["text"] for n, d in events if n == "content_block_delta"] == ["при"]
    assert events[-2][1]["usage"] == {"input_tokens": 4, "output_tokens": 1}
