"""Offline trusted-route and live-ack validation tests; no external network."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from sqwidix.config import MODEL_KEY
from sqwidix.model import HttpModel, ModelDeadline, ModelReply
from sqwidix.nextgen_provider_runtime import (
    ProviderComposition, ProviderReviewerGateway, ProviderRoute, read_private_json,
)
from sqwidix.nextgen_review_models import ReviewError, canonical


def route(tmp_path: Path, *, model: str = "mock-primary", offline: bool = True) -> ProviderRoute:
    key = tmp_path / (model + ".key")
    key.write_text(MODEL_KEY + "=offline-test-value\n")
    key.chmod(0o600)
    return ProviderRoute("http://127.0.0.1:65535/v1", model, str(key), 5.0, offline=offline)


def composition(tmp_path: Path, *, live: bool = False) -> ProviderComposition:
    primary = route(tmp_path, offline=not live)
    return ProviderComposition(
        str(tmp_path), "impl/nextgen-provider-test", "a" * 40, "b" * 40,
        "provider-test", "task-one", "docs/result.txt", "offline candidate\n",
        30.0, "owner:one-time-live:test-ack" if live else "offline:loopback-mock:test-ack",
        "sha256:" + "c" * 64, primary,
    )


def gateway_for(value: ProviderComposition, tmp_path: Path) -> ProviderReviewerGateway:
    path = tmp_path / "review-config.json"
    path.write_bytes(canonical(value.reviewer_payload()))
    path.chmod(0o600)
    return value.reviewer_gateway(str(path))


def test_non_loopback_and_non_file_secret_authority_are_rejected(tmp_path):
    key = tmp_path / "key"
    key.write_text(MODEL_KEY + "=offline-test-value\n")
    key.chmod(0o600)
    for url in ("https://provider.invalid/v1", "http://localhost/v1", "http://user:pass@127.0.0.1/v1"):
        with pytest.raises(ValueError):
            ProviderRoute(url, "mock", str(key), 5.0, offline=True)
    for reference in ("env:OFFLINE_TEST_KEY", "!printf unused", "relative.key"):
        with pytest.raises(ValueError):
            ProviderRoute("http://127.0.0.1/v1", "mock", reference, 5.0, offline=True)


def test_composition_is_typed_non_fixture_and_four_bounded_steps(tmp_path):
    value = composition(tmp_path)
    assert value.budget.steps == 4 and value.budget.cycles == 1
    assert value.executor_payload()["model"]["retry_max"] == 0
    assert "fallback" not in value.executor_payload()["model"]
    assert "max_tokens" not in json.dumps(value.executor_payload())
    assert value.review_spec("review-one", "correlation", tmp_path / "review", value.budget).required_checks[0].argv[-2:] == (
        "docs/result.txt", "offline candidate\n")
    value.assert_credentials()
    (tmp_path / "mock-primary.key").unlink()
    with pytest.raises(ValueError, match="credentials_unavailable"):
        value.assert_credentials()
    with pytest.raises(ValueError):
        read_private_json(tmp_path / "missing.json")


def test_private_config_rejects_group_access_and_noncanonical_bytes(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"z":1,"a":2}')
    path.chmod(0o600)
    with pytest.raises(ValueError, match="canonical"):
        read_private_json(path)
    path.write_text('{"a":2,"z":1}')
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private_config"):
        read_private_json(path)


def test_gateway_checks_profile_and_propagates_real_remaining_seconds(tmp_path, monkeypatch):
    configured = composition(tmp_path)
    gateway = gateway_for(configured, tmp_path)
    profile = configured.profiles()[0]
    observed = []

    class RecordingModel(HttpModel):
        def __init__(self):
            pass

        def complete_with_timeout(self, messages, remaining):
            observed.append((messages, remaining))
            return ModelReply('{"schema_version":1}', finish_reason="stop", used_fallback=False)

    model = RecordingModel()
    monkeypatch.setattr("sqwidix.cli._local_model", lambda _cfg, **_kwargs: model)
    reply = gateway.complete(profile, [{"role": "user", "content": "bounded"}], remaining_seconds=3.25)
    assert reply.model_identity == "mock-primary"
    assert reply.fallback_identities == ()
    assert observed == [([{"role": "user", "content": "bounded"}], 3.25)]
    wrong = configured.profiles()[1]
    object.__setattr__(wrong, "model_identity", "unapproved-model")
    assert not gateway.available(wrong)
    with pytest.raises(ReviewError, match="model_identity_mismatch"):
        gateway.complete(wrong, [], remaining_seconds=1.0)


def test_gateway_config_tamper_stops_before_model_construction(tmp_path, monkeypatch):
    configured = composition(tmp_path)
    gateway = gateway_for(configured, tmp_path)
    path = tmp_path / "review-config.json"
    path.write_bytes(canonical({**configured.reviewer_payload(), "unexpected": True}))
    path.chmod(0o600)
    monkeypatch.setattr("sqwidix.cli._local_model", lambda _cfg, **_kwargs: (_ for _ in ()).throw(
        AssertionError("model construction must not follow a changed config")))
    with pytest.raises(ReviewError, match="provider_config_mismatch|provider_config_invalid"):
        gateway.complete(configured.profiles()[0], [], remaining_seconds=1.0)


def test_private_reader_closes_real_descriptors_on_success_and_failure(tmp_path):
    def targets():
        result = set()
        for entry in os.listdir("/proc/self/fd"):
            try:
                result.add(os.readlink("/proc/self/fd/" + entry))
            except FileNotFoundError:
                pass
        return result

    path = tmp_path / "reader.json"
    baseline = targets()
    path.write_bytes(canonical({"a": 1}))
    path.chmod(0o600)
    assert read_private_json(path)[0] == {"a": 1}
    assert targets() == baseline
    path.write_bytes(b"not-json")
    with pytest.raises(ValueError):
        read_private_json(path)
    assert targets() == baseline
    path.write_bytes(canonical({"a": 1}))
    path.chmod(0o644)
    with pytest.raises(ValueError):
        read_private_json(path)
    assert targets() == baseline


def test_gateway_deadline_is_typed_and_never_fakes_a_route(tmp_path, monkeypatch):
    configured = composition(tmp_path)
    gateway = gateway_for(configured, tmp_path)
    profile = configured.profiles()[0]

    class DeadlineModel(HttpModel):
        def __init__(self):
            pass

        def complete_with_timeout(self, _messages, _remaining):
            raise ModelDeadline("offline deadline")

    monkeypatch.setattr("sqwidix.cli._local_model", lambda _cfg, **_kwargs: DeadlineModel())
    with pytest.raises(ReviewError, match="review_timeout"):
        gateway.complete(profile, [], remaining_seconds=0.5)
    with pytest.raises(ReviewError, match="review_timeout"):
        gateway.complete(profile, [], remaining_seconds=0)
