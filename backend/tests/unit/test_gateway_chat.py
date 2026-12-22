"""Шлюз: строгий разбор запроса, верхняя оценка и фактическая стоимость, usage из ответа и потока (без БД)."""

import json
from decimal import Decimal

import pytest

from swarmdeck.gateway import chat, pricing
from swarmdeck.gateway.models import Secret
from swarmdeck.testing.gateway import (
    DONE,
    chat_body,
    completion,
    free_spec,
    paid_spec,
    sse_delta,
    sse_usage,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError


def refuse(raw: bytes) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        chat.parse_chat_request(raw)
    return caught.value


def test_a_plain_request_is_parsed_and_unknown_fields_are_refused_not_dropped():
    request = chat.parse_chat_request(chat_body("m", temperature=0.5))
    assert (request.model, request.temperature) == ("m", 0.5)
    for extra in ({"functions": []}, {"response_format": {"type": "json_object"}}, {"logit_bias": {}}):
        error = refuse(chat_body("m", **extra))
        assert error.code is ErrorCode.unsupported_feature
        assert [f.code for f in error.field_errors] == ["unsupported_field"]


def test_only_one_choice_and_text_messages_are_supported():
    assert refuse(chat_body("m", n=2)).code is ErrorCode.unsupported_feature
    vision = json.dumps({"model": "m", "messages": [{"role": "user", "content": [{"type": "image_url"}]}]}).encode()
    assert refuse(vision).code is ErrorCode.validation_error
    tool_role = json.dumps({"model": "m", "messages": [{"role": "function", "content": "x"}]}).encode()
    assert refuse(tool_role).code is ErrorCode.validation_error


@pytest.mark.parametrize(
    "raw",
    [b"", b"[]", b"null", b'{"model":"m"}', b'{"model":"m","messages":[]}', b'{"model":"m","messages":[{"role":"user","content":"x"}],"temperature":3}',
     b'{"model":"m","messages":[{"role":"user","content":"x"}],"stream":"yes"}',
     b'{"model":"m","model":"n","messages":[{"role":"user","content":"x"}]}'],
)
def test_malformed_requests_are_validation_errors_without_echoing_the_body(raw):
    assert refuse(raw).code is ErrorCode.validation_error


def test_a_rejected_request_never_echoes_its_content():
    marker = "СЕКРЕТНЫЙ-МАРКЕР-12345"
    raw = chat_body("m", content=marker, temperature=3)
    error = refuse(raw)
    assert error.code is ErrorCode.validation_error and error.field_errors
    assert marker not in repr(error) and marker not in str(error.field_errors) and marker not in str(error)


def test_the_body_limit_is_enforced_before_parsing():
    assert refuse(b" " * (chat.MAX_BODY_BYTES + 1)).code is ErrorCode.payload_too_large


def test_the_upstream_body_cannot_contain_an_a20_token_limit():
    request = chat.parse_chat_request(chat_body("alias", stream=True, temperature=0.2))
    body = chat.upstream_payload(request, upstream_model="real-model")
    assert body["model"] == "real-model"
    assert "max_tokens" not in body and "max_completion_tokens" not in body
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True}
    assert body["temperature"] == 0.2 and request.model == "alias"
    plain = chat.upstream_payload(chat.parse_chat_request(chat_body("alias")), upstream_model="real")
    assert "stream_options" not in plain and plain["stream"] is False
    for field in ("max_tokens", "max_completion_tokens"):
        for value in (None, 1):
            error = refuse(chat_body("m", **{field: value}))
            assert error.code is ErrorCode.unsupported_feature
            assert [(f.field, f.code) for f in error.field_errors] == [(field, "a20_unsupported_budget")]


def test_the_request_hash_depends_on_route_and_body_but_not_on_key_order():
    payload = {"model": "up", "messages": [{"role": "user", "content": "x"}], "temperature": 0.5}
    reordered = dict(reversed(list(payload.items())))
    base = dict(adapter="a/1", source_id="s", source_revision=1, alias="m")
    assert chat.request_hash(payload, **base) == chat.request_hash(reordered, **base)
    assert chat.request_hash(payload, **{**base, "source_revision": 2}) != chat.request_hash(payload, **base)
    assert chat.request_hash({**payload, "temperature": 1}, **base) != chat.request_hash(payload, **base)
    assert chat.request_hash(payload, **base).startswith("sha256:")


def test_the_upper_bound_counts_every_input_byte_as_a_token_and_the_full_output_limit():
    spec = paid_spec(input_usd_per_mtok=Decimal("3"), output_usd_per_mtok=Decimal("15"), fixed_fee_usd=Decimal("0.001"))
    bound = pricing.upper_bound_usd(spec, input_bytes=1_000_000, max_output_tokens=100_000)
    assert bound == Decimal("3") + Decimal("1.5") + Decimal("0.001")
    tiny = pricing.upper_bound_usd(paid_spec(input_usd_per_mtok=Decimal("1"), output_usd_per_mtok=Decimal("1")), input_bytes=1, max_output_tokens=0)
    assert tiny == Decimal("0.000001")


def test_the_upper_bound_rounds_up_and_never_down():
    spec = paid_spec(input_usd_per_mtok=Decimal("0.0000003"), output_usd_per_mtok=Decimal(0))
    assert pricing.upper_bound_usd(spec, input_bytes=1, max_output_tokens=0) == Decimal("0.000000000001")


@pytest.mark.parametrize(
    "spec",
    [paid_spec(input_usd_per_mtok=None), paid_spec(output_usd_per_mtok=None), paid_spec(enforces_max_tokens=False)],
)
def test_no_provable_bound_means_no_bound(spec):
    assert pricing.upper_bound_usd(spec, input_bytes=10, max_output_tokens=10) is None


def test_actual_cost_needs_both_token_counts_and_a_price_and_is_never_silently_zero():
    spec = paid_spec(input_usd_per_mtok=Decimal("2"), output_usd_per_mtok=Decimal("10"))
    assert pricing.actual_cost_usd(spec, 1_000_000, 100_000) == Decimal("3")
    assert pricing.actual_cost_usd(spec, None, 5) is None and pricing.actual_cost_usd(spec, 5, None) is None
    assert pricing.actual_cost_usd(paid_spec(input_usd_per_mtok=None), 5, 5) is None
    assert pricing.actual_cost_usd(free_spec(), 5, 5) == 0


def test_free_models_need_confirmation_to_skip_the_reservation():
    assert not free_spec().requires_reservation
    assert paid_spec().requires_reservation
    assert free_spec(free_confirmed=False).requires_reservation  # «бесплатно» без подтверждения — как платная


def test_a_secret_never_shows_in_repr_or_str():
    secret = Secret("super-secret-value")
    assert "super-secret-value" not in repr(secret) and "super-secret-value" not in f"{secret}"
    assert secret.reveal() == "super-secret-value"


def test_usage_is_read_from_a_json_response_and_a_missing_usage_is_an_empty_report():
    report = chat.parse_usage(json.dumps(completion(7, 3)).encode())
    assert (report.tokens_in, report.tokens_out, report.reported_model, report.complete) == (7, 3, "up-paid-m", True)
    empty = chat.parse_usage(json.dumps(completion(None, None)).encode())
    assert (empty.tokens_in, empty.tokens_out, empty.complete) == (None, None, False)
    for bad in (b"not json", b"[]", b'"x"', b"\xff\xfe"):
        with pytest.raises(ValueError):
            chat.parse_usage(bad)


@pytest.mark.parametrize(
    "usage", [{"prompt_tokens": -1, "completion_tokens": 1}, {"prompt_tokens": True, "completion_tokens": 1},
              {"prompt_tokens": "5", "completion_tokens": 1}, {"prompt_tokens": 1.5, "completion_tokens": 1}, {"prompt_tokens": 1}],
)
def test_implausible_usage_values_are_not_trusted(usage):
    assert not chat.parse_usage(json.dumps({"usage": usage}).encode()).complete


def scan(*chunks: bytes) -> chat.SseUsageScanner:
    scanner = chat.SseUsageScanner()
    for chunk in chunks:
        scanner.feed(chunk)
    return scanner


def test_the_scanner_finds_usage_and_done_however_the_bytes_are_cut():
    stream = sse_delta("при") + sse_delta("вет") + sse_usage(11, 4) + DONE
    whole = scan(stream)
    assert (whole.done, whole.report.tokens_in, whole.report.tokens_out, whole.report.reported_model) == (True, 11, 4, "up-paid-m")
    for cut in range(1, len(stream)):
        pieces = scan(stream[:cut], stream[cut:])
        assert pieces.done and pieces.report.complete and pieces.report.tokens_out == 4
    bytewise = scan(*[stream[i : i + 1] for i in range(len(stream))])
    assert bytewise.done and bytewise.report.tokens_in == 11


def test_a_stream_without_done_is_not_finished_and_comments_and_garbage_are_ignored():
    partial = scan(b": keep-alive\n\n", b"event: ping\n\n", b"data: {broken\n\n", sse_delta("x"), sse_usage(2, 1))
    assert not partial.done and partial.report.complete
    assert not scan(sse_delta("x")).done and not scan(sse_delta("x")).report.complete


def test_an_oversized_line_is_dropped_without_unbounded_buffering():
    scanner = chat.SseUsageScanner()
    scanner.feed(b"data: " + b"x" * (chat.SseUsageScanner.MAX_LINE + 10))
    assert scanner._buffer == b""
    scanner.feed(b"tail-of-the-long-line\n")
    scanner.feed(sse_usage(3, 2) + DONE)
    assert scanner.done and scanner.report.tokens_in == 3


def test_tool_calling_fields_pass_through_and_client_stream_options_are_replaced():
    raw = json.dumps({
        "model": "m", "stream": True, "stream_options": {"include_usage": False},
        "tools": [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}], "tool_choice": "auto",
        "messages": [
            {"role": "user", "content": "x"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ],
    }).encode()
    request = chat.parse_chat_request(raw)
    body = chat.upstream_payload(request, upstream_model="up")
    assert body["tools"][0]["function"]["name"] == "bash" and body["tool_choice"] == "auto"
    assert body["messages"][1]["tool_calls"][0]["id"] == "c1" and body["messages"][2]["tool_call_id"] == "c1"
    assert body["stream_options"] == {"include_usage": True}


def test_reasoning_content_in_assistant_history_is_accepted():
    raw = json.dumps({"model": "m", "messages": [
        {"role": "user", "content": "x"},
        {"role": "assistant", "content": "", "reasoning_content": "думаю", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
    ]}).encode()
    body = chat.upstream_payload(chat.parse_chat_request(raw), upstream_model="up")
    assert body["messages"][1]["reasoning_content"] == "думаю"
