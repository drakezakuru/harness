"""P38: валидаторы keyscan для huggingface/elevenlabs/anthropic/cohere/replicate."""

from __future__ import annotations

import httpx
import pytest

from swarmdeck.services import keyscan_validators as kv

KEY = "sk-test-1234567890abcdef"


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "path", "header", "expected"),
    [
        ("huggingface", "/api/whoami-v2", "authorization", f"Bearer {KEY}"),
        ("elevenlabs", "/v1/user", "xi-api-key", KEY),
        ("anthropic", "/v1/models", "x-api-key", KEY),
        ("cohere", "/v1/models", "authorization", f"Bearer {KEY}"),
        ("replicate", "/v1/account", "authorization", f"Bearer {KEY}"),
    ],
)
async def test_validator_uses_official_probe_and_expected_header(provider, path, header, expected):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["header"] = request.headers.get(header)
        seen["version"] = request.headers.get("anthropic-version")
        return httpx.Response(200, json={"ok": True})

    async with client(handler) as http:
        result = await kv.validate_key(provider, KEY, client=http)

    assert result.provider == provider
    assert result.status == "live" and result.http_status == 200
    assert seen["path"] == path and seen["header"] == expected
    if provider == "anthropic":
        assert seen["version"] == "2023-06-01"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, "live"),
        (204, "live"),
        (400, "live-unprobed"),
        (401, "dead"),
        (403, "dead"),
        (404, "live-unprobed"),
        (422, "live-unprobed"),
        (402, "no-funds"),
        (429, "live-limited"),
        (500, "unknown"),
        (503, "unknown"),
        (418, "unknown"),
    ],
)
def test_http_status_mapping_matches_keyscan_vocabulary(status, expected):
    result, _reason = kv.classify_http(status)
    assert result == expected


@pytest.mark.asyncio
async def test_validator_result_has_no_body_and_no_raw_key():
    def handler(_request):
        return httpx.Response(401, json={"detail": f"invalid key {KEY}"})

    async with client(handler) as http:
        result = await kv.validate_key("cohere", KEY, client=http)

    payload = result.as_finding(
        ts="2026-10-19T00:00:00Z",
        masked=kv.mask_key(KEY),
        sha256="f" * 64,
        source="github: test",
    )
    assert result.status == "dead" and result.reason == "unauthorized"
    assert set(payload) == {"ts", "provider", "masked", "sha256", "valid", "source"}
    assert KEY not in str(payload)
    assert payload["masked"].startswith("sk-t") and payload["masked"].endswith("cdef")


def test_mask_short_keys_returns_no_characters():
    assert kv.mask_key("short") == "…"
    assert kv.mask_key(KEY) == "sk-t…cdef"


@pytest.mark.asyncio
async def test_network_error_is_unknown_not_a_crash():
    def handler(_request):
        raise httpx.ConnectError("offline")

    async with client(handler) as http:
        result = await kv.validate_key("replicate", KEY, client=http)
    assert result.status == "unknown" and result.http_status is None
    assert result.reason == "network_error"


@pytest.mark.asyncio
async def test_empty_key_is_dead_without_a_request():
    called = []

    def handler(_request):
        called.append(True)
        return httpx.Response(200)

    async with client(handler) as http:
        result = await kv.validate_key("huggingface", "  ", client=http)
    assert result.status == "dead" and result.reason == "empty_key"
    assert called == []


def test_registry_contains_exactly_the_five_requested_validators():
    assert set(kv.validators()) == {
        "huggingface",
        "elevenlabs",
        "anthropic",
        "cohere",
        "replicate",
    }
    with pytest.raises(ValueError):
        kv.probe_for("unknown-provider")
