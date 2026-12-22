"""A20 producer proof: no token ceiling reaches the provider wire.

Only loopback HTTP fixtures run here. They capture the actual decoded request,
not a reconstructed expectation, and no provider credential is used.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sqwidix.compare import _profile_fields
from sqwidix.config import ConfigError, ModelConfig, parse
from sqwidix.config_dump import dump_json
from sqwidix.model import HttpModel


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))


class Provider:
    """Capture complete JSON requests and return a finite loopback reply."""

    def __init__(self, *, stream: bool = False) -> None:
        self.requests: list[dict] = []
        self.stream = stream

    def __call__(self, request, timeout):
        assert timeout is None or timeout > 0
        self.requests.append(json.loads(request.data))
        if self.stream:
            payload = {
                "id": "synthetic", "choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
            body = f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n"
        else:
            body = json.dumps({
                "id": "synthetic",
                "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            })
        from io import BytesIO

        class Response(BytesIO):
            headers = {"Content-Type": "text/event-stream"} if self.stream else {"Content-Type": "application/json"}
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        return Response(body.encode())


def model(provider: Provider, *, stream: bool = False) -> HttpModel:
    instance = HttpModel(ModelConfig(model="test-model", base_url="http://127.0.0.1:1/v1", stream=stream))
    instance._open = provider
    return instance


@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
def test_complete_actual_json_has_no_token_cap(stream: bool) -> None:
    provider = Provider(stream=stream)
    reply = model(provider, stream=stream).complete([{"role": "user", "content": "test prompt"}])
    assert reply.text == "OK"
    (request,) = provider.requests
    assert set(request) == {"model", "messages"} | ({"stream", "stream_options"} if stream else set())
    assert "max_tokens" not in request and "max_completion_tokens" not in request
    assert request["model"] == "test-model"
    assert request["messages"] == [{"role": "user", "content": "test prompt"}]


def test_probe_sends_no_64_or_configured_ceiling() -> None:
    provider = Provider()
    probe = model(provider).probe_generation()
    assert probe.ok
    (request,) = provider.requests
    assert set(request) == {"model", "messages"}
    assert 64 not in request.values()
    assert not any("tokens" in key for key in request)


@pytest.mark.parametrize("field", ["max_output_tokens", "provider_max_output_tokens"])
@pytest.mark.parametrize("value", [None, "off", 0, 64, 8192], ids=["null", "off", "zero", "probe64", "legacy8192"])
def test_legacy_model_caps_are_typed_migration_errors(field: str, value: object) -> None:
    with pytest.raises(ConfigError, match=field) as exc:
        parse({"model": {field: value}})
    assert "A20" in str(exc.value)
    assert "[limits].seconds" in str(exc.value)
    assert "[limits].steps" in str(exc.value)


@pytest.mark.parametrize("route", ["fallback", "mini", "architect", "editor"])
def test_legacy_caps_rejected_in_nested_routes(route: str) -> None:
    route_value = {"model": "m", "base_url": "http://127.0.0.1:1/v1", "max_output_tokens": None}
    with pytest.raises(ConfigError, match=rf"\[model\.{route}\]\.max_output_tokens.*A20"):
        parse({"model": {route: route_value}})


def test_legacy_caps_rejected_in_named_profiles() -> None:
    profiles = {"work": {"model": "m", "base_url": "http://127.0.0.1:1/v1", "provider_max_output_tokens": "off"}}
    with pytest.raises(ConfigError, match=rf"\[profiles\.work\]\.provider_max_output_tokens.*A20"):
        parse({"profiles": profiles})


def test_model_config_is_constructible_without_provider_cap() -> None:
    cfg = parse({"model": {"model": "m"}, "limits": {"seconds": 2.5, "steps": 4, "cycles": 2}})
    assert cfg.limits.seconds == 2.5
    assert (cfg.limits.steps, cfg.limits.cycles) == (4, 2)
    for field in ("max_output_tokens", "provider_max_output_tokens"):
        assert not hasattr(cfg.model, field)
        assert field not in json.loads(dump_json(cfg))["model"]
        with pytest.raises(TypeError):
            ModelConfig(**{field: None})


def test_compare_serialization_omits_and_cannot_restore_caps(tmp_path: Path) -> None:
    profile = ModelConfig(model="m", base_url="http://127.0.0.1:1/v1", timeout=30)
    fields = _profile_fields(profile, tmp_path)
    assert "max_output_tokens" not in fields
    assert "provider_max_output_tokens" not in fields
    saved = parse(json.loads(dump_json(parse({"model": fields}))))
    assert saved.model.model == "m"
    for field in ("max_output_tokens", "provider_max_output_tokens"):
        fields[field] = 8192
        with pytest.raises(ConfigError, match=field):
            parse({"model": fields})
        del fields[field]
