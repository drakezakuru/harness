from __future__ import annotations

import io
import json
import urllib.error
from collections.abc import Mapping
from http.client import HTTPMessage

import pytest

from sqwidix.cli import main
from sqwidix.config import ModelConfig
from sqwidix.model import FallbackRoute, HttpModel, ModelUnavailable, ResilientModel


def _http_error(status, body=None, headers=None):
    return urllib.error.HTTPError("https://models.invalid", status, "", headers or {},
                                  io.BytesIO(json.dumps(body).encode()))


def test_doctor_catalog_and_explicit_generation_are_independent(tmp_path, monkeypatch):
    config = tmp_path / "sqwidix.toml"
    config.write_text('[model]\nbase_url = "https://models.invalid/v1"\nmodel = "picked"\nwait_window_s = 20\n')
    calls = []

    def request(req, timeout):
        calls.append(req.get_method())
        if req.get_method() == "GET":
            assert req.full_url.endswith("/models")
            return io.BytesIO(b'{"data":[{"id":"picked"}]}')
        assert req.full_url.endswith("/chat/completions")
        data = json.loads(req.data)
        assert data == {"model": "picked",
                        "messages": [{"role": "user", "content": "Reply with OK."}]}
        assert timeout <= 15
        raise _http_error(429, {"base_resp": {"status_code": 2056, "status_msg": "private text"}})

    monkeypatch.setattr("urllib.request.urlopen", request)
    monkeypatch.setattr("sqwidix.cli.HttpJevBridge.reachable", lambda self: True)
    opts = ["doctor", "--json", "--config", str(config)]
    out = io.StringIO()
    main(opts, stdout=out, stderr=io.StringIO())
    checks = json.loads(out.getvalue())["checks"]
    assert checks["model"]["status"] == checks["model.id"]["status"] == "ok"
    assert checks["model.generation"]["status"] == "warn"
    assert calls == ["GET"]

    out = io.StringIO()
    assert main(opts + ["--test-generation"], stdout=out, stderr=io.StringIO()) == 1
    checks = json.loads(out.getvalue())["checks"]
    assert checks["model"]["status"] == checks["model.id"]["status"] == "ok"
    assert checks["model.generation"]["status"] == "fail"
    assert "quota_exhausted" in out.getvalue()
    assert "private text" not in out.getvalue()
    assert calls == ["GET", "GET", "POST"]


@pytest.mark.parametrize(("body", "state"), [
    (b"incomplete", "invalid_catalog"),
    (b'{"data":[]}', "empty_catalog"),
    (b'{"data":[{"id":"picked-other"}]}', "model_not_listed"),
])
def test_reachable_catalog_without_exact_id(monkeypatch, body, state):
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: io.BytesIO(body))
    catalog = HttpModel(ModelConfig(model="picked")).diagnose_catalog()
    assert catalog.reachable
    assert catalog.state == state


@pytest.mark.parametrize(("failure", "kind", "uncertain"), [
    (_http_error(401), "access_denied", False),
    (_http_error(403), "access_denied", False),
    (_http_error(404), "not_found", False),
    (_http_error(429), "http_429", False),
    (_http_error(429, {"error": {"code": "rate_limit_exceeded"}}), "rate_limited", False),
    (_http_error(429, {"error": {"code": "insufficient_quota"}}, {"Retry-After": "60"}), "quota_exhausted", False),
    (_http_error(502), "server_error", True),
    (_http_error(503), "server_error", True),
    (TimeoutError(), "timeout", True),
])
def test_provider_failure_classification(monkeypatch, failure, kind, uncertain):
    def request(req, timeout):
        raise failure

    monkeypatch.setattr("urllib.request.urlopen", request)
    with pytest.raises(ModelUnavailable) as exc:
        HttpModel(ModelConfig(model="picked")).complete([])
    assert exc.value.kind == kind
    assert exc.value.usage_uncertain is uncertain


@pytest.mark.parametrize(("remaining", "cancel_at", "expected"), [(4, None, [0, 3]), (2, None, [0]), (4, 0.5, [0])])
def test_retry_after_respects_deadline_and_cancellation(monkeypatch, remaining, cancel_at, expected):
    now = 0.0
    calls = []

    def sleep(delay):
        nonlocal now
        now += delay

    def request(req, timeout):
        calls.append(now)
        if len(calls) == 1:
            raise _http_error(429, headers={"Retry-After": "3"})
        return io.BytesIO(b'{"choices":[{"message":{"content":"OK"}}]}')

    monkeypatch.setattr("urllib.request.urlopen", request)
    model = HttpModel(ModelConfig(model="picked"), wait_window_s=10, clock=lambda: now, sleep=sleep)
    cancelled = lambda: cancel_at is not None and now >= cancel_at
    if len(expected) == 2:
        assert not model.complete_step([], remaining=remaining, require_known_usage=False, cancelled=cancelled).usage_known
    else:
        with pytest.raises(ModelUnavailable, match="rate_limited"):
            model.complete_step([], remaining=remaining, require_known_usage=False, cancelled=cancelled)
    assert calls == pytest.approx(expected)


@pytest.mark.parametrize(("failure", "uncertain", "approved", "expected"), [
    ("quota_exhausted", False, True, ["primary", "backup"]),
    ("quota_exhausted", False, False, ["primary"]),
    ("server_error", True, True, ["primary"]),
])
def test_fallback_obeys_approval_quota_and_strict_budget(monkeypatch, failure, uncertain, approved, expected):
    calls = []
    events = []
    primary = ModelConfig(model="primary")
    backup = ModelConfig(model="backup")

    def request(req, timeout):
        model = json.loads(req.data)["model"]
        calls.append(model)
        if model == "primary":
            raise ModelUnavailable(kind=failure, usage_uncertain=uncertain)
        return io.BytesIO(b'{"choices":[{"message":{"content":"OK"}}],"usage":{"prompt_tokens":2,"completion_tokens":1}}')

    monkeypatch.setattr("urllib.request.urlopen", request)
    model = ResilientModel(HttpModel(primary), primary, require_known_usage=True, on_event=events.append,
                           fallbacks=[FallbackRoute(HttpModel(backup), backup, "backup", owner_approved=approved)])
    if len(expected) == 2:
        assert model.complete([]).used_fallback
        assert events[0]["event"] == "provider.fallback"
        assert events[0]["reason"] == "quota_exhausted"
    else:
        with pytest.raises(ModelUnavailable, match="usage_uncertain" if uncertain else failure):
            model.complete([])
        assert events == []
    assert calls == expected


def test_model_request_has_no_provider_token_cap(monkeypatch):
    calls = []

    def request(req, timeout):
        calls.append(json.loads(req.data))
        return io.BytesIO(json.dumps({
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }).encode())

    monkeypatch.setattr("urllib.request.urlopen", request)
    reply = HttpModel(ModelConfig(model="picked")).complete([])
    assert "max_tokens" not in calls[0] and "max_completion_tokens" not in calls[0]
    assert reply.finish_reason == "stop"


def test_provider_response_id_is_captured(monkeypatch):
    def request(req, timeout):
        return io.BytesIO(json.dumps({
            "id": "resp-123",
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }).encode())

    monkeypatch.setattr("urllib.request.urlopen", request)
    reply = HttpModel(ModelConfig(model="picked")).complete([])
    assert reply.response_id == "resp-123"


def test_model_without_timeout_uses_the_remaining_budget(monkeypatch):
    seen = []

    def request(req, timeout):
        seen.append(timeout)
        return io.BytesIO(json.dumps({
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }).encode())

    monkeypatch.setattr("urllib.request.urlopen", request)
    HttpModel(ModelConfig(model="picked", timeout=None)).complete_with_timeout([], 37.0)
    assert seen == [37.0]


def test_catalog_and_generation_probe_work_without_a_model_timeout(monkeypatch):
    seen = []
    requests = []

    def request(req, timeout):
        seen.append((req.full_url.rsplit("/", 1)[-1], timeout))
        if req.full_url.endswith("/models"):
            return io.BytesIO(b'{"data":[{"id":"picked"}]}')
        requests.append(req)
        return io.BytesIO(json.dumps({
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }).encode())

    monkeypatch.setattr("urllib.request.urlopen", request)
    model = HttpModel(ModelConfig(model="picked", timeout=None))
    assert model.check(timeout=7) is True
    assert model.probe_generation().ok is True
    assert seen == [("models", 7), ("completions", 15)]
    body = json.loads(requests[0].data)
    assert "max_tokens" not in body and "max_completion_tokens" not in body


def test_model_limits_accept_off_and_reject_legacy_token_caps():
    from sqwidix.config import ConfigError, parse

    cfg = parse({"model": {"timeout": "off"}})
    assert cfg.model.timeout is None
    for bad in (True, -1, "32768"):
        with pytest.raises(ConfigError):
            parse({"model": {"timeout": bad}})
    for field in ("max_output_tokens", "provider_max_output_tokens"):
        for value in (None, "off", 0, 16384):
            with pytest.raises(ConfigError, match=rf"{field}.*A20"):
                parse({"model": {field: value}})


def test_streamed_reply_tolerates_syntactically_valid_extension_chunks(monkeypatch):
    payload = b"".join((
        b"data: {\"choices\":[{\"delta\":{\"content\":\"Hel\"}}]}\n\n",
        b"data: {\"provider_extension\":{\"opaque\":[1,true,null]},\"choices\":[]}\n\n",
        b"data: {\"choices\":[{\"delta\":{\"content\":\"lo\"},\"finish_reason\":\"stop\"}]}\n\n",
        b"data: [DONE]\n\n",
    ))
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Stream(payload))
    reply = HttpModel(ModelConfig(model="picked", stream=True)).complete([])
    assert reply.text == "Hello"
    assert reply.finish_reason == "stop"


def test_malformed_sse_is_typed_failure_without_retry_fallback_or_action(monkeypatch):
    action = json.dumps({"action": "write", "params": {"path": "must-not-run.txt", "content": "x"}})
    canary = "RAW_MALFORMED_SSE_CANARY_DO_NOT_RECORD"
    payload = b"".join((
        b"data: " + json.dumps({"choices": [{"delta": {"content": action}}]}).encode() + b"\n\n",
        b"data: {" + canary.encode() + b": not-json}\n\n",
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
    ))
    calls = []

    def request(req, timeout):
        calls.append(json.loads(req.data)["model"])
        if calls == ["primary"]:
            return _Stream(payload)
        return _Stream(_sse({"choices": [{"delta": {"content": action}, "finish_reason": "stop"}]}))

    monkeypatch.setattr("urllib.request.urlopen", request)
    primary = ModelConfig(model="primary", stream=True)
    fallback = ModelConfig(model="fallback", stream=True)
    model = ResilientModel(
        HttpModel(primary, wait_window_s=30.0, sleep=lambda _s: None), primary,
        max_retries=3, sleep=lambda _s: None,
        fallbacks=[FallbackRoute(HttpModel(fallback), fallback, "fallback", owner_approved=True)],
    )
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([])
    failure = caught.value
    assert failure.kind == "stream_partial"
    assert failure.usage_uncertain is True
    assert failure.fallback_allowed is False and failure.retryable is False
    assert failure.reason == "malformed_sse:json_decode:line=3"
    assert canary not in str(failure) and "not-json" not in str(failure)
    assert calls == ["primary"]


class _Stream(io.BytesIO):
    headers = {"Content-Type": "text/event-stream"}


def _sse(*chunks: dict) -> bytes:
    payload = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)
    return payload + b"data: [DONE]\n\n"


def _sse_truncated(*chunks: dict) -> bytes:
    """A stream that dies before [DONE] and before any finish_reason."""
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)


def test_streamed_reply_is_assembled_from_sse_chunks(monkeypatch):
    payload = _sse(
        {"choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"reasoning_content": "thinking is not the reply"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]},
        {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Stream(payload))
    reply = HttpModel(ModelConfig(model="picked", stream=True)).complete([])
    assert reply.text == "Hello"
    assert reply.usage_known and (reply.input_tokens, reply.output_tokens) == (3, 2)
    assert reply.finish_reason == "stop"
    assert reply.streamed is True and reply.content_parts == 2
    assert reply.had_reasoning is True


def test_truncated_stream_never_reaches_the_action_parser(monkeypatch):
    """A fully valid action followed by a dead connection is not a reply."""
    action = json.dumps({"action": "write", "params": {"path": "half.txt", "content": "x"}})
    payload = _sse_truncated({"choices": [{"delta": {"content": action}}]})
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Stream(payload))
    with pytest.raises(ModelUnavailable, match="stream_partial"):
        HttpModel(ModelConfig(model="picked", stream=True)).complete([])


def test_truncated_stream_is_retried_before_the_first_content_part(monkeypatch):
    """Only a stream that never delivered content is retried (S135-16)."""
    good = _sse({"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]})
    bad = _sse_truncated({"choices": [{"delta": {"reasoning_content": "thinking"}}]})
    replies = iter([bad, good])
    calls = []

    def request(req, timeout):
        calls.append(json.loads(req.data))
        return _Stream(next(replies))

    monkeypatch.setattr("urllib.request.urlopen", request)
    model = HttpModel(ModelConfig(model="picked", stream=True), wait_window_s=30.0,
                      sleep=lambda _s: None)
    reply = model.complete_step([], remaining=None, require_known_usage=False)
    assert reply.text == "OK"
    assert len(calls) == 2


def test_truncated_stream_after_first_part_is_not_retried(monkeypatch):
    """S135-16: a retry after a content part would replay a half-consumed answer."""
    bad = _sse_truncated({"choices": [{"delta": {"content": '{"action": "finish"'}}]})
    calls = []

    def request(req, timeout):
        calls.append(json.loads(req.data))
        return _Stream(bad)

    monkeypatch.setattr("urllib.request.urlopen", request)
    model = HttpModel(ModelConfig(model="picked", stream=True), wait_window_s=30.0,
                      sleep=lambda _s: None)
    with pytest.raises(ModelUnavailable, match="stream_partial"):
        model.complete_step([], remaining=None, require_known_usage=False)
    assert len(calls) == 1


def test_streamed_reply_without_usage_marks_usage_unknown(monkeypatch):
    payload = _sse({"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]})
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Stream(payload))
    reply = HttpModel(ModelConfig(model="picked", stream=True)).complete([])
    assert reply.text == "OK"
    assert not reply.usage_known


def test_stream_flag_is_sent_only_when_configured(monkeypatch):
    calls = []

    def request(req, timeout):
        calls.append(json.loads(req.data))
        return io.BytesIO(json.dumps({
            "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }).encode())

    monkeypatch.setattr("urllib.request.urlopen", request)
    HttpModel(ModelConfig(model="picked", stream=True)).complete([])
    HttpModel(ModelConfig(model="picked")).complete([])
    assert calls[0]["stream"] is True and calls[0]["stream_options"] == {"include_usage": True}
    assert "stream" not in calls[1] and "stream_options" not in calls[1]


def test_stream_config_is_a_bool():
    from sqwidix.config import ConfigError, parse

    assert parse({"model": {"stream": True}}).model.stream is True
    assert parse({"model": {}}).model.stream is False
    for bad in ("true", 1, "yes"):
        with pytest.raises(ConfigError):
            parse({"model": {"stream": bad}})


def test_legacy_output_token_config_is_a_typed_migration_error():
    from sqwidix.config import ConfigError, parse

    for field in ("max_output_tokens", "provider_max_output_tokens"):
        for bad in (0, -1, True, 1.5, "32768", 16384, "off", None):
            with pytest.raises(ConfigError, match=rf"{field}.*A20"):
                parse({"model": {field: bad}})


_SHAPE_CANARY = "RAW_SHAPE_CANARY_DO_NOT_ECHO"


@pytest.mark.parametrize(
    ("payload", "expected_line"),
    [
        pytest.param(b"data: null\n\ndata: [DONE]\n\n", 1, id="top-level-null"),
        pytest.param(b"data: [1, 2]\n\ndata: [DONE]\n\n", 1, id="top-level-list"),
        pytest.param(b"data: 42\n\ndata: [DONE]\n\n", 1, id="top-level-number"),
        pytest.param(b'data: "scalar"\n\ndata: [DONE]\n\n', 1, id="top-level-string"),
        pytest.param(b"data: true\n\ndata: [DONE]\n\n", 1, id="top-level-bool"),
        pytest.param(b'data: {"choices": {"index": 0}}\n\ndata: [DONE]\n\n', 1, id="choices-map"),
        pytest.param(b'data: {"choices": "ab"}\n\ndata: [DONE]\n\n', 1, id="choices-string"),
        pytest.param(b'data: {"choices": [7]}\n\ndata: [DONE]\n\n', 1, id="choice-number"),
        pytest.param(
            b'data: {"choices": ["' + _SHAPE_CANARY.encode() + b'"]}\n\ndata: [DONE]\n\n',
            1, id="choice-string",
        ),
        pytest.param(b'data: {"choices": [{"delta": 7}]}\n\ndata: [DONE]\n\n', 1, id="delta-number"),
        pytest.param(
            b'data: {"choices": [{"delta": ["' + _SHAPE_CANARY.encode() + b'"]}]}\n\ndata: [DONE]\n\n',
            1, id="delta-list",
        ),
        pytest.param(b'data: {"choices": [{"delta": false}]}\n\ndata: [DONE]\n\n', 1, id="delta-bool"),
        pytest.param(
            b'data: {"choices":[{"delta":{"content":"action-must-not-be-used"}}]}\n\n'
            b'data: {"choices": "' + _SHAPE_CANARY.encode() + b'"}\n\n'
            b"data: [DONE]\n\n",
            3, id="after-content-line-three",
        ),
    ],
)
def test_malformed_sse_shape_is_typed_sanitized_stream_partial(
    monkeypatch, payload, expected_line,
):
    calls = []

    def request(req, timeout):
        calls.append(json.loads(req.data)["model"])
        return _Stream(payload)

    monkeypatch.setattr("urllib.request.urlopen", request)
    model = HttpModel(ModelConfig(model="picked", stream=True), wait_window_s=30.0,
                      sleep=lambda _s: None)
    with pytest.raises(ModelUnavailable) as caught:
        model.complete_step([], remaining=None, require_known_usage=False)
    failure = caught.value
    assert failure.kind == "stream_partial"
    assert failure.usage_uncertain is True
    assert failure.fallback_allowed is False and failure.retryable is False
    assert failure.reason == f"malformed_sse:shape:line={expected_line}"
    assert _SHAPE_CANARY not in str(failure)
    assert "action-must-not-be-used" not in str(failure)
    assert calls == ["picked"]


def test_malformed_sse_utf8_reason_preserved_without_shape_change(monkeypatch):
    payload = (
        b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
        b"data: \xff\n\n"
        b"data: [DONE]\n\n"
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Stream(payload))
    with pytest.raises(ModelUnavailable) as caught:
        HttpModel(ModelConfig(model="picked", stream=True)).complete([])
    assert caught.value.kind == "stream_partial"
    assert caught.value.usage_uncertain is True
    assert caught.value.reason == "malformed_sse:utf8_decode:line=3"


def test_malformed_sse_shape_never_retries_or_falls_back(monkeypatch):
    calls = []

    def request(req, timeout):
        calls.append(json.loads(req.data)["model"])
        if calls == ["primary"]:
            return _Stream(b'data: {"choices": {"unexpected": true}}\n\ndata: [DONE]\n\n')
        return _Stream(_sse({"choices": [{"delta": {"content": "fallback"}, "finish_reason": "stop"}]}))

    monkeypatch.setattr("urllib.request.urlopen", request)
    primary = ModelConfig(model="primary", stream=True)
    fallback = ModelConfig(model="fallback", stream=True)
    model = ResilientModel(
        HttpModel(primary, wait_window_s=30.0, sleep=lambda _s: None), primary,
        max_retries=3, sleep=lambda _s: None,
        fallbacks=[FallbackRoute(HttpModel(fallback), fallback, "fallback", owner_approved=True)],
    )
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([])
    failure = caught.value
    assert failure.kind == "stream_partial"
    assert failure.fallback_allowed is False and failure.retryable is False
    assert failure.reason == "malformed_sse:shape:line=1"
    assert calls == ["primary"]


def test_malformed_sse_shape_discards_buffered_stream_start(monkeypatch):
    events = []
    payload = b"data: null\n\ndata: [DONE]\n\n"
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Stream(payload))
    model = HttpModel(ModelConfig(model="picked", stream=True), on_stream_event=events.append)
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([])
    assert caught.value.reason == "malformed_sse:shape:line=1"
    assert events == []


def test_streamed_reply_keeps_empty_choices_extension_and_usage_only_chunks(monkeypatch):
    payload = _sse(
        {"choices": [], "provider_extension": {"opaque": [1, True, None]}},
        {"choices": None, "id": "resp-null-choices"},
        {"usage": {"prompt_tokens": 3, "completion_tokens": 2}},
        {"choices": [{"delta": None}]},
        {"choices": [{"delta": {}}]},
        {"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]},
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Stream(payload))
    reply = HttpModel(ModelConfig(model="picked", stream=True)).complete([])
    assert reply.text == "OK"
    assert reply.response_id == "resp-null-choices"
    assert reply.usage_known is True
    assert (reply.input_tokens, reply.output_tokens) == (3, 2)
    assert reply.finish_reason == "stop"


def test_malformed_usage_values_are_ignored_as_usage_unknown_not_shape_crash(monkeypatch):
    payload = _sse(
        {"choices": [], "usage": ["not", "a", "map"]},
        {"choices": None, "usage": "not-a-map"},
        {"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": "bad", "completion_tokens": True}},
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Stream(payload))
    reply = HttpModel(ModelConfig(model="picked", stream=True)).complete([])
    assert reply.text == "OK" and reply.finish_reason == "stop"
    assert reply.usage_known is False
    assert (reply.input_tokens, reply.output_tokens) == (0, 0)


@pytest.mark.parametrize(("headers", "expected"), [
    ({"Retry-After-Ms": "1250"}, 1.25),
    ({"Retry-After-Ms": "5"}, 0.005),
    ({"Retry-After-Ms": "0"}, 0.0),
    ({"Retry-After-Ms": " 1250 "}, 1.25),
    ({"Retry-After-Ms": "0001250"}, 1.25),
    ({"Retry-After-Ms": "604800000"}, 604800.0),
    ({"Retry-After-Ms": "604800000", "Retry-After": "garbage"}, 604800.0),
    ({"Retry-After": "3"}, 3.0),
    ({"Retry-After": "5", "Retry-After-Ms": "1250"}, 5.0),
    ({"Retry-After": "garbage", "Retry-After-Ms": "1250"}, 1.25),
])
def test_retry_after_ms_is_bounded_precise_and_standard_precedence(monkeypatch, headers, expected):
    def request(req, timeout):
        raise _http_error(429, headers=headers)

    monkeypatch.setattr("urllib.request.urlopen", request)
    with pytest.raises(ModelUnavailable) as caught:
        HttpModel(ModelConfig(model="picked")).complete([])
    failure = caught.value
    assert failure.kind == "rate_limited"
    assert failure.status == 429
    assert failure.retry_after_s == expected
    assert failure.usage_uncertain is False
    assert "Retry-After-Ms" not in str(failure)
    assert "garbage" not in str(failure)


@pytest.mark.parametrize("raw", [
    "", "   ", "not-a-number", "-5", "+5", "1.25", "nan", "inf", "-inf",
    "１２５０", "1250ms", "0x10", "604800001", "9" * 80, "9" * 10000,
], ids=[
    "empty", "spaces", "word", "negative", "plus", "decimal-seconds", "nan", "inf",
    "negative-inf", "fullwidth-digits", "unit-suffix", "hex", "over-7d", "eighty-digits",
    "ten-thousand-digits",
])
def test_invalid_retry_after_ms_never_raises_or_leaks_header(monkeypatch, raw):
    def request(req, timeout):
        raise _http_error(429, headers={"Retry-After-Ms": raw})

    monkeypatch.setattr("urllib.request.urlopen", request)
    with pytest.raises(ModelUnavailable) as caught:
        HttpModel(ModelConfig(model="picked")).complete([])
    failure = caught.value
    assert failure.kind == "http_429" and failure.status == 429
    assert failure.retry_after_s is None
    assert failure.reason == ""
    assert "Retry-After-Ms" not in str(failure)
    if raw.strip():
        assert raw.strip() not in str(failure)


@pytest.mark.parametrize(("headers", "expected"), [
    ({"retry-after-ms": "1250"}, 1.25),
    ({"retry-after": "5", "Retry-After-Ms": "1250"}, 5.0),
    ({"Retry-After": "garbage", "retry-after-ms": "1250"}, 1.25),
    ({"RETRY-AFTER": "7", "retry-after-ms": "1250"}, 7.0),
    ({"retry-after": "garbage", "RETRY-AFTER-MS": "1250"}, 1.25),
], ids=[
    "lowercase-ms-only", "mixed-standard-wins", "mixed-invalid-standard-ms-fallback",
    "uppercase-standard-wins", "uppercase-ms-fallback",
])
def test_plain_dict_retry_headers_are_case_insensitive_with_precedence(monkeypatch, headers, expected):
    def request(req, timeout):
        raise _http_error(429, headers=headers)

    monkeypatch.setattr("urllib.request.urlopen", request)
    with pytest.raises(ModelUnavailable) as caught:
        HttpModel(ModelConfig(model="picked")).complete([])
    failure = caught.value
    assert (failure.kind, failure.status, failure.retry_after_s, failure.usage_uncertain) == (
        "rate_limited", 429, expected, False,
    )
    assert failure.fallback_allowed is True and failure.retryable is True
    assert "Retry-After-Ms" not in str(failure)
    assert "garbage" not in str(failure)


class _PlainHeaderMapping(Mapping):
    def __init__(self, data):
        self._data = dict(data)

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)


@pytest.mark.parametrize(("headers", "expected_kind", "expected"), [
    (_PlainHeaderMapping({"retry-after-ms": "1250"}), "rate_limited", 1.25),
    (_PlainHeaderMapping({"retry-after": "5", "Retry-After-Ms": "1250"}), "rate_limited", 5.0),
    (_PlainHeaderMapping({0: "1250", None: "1250", ("retry-after-ms",): "1250"}), "http_429", None),
    (_PlainHeaderMapping({0: "1250", "retry-after-ms": "1250"}), "rate_limited", 1.25),
    ({0: "1250", None: "1250", ("retry-after-ms",): "1250"}, "http_429", None),
    ({0: "1250", "retry-after-ms": "1250"}, "rate_limited", 1.25),
    ({"retry-after-ms": 1250, "Retry-After": 3}, "http_429", None),
    ({"retry-after-ms": None, "retry-after": {"value": "1250"}}, "http_429", None),
], ids=[
    "mapping-lowercase-ms", "mapping-mixed-precedence", "mapping-non-string-keys-only",
    "mapping-non-string-key-plus-valid", "dict-non-string-keys-only",
    "dict-non-string-key-plus-valid", "non-string-values", "none-and-dict-values",
])
def test_header_lookup_handles_mapping_items_and_non_string_keys_or_values(
    monkeypatch, headers, expected_kind, expected,
):
    def request(req, timeout):
        raise _http_error(429, headers=headers)

    monkeypatch.setattr("urllib.request.urlopen", request)
    with pytest.raises(ModelUnavailable) as caught:
        HttpModel(ModelConfig(model="picked")).complete([])
    failure = caught.value
    assert (failure.kind, failure.status, failure.retry_after_s, failure.usage_uncertain) == (
        expected_kind, 429, expected, False,
    )
    assert "Retry-After-Ms" not in str(failure)


def test_http_message_case_insensitive_headers_remain_supported(monkeypatch):
    cases = []
    lower = HTTPMessage()
    lower["retry-after-ms"] = "1250"
    cases.append((lower, 1.25))
    mixed = HTTPMessage()
    mixed["retry-after"] = "5"
    mixed["Retry-After-Ms"] = "1250"
    cases.append((mixed, 5.0))
    fallback = HTTPMessage()
    fallback["Retry-After"] = "garbage"
    fallback["retry-after-ms"] = "1250"
    cases.append((fallback, 1.25))
    for headers, expected in cases:
        def request(req, timeout, headers=headers):
            raise _http_error(429, headers=headers)

        monkeypatch.setattr("urllib.request.urlopen", request)
        with pytest.raises(ModelUnavailable) as caught:
            HttpModel(ModelConfig(model="picked")).complete([])
        assert caught.value.kind == "rate_limited"
        assert caught.value.retry_after_s == expected
        assert "Retry-After-Ms" not in str(caught.value)
    quota_headers = HTTPMessage()
    quota_headers["Content-Type"] = "application/json"
    quota_headers["retry-after-ms"] = "1250"
    response = io.BytesIO(json.dumps({"base_resp": {"status_code": 2056}}).encode())
    response.headers = quota_headers
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: response)
    with pytest.raises(ModelUnavailable) as caught:
        HttpModel(ModelConfig(model="picked")).complete([])
    assert caught.value.kind == "quota_exhausted" and caught.value.status == 200
    assert caught.value.retry_after_s == 1.25
    assert "Retry-After-Ms" not in str(caught.value)


@pytest.mark.parametrize(("headers", "expected"), [
    ({"Content-Type": "application/json", "Retry-After-Ms": "1250"}, 1.25),
    ({"Content-Type": "application/json", "Retry-After": "7", "Retry-After-Ms": "1250"}, 7.0),
    ({"Content-Type": "application/json", "Retry-After": "garbage", "Retry-After-Ms": "1250"}, 1.25),
    ({"Content-Type": "application/json", "retry-after-ms": "1250"}, 1.25),
    ({"Content-Type": "application/json", "retry-after": "7", "Retry-After-Ms": "1250"}, 7.0),
    ({"Content-Type": "application/json", "Retry-After": "garbage", "retry-after-ms": "1250"}, 1.25),
], ids=[
    "exact-ms", "exact-standard-wins", "exact-invalid-standard-ms-fallback",
    "lowercase-ms", "mixed-standard-wins", "mixed-invalid-standard-ms-fallback",
])
def test_quota_exhausted_json_response_uses_bounded_retry_after_ms_hint(monkeypatch, headers, expected):
    class _JsonResponse(io.BytesIO):
        pass

    def request(req, timeout):
        response = _JsonResponse(json.dumps({"base_resp": {"status_code": 2056}}).encode())
        response.headers = headers
        return response

    monkeypatch.setattr("urllib.request.urlopen", request)
    with pytest.raises(ModelUnavailable) as caught:
        HttpModel(ModelConfig(model="picked")).complete([])
    failure = caught.value
    assert failure.kind == "quota_exhausted" and failure.status == 200
    assert failure.retry_after_s == expected
    assert failure.usage_uncertain is False
    assert "Retry-After-Ms" not in str(failure)
    assert "garbage" not in str(failure)
