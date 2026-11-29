"""L8-QUOTA-CLASS: классы отказов провайдера, reset-время, бэкофф с потолком и синтетические сообщения."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from swarmdeck.gateway import chat
from swarmdeck.services import provider_errors as pe

NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)
CLS = pe.ProviderErrorClass


def classify(status, headers=None, body=None):
    return pe.classify_provider_error(status, headers, body, now=NOW)


# ---- классы различаются ------------------------------------------------------------------------------


def test_quota_markers_in_429_body_are_quota_exhausted_not_rate_limited():
    for body in (
        {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}},
        {"error": {"message": "Your credit balance is too low"}},
        {"error": {"message": "insufficient credits"}},
        {"error": {"message": "RESOURCE_EXHAUSTED: free tier limit"}},
    ):
        got = classify(429, body=json.dumps(body))
        assert got.error_class is CLS.quota_exhausted, body


def test_plain_429_is_rate_limited_and_402_is_quota():
    assert classify(429, body='{"error":"rate limit exceeded"}').error_class is CLS.rate_limited
    assert classify(429).error_class is CLS.rate_limited
    assert classify(402, body='{"error":"payment required"}').error_class is CLS.quota_exhausted


def test_auth_invalid_is_separate_from_network_and_policy_403():
    assert classify(401).error_class is CLS.auth_invalid
    assert classify(403, body='{"error":{"message":"invalid api key"}}').error_class is CLS.auth_invalid
    assert classify(403, body='{"error":{"type":"authentication_error"}}').error_class is CLS.auth_invalid
    # 403 без маркеров ключа (политика/гео) — не auth_invalid и не сеть
    assert classify(403, body='{"error":"forbidden region"}').error_class is CLS.provider_unavailable


def test_network_and_request_classes():
    assert classify(503).error_class is CLS.network
    assert classify(500).error_class is CLS.network
    assert classify(408).error_class is CLS.network
    assert classify(400).error_class is CLS.request_invalid
    assert classify(422).error_class is CLS.request_invalid


def test_quota_and_auth_are_not_retryable_network_classes():
    assert CLS.quota_exhausted not in (CLS.network, CLS.rate_limited)
    assert CLS.auth_invalid not in (CLS.network, CLS.rate_limited)


# ---- reset-время из заголовков и тела ------------------------------------------------------------------


def test_retry_after_seconds_and_http_date():
    assert pe.parse_reset_ms({"Retry-After": "120"}, now=NOW) == 120_000
    moment = NOW + timedelta(seconds=90)
    got = pe.parse_reset_ms({"Retry-After": moment.strftime("%a, %d %b %Y %H:%M:%S GMT")}, now=NOW)
    assert 89_000 <= got <= 90_000


def test_ratelimit_reset_headers_epoch_and_durations():
    epoch = int((NOW + timedelta(seconds=45)).timestamp())
    assert 44_000 <= pe.parse_reset_ms({"x-ratelimit-reset": str(epoch)}, now=NOW) <= 45_000
    assert pe.parse_reset_ms({"x-ratelimit-reset-requests": "6s"}, now=NOW) == 6_000
    assert pe.parse_reset_ms({"x-ratelimit-reset-tokens": "1m30s"}, now=NOW) == 90_000
    assert pe.parse_reset_ms({"x-ratelimit-reset-requests": "120ms"}, now=NOW) == pe.MIN_WAIT_MS
    assert pe.parse_reset_ms({"x-ratelimit-reset-requests": "30"}, now=NOW) == 30_000


def test_anthropic_reset_header_iso_time():
    moment = (NOW + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    got = pe.parse_reset_ms({"anthropic-ratelimit-requests-reset": moment}, now=NOW)
    assert 29_000 <= got <= 30_000


def test_reset_from_error_body_text():
    assert pe.parse_reset_ms(None, "Please try again in 20s", now=NOW) == 20_000
    assert pe.parse_reset_ms(None, "rate limited, try again in 1m30s", now=NOW) == 90_000
    assert pe.parse_reset_ms(None, "try again in 2 minutes", now=NOW) == 120_000
    reset = (NOW + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    assert pe.parse_reset_ms(None, f"Your quota will reset at {reset}", now=NOW) == 3 * 3_600_000


def test_missing_reset_is_none_and_past_reset_is_minimal_wait():
    assert pe.parse_reset_ms({}, '{"error":"x"}', now=NOW) is None
    assert pe.parse_reset_ms(None, None, now=NOW) is None
    assert pe.parse_reset_ms({"Retry-After": "0"}, now=NOW) == pe.MIN_WAIT_MS
    past = (NOW - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    assert pe.parse_reset_ms(None, f"reset at {past}", now=NOW) == pe.MIN_WAIT_MS


def test_classified_error_carries_reset_at_and_clamps_by_class():
    got = classify(429, {"Retry-After": "120"}, '{"error":"rate limit"}')
    assert got.retry_after_ms == 120_000 and got.reset_at == NOW + timedelta(milliseconds=120_000)
    # короткий лимит частоты — не дольше часа; квота держит реальный reset, но не дольше суток
    assert classify(429, {"Retry-After": "7200"}).retry_after_ms == pe.RATE_LIMIT_MAX_MS
    quota = classify(429, {"Retry-After": "172800"}, '{"error":{"code":"insufficient_quota"}}')
    assert quota.retry_after_ms == pe.QUOTA_MAX_MS
    assert quota.reset_at == NOW + timedelta(milliseconds=pe.QUOTA_MAX_MS)


def test_quota_without_named_reset_has_no_wait_time():
    got = classify(429, body='{"error":{"code":"insufficient_quota"}}')
    assert got.error_class is CLS.quota_exhausted and got.retry_after_ms is None and got.reset_at is None


# ---- экспоненциальный бэкофф с потолком ----------------------------------------------------------------


def test_backoff_is_exponential_and_capped():
    assert pe.exponential_backoff_ms(0) == 1_000
    assert pe.exponential_backoff_ms(1) == 2_000
    assert pe.exponential_backoff_ms(5) == 32_000
    assert pe.exponential_backoff_ms(20) == pe.BACKOFF_CAP_MS
    assert pe.exponential_backoff_ms(1000) == pe.BACKOFF_CAP_MS
    with pytest.raises(ValueError):
        pe.exponential_backoff_ms(-1)


# ---- синтетические сообщения не считаются пользовательскими запросами -----------------------------------


def test_synthetic_messages_are_recognised():
    assert pe.is_synthetic_message({"role": "tool", "content": "результат", "tool_call_id": "c1"})
    assert pe.is_synthetic_message({"role": "system", "content": "служебное"})
    assert pe.is_synthetic_message({"role": "user", "synthetic": True, "content": "x"})
    assert pe.is_synthetic_message({"role": "user", "name": "tool_attachment", "content": "x"})
    assert pe.is_synthetic_message({"role": "user", "content": "<tool-attachment>файл</tool-attachment>"})
    assert pe.is_synthetic_message({"role": "user", "content": "[tool-attachment] файл"})
    assert not pe.is_synthetic_message({"role": "user", "content": "привет"})
    assert not pe.is_synthetic_message({"role": "assistant", "content": "ответ"})


def test_count_user_requests_ignores_synthetic_and_service_messages():
    messages = [
        {"role": "system", "content": "ты агент"},
        {"role": "user", "content": "задача"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "content": "результат инструмента", "tool_call_id": "c1"},
        {"role": "user", "name": "tool_attachment", "content": "<tool-attachment>вложение</tool-attachment>"},
        {"role": "user", "content": "уточнение"},
    ]
    assert pe.count_user_requests(messages) == 2
    assert pe.count_user_requests([]) == 0
    assert pe.count_user_requests(None) == 0
    assert pe.count_user_requests([{"role": "tool", "content": "x"}]) == 0


def test_chat_request_user_request_count():
    def request(messages):
        return chat.parse_chat_request(json.dumps({"model": "m", "messages": messages}).encode())

    assert request([{"role": "user", "content": "привет"}]).user_request_count == 1
    assert request(
        [{"role": "system", "content": "s"}, {"role": "tool", "content": "t", "tool_call_id": "c"}]
    ).user_request_count == 0
    assert request(
        [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]
    ).user_request_count == 2
    assert request(
        [{"role": "user", "name": "tool_attachment", "content": "вложение"}]
    ).user_request_count == 0


# ---- хвост лога агента ----------------------------------------------------------------------------------


def test_provider_log_classification():
    assert pe.classify_provider_log("Error: 429 insufficient_quota") is CLS.quota_exhausted
    assert pe.classify_provider_log("You exceeded your current quota") is CLS.quota_exhausted
    assert pe.classify_provider_log("402 payment required") is CLS.quota_exhausted
    assert pe.classify_provider_log("401 Unauthorized: invalid api key") is CLS.auth_invalid
    assert pe.classify_provider_log("authentication_error: incorrect api key provided") is CLS.auth_invalid
    # короткий лимит частоты и прочий мусор не требуют смены провайдера
    assert pe.classify_provider_log("429 rate limit exceeded, retry later") is None
    assert pe.classify_provider_log("connection reset by peer") is None
    assert pe.classify_provider_log("") is None
    assert pe.classify_provider_log(None) is None
