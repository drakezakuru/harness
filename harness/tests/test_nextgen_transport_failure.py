"""Offline observation at the real HttpModel/ProviderCallBudget failure boundary."""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import threading
import urllib.error
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import sqwidix.nextgen_provider_inspection as provider_inspection

from sqwidix.config import ModelConfig
from sqwidix.atomic_write import file_identity
from sqwidix.cli import main
from sqwidix.model import (
    FallbackModel, HttpModel, ModelUnavailable, ProviderCallEntitlement,
    ProviderCallLimit, validate_provider_call_receipt,
)
from sqwidix.nextgen_transport_failure import (
    MAX_RECORD_BYTES, TransportFailureObservationError,
)
from sqwidix.port import ToolError

CANARY = "CANARY_NG_TF_7f3dc9_DO_NOT_RECORD"
OBSERVED_AT = 1700000000


def _canonical(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _sidecar(receipt: Path, ordinal: int) -> Path:
    receipt_directory = receipt.parent
    root = receipt_directory.with_name(receipt_directory.name + ".transport-failures")
    allocation_digest = hashlib.sha256(receipt.name.encode()).hexdigest()[:24]
    return root / allocation_digest / f"attempt-{ordinal:04d}.json"


def _private_evidence_parent(path: Path) -> None:
    for directory in (path.parent.parent, path.parent):
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)


def _success(text: str = "synthetic answer") -> bytes:
    return json.dumps({
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }).encode()


@contextmanager
def _loopback(respond):
    """One controlled local server; responder(path, request_body, ordinal) -> response."""
    calls = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            request_body = json.loads(self.rfile.read(size))
            with lock:
                calls.append({"path": self.path, "body": request_body})
                ordinal = len(calls)
            status, payload, headers, reason = respond(self.path, request_body, ordinal)
            if isinstance(payload, (dict, list)):
                payload = json.dumps(payload).encode()
            self.send_response(status, message=reason)
            for name, value in headers.items():
                self.send_header(name, value)
            if not any(name.lower() == "content-type" for name in headers):
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive(), "loopback server did not close"


def _503_with_canary(_path, _body, _ordinal):
    return 503, {"error": {"message": CANARY}}, {"Retry-After": "3"}, CANARY


def _cfg(url: str, *, model: str = "mock", stream: bool = False) -> ModelConfig:
    # No key_file or credential lookup: this is an unauthenticated local mock.
    return ModelConfig(
        base_url=url, model=model, timeout=2.0, retry_max=0, empty_retries=0, stream=stream,
    )


def test_real_http_503_records_bounded_evidence_without_refund_sleep_or_replay(tmp_path, monkeypatch):
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT + 0.75)
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 2).create(receipt_path=receipt_path)
    sleep_calls = []
    with _loopback(_503_with_canary) as (url, calls):
        model = HttpModel(
            _cfg(url + "/v1?fixture=" + CANARY), provider_call_budget=budget,
            retry_max=0, sleep=sleep_calls.append,
        )
        messages = [{"role": "user", "content": CANARY}]
        with pytest.raises(ModelUnavailable) as first_failure:
            model.complete_step(messages, remaining=5.0, require_known_usage=False)
        first_path = _sidecar(receipt_path, 1)
        first_bytes = first_path.read_bytes()
        first = json.loads(first_bytes)
        first_receipt = json.loads(receipt_path.read_bytes())

        assert type(first_failure.value) is ModelUnavailable
        assert (first_failure.value.kind, first_failure.value.status) == ("server_error", 503)
        assert first_failure.value.usage_uncertain is True
        assert first == {
            "format": "nextgen.provider-transport-failure.v1",
            "attempt_ordinal": 1,
            "allocation": {
                "role": "builder", "limit": 2, "reserved_attempts": 1,
                "transport_started": 1, "transport_completed": 0, "transport_incomplete": 1,
                "blocked_attempts": 0, "remaining_allocation": 1,
            },
            "kind": "server_error", "http_status": 503, "retry_after_seconds": 3.0,
            "observed_at_unix_s": OBSERVED_AT, "usage_uncertain": True,
            "response_field_observed": True, "model_verified": False,
            "next_attempt_authorization": "owner_reconcile_and_new_ack_required",
            "new_attempt_exact_bindings": ["source", "config", "target", "argv"],
            "retry_eligibility": "owner_reconcile_and_new_ack_required",
            "automatic_retry": "forbidden", "retry_after_hint_only": True,
        }
        assert first_bytes == _canonical(first)
        assert len(first_bytes) <= MAX_RECORD_BYTES
        assert hashlib.sha256(first_bytes).hexdigest() == hashlib.sha256(_canonical(first)).hexdigest()
        assert stat.S_IMODE(first_path.stat().st_mode) == 0o600
        assert (first_receipt["reserved_attempts"], first_receipt["transport_started"],
                first_receipt["transport_completed"], first_receipt["transport_incomplete"]) == (1, 1, 0, 1)

        with pytest.raises(ModelUnavailable, match="server_error"):
            model.complete_step(messages, remaining=5.0, require_known_usage=False)
        assert first_path.read_bytes() == first_bytes
        second = json.loads(_sidecar(receipt_path, 2).read_bytes())
        assert second["attempt_ordinal"] == 2
        assert second["allocation"]["reserved_attempts"] == second["allocation"]["transport_started"] == 2
        assert second["allocation"]["transport_completed"] == 0

        with pytest.raises(ProviderCallLimit):
            model.complete_step(messages, remaining=5.0, require_known_usage=False)
        assert len(calls) == 2
        assert sleep_calls == []
        assert sorted(path.name for path in tmp_path.iterdir()) == ["provider-call-receipt.json"]
        assert sorted(path.name for path in _sidecar(receipt_path, 1).parent.iterdir()) == [
            "attempt-0001.json", "attempt-0002.json",
        ]

    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt == budget.receipt()
    assert receipt_path.read_bytes() == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"]) == (2, 2, 0)
    assert (receipt["transport_incomplete"], receipt["blocked_attempts"], receipt["remaining_allocation"]) == (2, 1, 0)
    for path in (receipt_path, _sidecar(receipt_path, 1), _sidecar(receipt_path, 2)):
        assert CANARY not in path.read_text(encoding="ascii")


def test_authenticated_refusal_is_not_success_or_retry_permission(tmp_path, monkeypatch):
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("technical", 1).create(receipt_path=receipt_path)

    def refuse(_path, _body, _ordinal):
        return 401, {"error": {"message": CANARY}}, {}, CANARY

    with _loopback(refuse) as (url, calls):
        model = HttpModel(_cfg(url + "/v1?fixture=" + CANARY), provider_call_budget=budget)
        with pytest.raises(ModelUnavailable) as caught:
            model.complete([{"role": "user", "content": CANARY}])
        assert calls and len(calls) == 1
    assert caught.value.kind == "access_denied" and caught.value.usage_uncertain is False
    evidence = json.loads(_sidecar(receipt_path, 1).read_bytes())
    assert evidence["http_status"] == 401
    assert evidence["response_field_observed"] is True
    assert evidence["model_verified"] is False
    assert evidence["usage_uncertain"] is False
    assert evidence["retry_after_seconds"] is None
    assert evidence["retry_eligibility"] == "configuration_refusal_no_retry"
    assert evidence["next_attempt_authorization"] == "owner_reconcile_and_new_ack_required"
    assert evidence["automatic_retry"] == "forbidden"
    assert CANARY not in _sidecar(receipt_path, 1).read_text(encoding="ascii")


def test_unsupported_fields_and_wrong_types_are_conservative_and_sanitized(tmp_path, monkeypatch):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    failure = ModelUnavailable(
        usage_uncertain="not-a-bool", status=True, kind=CANARY,
        retry_after_s=float("nan"), reason=CANARY, model=CANARY,
    )
    failure.unsupported_private_payload = {CANARY: CANARY}

    def stop_at_local_transport(_request, *, timeout):
        raise failure

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", stop_at_local_transport)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: float("inf"))
    model = HttpModel(_cfg("http://127.0.0.1:9/v1?fixture=" + CANARY), provider_call_budget=budget)
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([{"role": "user", "content": CANARY}])
    assert caught.value is failure
    path = _sidecar(receipt_path, 1)
    raw = path.read_bytes()
    evidence = json.loads(raw)
    assert evidence["kind"] == "unknown"
    assert evidence["usage_uncertain"] is True
    assert evidence["http_status"] is None
    assert evidence["retry_after_seconds"] is None
    assert evidence["observed_at_unix_s"] is None
    assert evidence["response_field_observed"] is False
    assert evidence["model_verified"] is False
    assert len(raw) <= MAX_RECORD_BYTES
    assert not {"reason", "body", "model", "url", "headers"} & set(evidence)
    assert CANARY.encode() not in raw


def test_huge_retry_after_collision_is_typed_bounded_and_never_raw_overflow(tmp_path, monkeypatch):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    path = _sidecar(receipt_path, 1)
    original = b"existing-attempt-evidence-must-survive\n"
    _private_evidence_parent(path)
    path.write_bytes(original)
    path.chmod(0o600)
    failure = ModelUnavailable(
        usage_uncertain=False, kind="server_error", status=503,
        retry_after_s=10**10000, reason=CANARY, model=CANARY,
    )
    calls = []

    def fail_local_transport(_request, *, timeout):
        calls.append(timeout)
        raise failure

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", fail_local_transport)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: 10**10000)
    model = HttpModel(_cfg("http://127.0.0.1:9/v1"), provider_call_budget=budget)
    with pytest.raises(TransportFailureObservationError) as caught:
        model.complete([])
    observed = caught.value
    assert observed.observation_error == "collision"
    assert observed.original_failure is failure
    assert observed.retry_after_s is None
    assert observed.usage_uncertain is True  # contradictory 5xx input stays unknown
    assert observed.status == 503 and observed.kind == "server_error"
    assert CANARY not in str(observed)
    assert len(str(observed)) < 512
    assert calls == [2.0]
    assert path.read_bytes() == original
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"]) == (1, 1, 0)
    assert receipt_path.read_bytes() == _canonical(validate_provider_call_receipt(budget.receipt()))


@pytest.mark.parametrize(("kind", "status", "response_observed"), [
    ("server_error", 503, False),
    ("stream_partial", None, False),
    ("stream_truncated", None, False),
])
def test_before_response_kinds_cannot_fabricate_response_or_change_original(
    tmp_path, monkeypatch, kind, status, response_observed,
):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    failure = ModelUnavailable(usage_uncertain=False, kind=kind, status=status, reason=CANARY)
    attempts = []

    def local_failure(_request, *, timeout):
        attempts.append("before_response")
        raise failure

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", local_failure)
    model = HttpModel(_cfg("http://127.0.0.1:9/v1"), provider_call_budget=budget)
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([])
    assert caught.value is failure and caught.value.usage_uncertain is False
    evidence = json.loads(_sidecar(receipt_path, 1).read_bytes())
    assert evidence["kind"] == kind
    assert evidence["http_status"] == status
    assert evidence["usage_uncertain"] is True
    assert evidence["retry_eligibility"] == "owner_reconcile_and_new_ack_required"
    assert evidence["next_attempt_authorization"] == "owner_reconcile_and_new_ack_required"
    assert evidence["model_verified"] is False
    assert evidence["response_field_observed"] is response_observed
    assert attempts == ["before_response"]
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"], budget.receipt()["transport_incomplete"]) == (1, 1, 0, 1)


def test_doctor_generation_is_typed_and_sanitized_with_real_budget(tmp_path, monkeypatch):
    from sqwidix.model import GenerationProbe

    config_path = tmp_path / "sqwidix.toml"
    config_path.write_text(
        '[model]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "picked"\ntimeout = 2\nretry_max = 0\n',
        encoding="utf-8",
    )
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 2).create(receipt_path=receipt_path)
    model = HttpModel(_cfg("http://127.0.0.1:9/v1", model="picked"), provider_call_budget=budget)
    failure = ModelUnavailable(
        usage_uncertain=False, status=418, kind=CANARY, reason=CANARY,
        retry_after_s=10.0, model=CANARY,
    )
    calls = []

    def local_transport(request, *, timeout):
        calls.append(request.get_method())
        if request.full_url.endswith("/models"):
            return io.BytesIO(b'{"data":[{"id":"picked"}]}')
        raise failure

    probes: list[GenerationProbe] = []
    original_probe = model.probe_generation

    def capture_probe():
        probe = original_probe()
        probes.append(probe)
        return probe

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", local_transport)
    monkeypatch.setattr("sqwidix.cli._local_model", lambda _cfg: model)
    monkeypatch.setattr("sqwidix.cli.HttpJevBridge.reachable", lambda _self: True)
    monkeypatch.setattr(model, "probe_generation", capture_probe)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)
    stdout, stderr = io.StringIO(), io.StringIO()
    rc = main(
        ["doctor", "--json", "--test-generation", "--config", str(config_path)],
        stdout=stdout, stderr=stderr,
    )
    public_text = stdout.getvalue() + stderr.getvalue()
    assert rc == 1
    assert CANARY not in public_text
    checks = json.loads(stdout.getvalue())["checks"]
    assert checks["model.generation"]["detail"] == "unknown, HTTP 418, Retry-After 10s"
    assert calls == ["GET", "POST"]
    assert len(probes) == 1
    probe = probes[0]
    assert probe.ok is False
    assert (probe.code, probe.http_status, probe.retry_after_s, probe.usage_uncertain) == (
        "unknown", 418, 10.0, False,
    )
    # Internal exception identity/fields remain available to legacy callbacks.
    assert failure.kind == failure.reason == failure.model == CANARY
    assert failure.status == 418 and failure.retry_after_s == 10.0
    evidence_bytes = _sidecar(receipt_path, 2).read_bytes()
    evidence = json.loads(evidence_bytes)
    assert CANARY.encode() not in evidence_bytes
    assert (evidence["kind"], evidence["http_status"], evidence["retry_after_seconds"]) == (
        "unknown", 418, 10.0,
    )
    assert evidence["model_verified"] is False
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert (receipt["reserved_attempts"], receipt["transport_started"],
            receipt["transport_completed"], receipt["transport_incomplete"]) == (2, 2, 1, 1)
    assert receipt_path.read_bytes() == _canonical(receipt)


def test_giant_status_and_surrogate_fields_never_escape_probe_or_sidecar(tmp_path, monkeypatch):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    hostile_text = CANARY + "\ud800"
    failure = ModelUnavailable(
        usage_uncertain="not-a-bool", status=10**10000, kind=hostile_text,
        reason=hostile_text, model=hostile_text, retry_after_s=-(10**10000),
    )

    def local_failure(_request, *, timeout):
        raise failure

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", local_failure)
    model = HttpModel(_cfg("http://127.0.0.1:9/v1"), provider_call_budget=budget)
    probe = model.probe_generation()
    assert probe.ok is False
    assert probe.detail == "unknown, usage_uncertain"
    assert probe.detail.encode("ascii") == b"unknown, usage_uncertain"
    assert (probe.code, probe.http_status, probe.retry_after_s, probe.usage_uncertain) == (
        "unknown", None, None, True,
    )
    raw = _sidecar(receipt_path, 1).read_bytes()
    evidence = json.loads(raw)
    assert raw.decode("ascii")
    assert CANARY.encode() not in raw
    assert evidence["kind"] == "unknown"
    assert evidence["http_status"] is None
    assert evidence["retry_after_seconds"] is None
    assert evidence["usage_uncertain"] is True
    assert evidence["model_verified"] is False


@pytest.mark.parametrize(("payload", "kind"), [
    (b'data: {"choices":[{"delta":{"reasoning":"partial"}}]}\n\n', "stream_truncated"),
    (b'data: {"choices":[{"delta":{"content":"uncommitted partial"}}]}\n\n', "stream_partial"),
], ids=["truncated", "partial"])
def test_real_http_sse_response_is_observed_without_inventing_status(
    tmp_path, monkeypatch, payload, kind,
):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)

    def truncated_http_response(_path, _body, _ordinal):
        return 200, payload, {"Content-Type": "text/event-stream"}, None

    with _loopback(truncated_http_response) as (url, calls):
        model = HttpModel(_cfg(url + "/v1", stream=True), provider_call_budget=budget)
        with pytest.raises(ModelUnavailable) as caught:
            model.complete([])
        assert len(calls) == 1
    assert caught.value.kind == kind
    assert caught.value.status is None and caught.value.usage_uncertain is True
    evidence = json.loads(_sidecar(receipt_path, 1).read_bytes())
    assert evidence["kind"] == kind
    assert evidence["http_status"] is None
    assert evidence["response_field_observed"] is True
    assert evidence["usage_uncertain"] is True
    assert evidence["model_verified"] is False
    assert evidence["retry_eligibility"] == "owner_reconcile_and_new_ack_required"
    assert evidence["allocation"]["transport_incomplete"] == 1
    assert evidence["allocation"]["transport_started"] == 1
    assert evidence["allocation"]["transport_completed"] == 0


def test_missing_response_evidence_is_null_not_known_absence(tmp_path, monkeypatch):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    failure = ModelUnavailable(usage_uncertain=False, kind="stream_partial", status=None)
    original_record = transport.record_transport_failure

    def erase_observation_evidence(**kwargs):
        assert kwargs["response_observed"] is False
        kwargs["response_observed"] = None
        return original_record(**kwargs)

    monkeypatch.setattr("sqwidix.nextgen_transport_failure.record_transport_failure", erase_observation_evidence)

    def fail_before_response(_request, *, timeout):
        raise failure

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", fail_before_response)
    model = HttpModel(_cfg("http://127.0.0.1:9/v1"), provider_call_budget=budget)
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([])
    assert caught.value is failure and caught.value.usage_uncertain is False
    evidence = json.loads(_sidecar(receipt_path, 1).read_bytes())
    assert "response_field_observed" in evidence
    assert evidence["response_field_observed"] is None
    assert evidence["http_status"] is None
    assert evidence["usage_uncertain"] is True
    assert evidence["model_verified"] is False
    assert _sidecar(receipt_path, 1).read_bytes() == _canonical(evidence)


def test_second_legal_success_keeps_failed_ordinal_and_receipt_bytes(
    tmp_path, monkeypatch,
):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 2).create(receipt_path=receipt_path)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)
    io_unlocked = []
    original_write = transport._publish_private_exclusive

    def checked_write(*args, **kwargs):
        acquired = budget._lock.acquire(blocking=False)
        io_unlocked.append(acquired)
        if acquired:
            budget._lock.release()
        return original_write(*args, **kwargs)

    monkeypatch.setattr("sqwidix.nextgen_transport_failure._publish_private_exclusive", checked_write)

    def fail_then_succeed(path, body, ordinal):
        if ordinal == 1:
            return _503_with_canary(path, body, ordinal)
        return 200, _success("normal recovery"), {}, None

    with _loopback(fail_then_succeed) as (url, calls):
        model = HttpModel(_cfg(url + "/v1"), provider_call_budget=budget)
        with pytest.raises(ModelUnavailable):
            model.complete([])
        first_bytes = _sidecar(receipt_path, 1).read_bytes()
        reply = model.complete([])
        assert len(calls) == 2
    assert reply.text == "normal recovery" and reply.usage_known is True
    assert io_unlocked == [True]
    assert _sidecar(receipt_path, 1).read_bytes() == first_bytes
    assert not _sidecar(receipt_path, 2).exists()
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert (receipt["reserved_attempts"], receipt["transport_started"],
            receipt["transport_completed"], receipt["transport_incomplete"]) == (2, 2, 1, 1)
    assert receipt_path.read_bytes() == _canonical(receipt)


def test_collision_preserves_prior_bytes_and_blocks_fallback_success(tmp_path, monkeypatch):
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 2).create(receipt_path=receipt_path)
    path = _sidecar(receipt_path, 1)
    original = b"prior-attempt-evidence:preserve-exactly\n"
    _private_evidence_parent(path)
    path.write_bytes(original)
    path.chmod(0o600)
    original_hash = hashlib.sha256(original).hexdigest()

    def primary_failure_then_forbidden_success(_path, _body, ordinal):
        if ordinal == 1:
            return _503_with_canary(_path, _body, ordinal)
        return 200, _success("forbidden fallback"), {}, None

    with _loopback(primary_failure_then_forbidden_success) as (url, calls):
        model = FallbackModel(
            _cfg(url + "/v1?fixture=" + CANARY, model="primary"),
            _cfg(url + "/v1", model="fallback"), provider_call_budget=budget, retry_max=0,
        )
        with pytest.raises(TransportFailureObservationError) as caught:
            model.complete_step([], remaining=5.0, require_known_usage=False)
        assert len(calls) == 1
    failure = caught.value
    assert failure.code == "provider_transport_failure_observation"
    assert failure.observation_error == "collision"
    assert (failure.kind, failure.status, failure.usage_uncertain) == ("server_error", 503, True)
    assert failure.model_verified is False
    assert failure.fallback_allowed is False and failure.retryable is False
    assert failure.original_failure.kind == "server_error"
    assert path.read_bytes() == original
    assert hashlib.sha256(path.read_bytes()).hexdigest() == original_hash
    assert not _sidecar(receipt_path, 2).exists()
    receipt = budget.receipt()
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"]) == (1, 1, 0)
    assert CANARY not in str(failure) and str(path) not in str(failure)


def test_private_write_failure_is_bounded_typed_and_preserves_original_failure(tmp_path, monkeypatch):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)

    def fail_private_write(*_args, **_kwargs):
        raise ToolError("private path failure " + CANARY)

    monkeypatch.setattr("sqwidix.nextgen_transport_failure._publish_private_exclusive", fail_private_write)
    with _loopback(_503_with_canary) as (url, calls):
        model = HttpModel(_cfg(url + "/v1"), provider_call_budget=budget)
        with pytest.raises(TransportFailureObservationError) as caught:
            model.complete([])
        assert len(calls) == 1
    failure = caught.value
    assert failure.observation_error == "write_failed"
    assert failure.kind == "server_error" and failure.status == 503
    assert failure.usage_uncertain is True and failure.model_verified is False
    assert failure.fallback_allowed is False and failure.retryable is False
    assert failure.__cause__.kind == "server_error"
    assert CANARY not in str(failure) and str(tmp_path) not in str(failure)
    assert not _sidecar(receipt_path, 1).exists()
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_completed"]) == (1, 0)


def test_missing_receipt_anchor_fails_closed_without_false_zero_usage(tmp_path):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)

    def remove_anchor_then_fail(path, body, ordinal):
        receipt_path.unlink()
        return _503_with_canary(path, body, ordinal)

    with _loopback(remove_anchor_then_fail) as (url, calls):
        with pytest.raises(TransportFailureObservationError) as caught:
            HttpModel(_cfg(url + "/v1"), provider_call_budget=budget).complete([])
        assert len(calls) == 1
    assert caught.value.observation_error == "write_failed"
    assert caught.value.kind == "server_error" and caught.value.usage_uncertain is True
    assert caught.value.original_failure.status == 503
    assert not receipt_path.exists()
    assert not _sidecar(receipt_path, 1).exists()
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_completed"]) == (1, 0)


def test_inconsistent_budget_getter_cannot_fabricate_first_transport_record(tmp_path, monkeypatch):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    original_receipt = budget.receipt
    impossible = {
        "role": "builder", "limit": 1, "reserved_attempts": 0, "transport_started": 0,
        "transport_completed": 0, "transport_incomplete": 0, "blocked_attempts": 0,
        "remaining_allocation": 1,
    }
    monkeypatch.setattr(budget, "receipt", lambda: dict(impossible))
    with _loopback(_503_with_canary) as (url, calls):
        with pytest.raises(TransportFailureObservationError) as caught:
            HttpModel(_cfg(url + "/v1"), provider_call_budget=budget).complete([])
        assert len(calls) == 1
    monkeypatch.setattr(budget, "receipt", original_receipt)
    assert caught.value.observation_error == "projection_failed"
    assert caught.value.original_failure.kind == "server_error"
    assert caught.value.usage_uncertain is True
    assert not _sidecar(receipt_path, 1).exists()
    receipt = budget.receipt()
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"]) == (1, 1, 0)


def test_symlink_sidecar_guard_cannot_replace_target(tmp_path):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    target = tmp_path / "private-target"
    original = b"original-private-target\n"
    target.write_bytes(original)
    target.chmod(0o600)
    path = _sidecar(receipt_path, 1)
    _private_evidence_parent(path)
    path.symlink_to(target)
    with _loopback(_503_with_canary) as (url, calls):
        with pytest.raises(TransportFailureObservationError) as caught:
            HttpModel(_cfg(url + "/v1"), provider_call_budget=budget).complete([])
        assert len(calls) == 1
    assert caught.value.observation_error == "write_failed"
    assert path.is_symlink()
    assert target.read_bytes() == original
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_completed"]) == (1, 0)


def test_no_receipt_path_is_exact_legacy_noop_without_activation(tmp_path, monkeypatch):
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=None)
    failure = ModelUnavailable(usage_uncertain=False, kind="connection_refused", reason=CANARY)

    def local_failure(_request, *, timeout):
        raise failure

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", local_failure)
    model = HttpModel(_cfg("http://127.0.0.1:9/v1?fixture=" + CANARY), provider_call_budget=budget)
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([{"role": "user", "content": CANARY}])
    assert caught.value is failure
    assert list(tmp_path.iterdir()) == []
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"]) == (1, 1, 0)


def test_success_and_blocked_preflight_create_no_failure_evidence(tmp_path):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    transport_lock_states = []

    def succeed(_path, _body, _ordinal):
        acquired = budget._lock.acquire(blocking=False)
        transport_lock_states.append(acquired)
        if acquired:
            budget._lock.release()
        return 200, _success(), {}, None

    with _loopback(succeed) as (url, calls):
        model = HttpModel(_cfg(url + "/v1"), provider_call_budget=budget)
        reply = model.complete([])
        assert reply.text == "synthetic answer" and reply.usage_known is True
        with pytest.raises(ProviderCallLimit):
            model.complete([])
        assert len(calls) == 1
    assert sorted(path.name for path in tmp_path.iterdir()) == ["provider-call-receipt.json"]
    assert transport_lock_states == [True]
    assert budget.receipt()["reserved_attempts"] == budget.receipt()["transport_completed"] == 1
    assert budget.receipt()["blocked_attempts"] == 1


def test_concurrent_failures_use_request_local_ordinals_and_close_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 2).create(receipt_path=receipt_path)
    both_started = threading.Barrier(2)

    def synchronized_503(_path, _body, _ordinal):
        both_started.wait(timeout=5)
        return 503, {"error": "synthetic"}, {}, None

    with _loopback(synchronized_503) as (url, calls):
        model = HttpModel(_cfg(url + "/v1"), provider_call_budget=budget)
        failures = []
        errors = []

        def invoke():
            try:
                model.complete([])
            except ModelUnavailable as exc:
                failures.append(exc)
            except BaseException as exc:  # surfaced as an assertion below
                errors.append(exc)

        threads = [threading.Thread(target=invoke) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert len(failures) == len(calls) == 2
    assert all(type(failure) is ModelUnavailable for failure in failures)
    assert all((failure.kind, failure.status, failure.usage_uncertain) == ("server_error", 503, True)
               for failure in failures)
    paths = [_sidecar(receipt_path, ordinal) for ordinal in (1, 2)]
    assert all(path.is_file() for path in paths)
    assert {json.loads(path.read_bytes())["attempt_ordinal"] for path in paths} == {1, 2}
    assert sorted(path.name for path in paths[0].parent.glob("attempt-*.json")) == [
        "attempt-0001.json", "attempt-0002.json",
    ]
    receipt = budget.receipt()
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"]) == (2, 2, 0)
    assert validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder") == receipt
    assert receipt_path.read_bytes() == _canonical(receipt)


def _file_descriptors() -> set[int]:
    return {int(name) for name in os.listdir("/proc/self/fd")}


def test_shared_receipt_writes_stay_monotonic_and_close_descriptors(tmp_path, monkeypatch):
    import sqwidix.atomic_write as atomic_write

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 2).create(receipt_path=receipt_path)
    original_write = atomic_write.atomic_write_text
    first_write_entered = threading.Event()
    later_epoch_written = threading.Event()
    pending_first = {"active": True}
    lock_held = []
    published_states = []

    def ordered_write(path, text, **kwargs):
        snapshot = json.loads(text)
        if Path(path) == receipt_path:
            state = (snapshot["reserved_attempts"], snapshot["transport_started"],
                     snapshot["transport_completed"])
            if pending_first["active"] and state == (1, 0, 0):
                pending_first["active"] = False
                first_write_entered.set()
                if not budget._lock.locked():
                    # An unfixed budget released its lock before receipt I/O; the
                    # second request can publish a later epoch before this stale one.
                    later_epoch_written.wait(timeout=0.75)
            lock_held.append(budget._lock.locked())
            result = original_write(path, text, **kwargs)
            published_states.append(state)
            if snapshot["reserved_attempts"] == 2 and snapshot["transport_started"] >= 1:
                later_epoch_written.set()
            return result
        return original_write(path, text, **kwargs)

    monkeypatch.setattr("sqwidix.atomic_write.atomic_write_text", ordered_write)
    descriptors_before = _file_descriptors()
    errors = []
    ordinals = []

    def run_request():
        try:
            ordinal = budget.reserve()
            budget.transport_started()
            budget.transport_completed()
            ordinals.append(ordinal)
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=run_request)
    first.start()
    assert first_write_entered.wait(timeout=5.0)
    second = threading.Thread(target=run_request)
    second.start()
    for thread in (first, second):
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in (first, second))
    assert errors == []
    assert _file_descriptors() == descriptors_before
    assert sorted(ordinals) == [1, 2]
    assert len(lock_held) == len(published_states) >= 6
    assert all(lock_held)
    assert all(
        left[index] <= right[index]
        for left, right in zip(published_states, published_states[1:])
        for index in range(3)
    )
    assert published_states[-1] == (2, 2, 2)
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt == budget.receipt()
    assert receipt_path.read_bytes() == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"],
            receipt["transport_completed"], receipt["remaining_allocation"]) == (2, 2, 2, 0)


@pytest.mark.parametrize("limit", [2, 16])
def test_concurrent_503_receipt_writes_are_serialized_under_budget_lock(tmp_path, monkeypatch, limit):
    import sqwidix.atomic_write as atomic_write

    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", limit).create(receipt_path=receipt_path)
    original_write = atomic_write.atomic_write_text
    first_write_entered = threading.Event()
    later_epoch_written = threading.Event()
    pending_first = {"active": True}
    lock_held = []
    published_states = []

    def ordered_write(path, text, **kwargs):
        snapshot = json.loads(text)
        if Path(path) == receipt_path:
            state = (snapshot["reserved_attempts"], snapshot["transport_started"],
                     snapshot["transport_completed"])
            if pending_first["active"] and state == (1, 0, 0):
                pending_first["active"] = False
                first_write_entered.set()
                if not budget._lock.locked():
                    later_epoch_written.wait(timeout=0.75)
            lock_held.append(budget._lock.locked())
            result = original_write(path, text, **kwargs)
            published_states.append(state)
            if snapshot["reserved_attempts"] == 2 and snapshot["transport_started"] >= 1:
                later_epoch_written.set()
            return result
        return original_write(path, text, **kwargs)

    monkeypatch.setattr("sqwidix.atomic_write.atomic_write_text", ordered_write)
    both_started = threading.Barrier(2)

    def synchronized_503(_path, _body, _ordinal):
        both_started.wait(timeout=5)
        return 503, {"error": "synthetic"}, {}, None

    with _loopback(synchronized_503) as (url, calls):
        model = HttpModel(_cfg(url + "/v1"), provider_call_budget=budget)
        failures = []
        errors = []

        def invoke():
            try:
                model.complete([])
            except ModelUnavailable as exc:
                failures.append(exc)
            except BaseException as exc:
                errors.append(exc)

        first = threading.Thread(target=invoke)
        first.start()
        assert first_write_entered.wait(timeout=5.0)
        second = threading.Thread(target=invoke)
        second.start()
        for thread in (first, second):
            thread.join(timeout=10)
        assert all(not thread.is_alive() for thread in (first, second))
        assert errors == []
        assert len(failures) == len(calls) == 2
    assert pending_first["active"] is False
    assert len(lock_held) == len(published_states) >= 4
    assert all(lock_held)
    assert all(
        left[index] <= right[index]
        for left, right in zip(published_states, published_states[1:])
        for index in range(3)
    )
    assert published_states[-1] == (2, 2, 0)
    assert all(type(failure) is ModelUnavailable for failure in failures)
    assert all((failure.kind, failure.status, failure.usage_uncertain) == ("server_error", 503, True)
               for failure in failures)
    paths = [_sidecar(receipt_path, ordinal) for ordinal in (1, 2)]
    assert all(path.is_file() for path in paths)
    assert {json.loads(path.read_bytes())["attempt_ordinal"] for path in paths} == {1, 2}
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt == budget.receipt()
    assert receipt_path.read_bytes() == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"],
            receipt["transport_completed"], receipt["transport_incomplete"]) == (2, 2, 0, 2)
    assert (receipt["limit"], receipt["remaining_allocation"]) == (limit, limit - 2)


@pytest.mark.parametrize("replace", ["outer", "bucket"])
def test_directory_replacement_after_binding_cannot_publish_or_leak(
    tmp_path, monkeypatch, replace,
):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    failure = ModelUnavailable(usage_uncertain=False, kind="server_error", status=500, reason=CANARY)
    target = transport._record_path(receipt_path, 1)
    receipt_during_transport = []

    def fail_transport(_request, *, timeout):
        receipt_during_transport.append(receipt_path.read_bytes())
        raise failure

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", fail_transport)
    attacks = []
    original_link = transport.os.link

    def replace_then_link(*args, **kwargs):
        victim = target.parent.parent if replace == "outer" else target.parent
        moved = victim.with_name(victim.name + ".validated-original")
        victim.rename(moved)
        victim.mkdir(mode=0o777)
        victim.chmod(0o777)
        attacks.append((victim, moved))
        # The actual directory is replaced between pre-link verification and
        # publication. The bound descriptor points to the old private inode.
        return original_link(*args, **kwargs)

    monkeypatch.setattr("sqwidix.nextgen_transport_failure.os.link", replace_then_link)
    descriptors_before = _file_descriptors()
    model = HttpModel(_cfg("http://127.0.0.1:9/v1"), provider_call_budget=budget)
    with pytest.raises(TransportFailureObservationError) as caught:
        model.complete([])
    assert _file_descriptors() == descriptors_before
    observed = caught.value
    assert observed.observation_error == "write_failed"
    assert observed.original_failure is failure
    assert (observed.kind, observed.status, observed.model_verified) == ("server_error", 500, False)
    assert observed.usage_uncertain is True
    assert len(attacks) == 1
    replaced, moved = attacks[0]
    assert stat.S_IMODE(replaced.stat().st_mode) == 0o777
    assert list(replaced.iterdir()) == []
    assert not target.exists()
    # Replacing a directory does not authorize racing an unlink. The substituted
    # public path has no record; canonical evidence is retained for reconciliation.
    assert not target.exists()
    preserved = list(moved.rglob("attempt-*.json"))
    assert len(preserved) == 1
    retained = json.loads(preserved[0].read_bytes())
    assert retained["model_verified"] is False
    assert retained["allocation"]["reserved_attempts"] == 1
    assert caught.value.recovery_state == "unknown_state_reconcile_required"
    assert list(moved.rglob("*.tmp")) == []
    assert len(receipt_during_transport) == 1
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt_path.read_bytes() == receipt_during_transport[0] == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"],
            receipt["transport_completed"], receipt["transport_incomplete"],
            receipt["remaining_allocation"]) == (1, 1, 0, 1, 0)


@pytest.mark.parametrize(("component", "attack"), [
    ("outer", "mode"), ("bucket", "mode"),
    ("outer", "symlink"), ("bucket", "symlink"),
])
def test_real_evidence_directory_mode_and_symlink_attacks_fail_before_io(
    tmp_path, monkeypatch, component, attack,
):
    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    failure = ModelUnavailable(usage_uncertain=False, kind="connection_refused")
    target = _sidecar(receipt_path, 1)
    _private_evidence_parent(target)
    directory = target.parent.parent if component == "outer" else target.parent
    external = tmp_path / "external"
    external.mkdir(mode=0o700)
    if attack == "mode":
        directory.chmod(0o755)
    else:
        original = directory.with_name(directory.name + ".original")
        directory.rename(original)
        directory.symlink_to(external, target_is_directory=True)
    receipt_during_transport = []

    def fail_transport(_request, *, timeout):
        receipt_during_transport.append(receipt_path.read_bytes())
        raise failure

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", fail_transport)
    descriptors_before = _file_descriptors()
    model = HttpModel(_cfg("http://127.0.0.1:9/v1"), provider_call_budget=budget)
    with pytest.raises(TransportFailureObservationError) as caught:
        model.complete([])
    assert _file_descriptors() == descriptors_before
    assert caught.value.observation_error == "write_failed"
    assert caught.value.original_failure is failure
    assert not target.exists()
    assert list(external.iterdir()) == []
    assert len(receipt_during_transport) == 1
    assert receipt_path.read_bytes() == receipt_during_transport[0]
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"]) == (1, 1, 0)


def test_explicit_parent_component_is_typed_rejection_without_path_escape(tmp_path):
    receipt_path = tmp_path / "valid" / ".." / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    failure = ModelUnavailable(usage_uncertain=False, kind="connection_refused", reason=CANARY)
    before = receipt_path.read_bytes()
    descriptors_before = _file_descriptors()
    with pytest.raises(TransportFailureObservationError) as caught:
        from sqwidix.nextgen_transport_failure import record_transport_failure
        record_transport_failure(
            budget=budget, failure=failure, attempt_ordinal=1, response_observed=False,
        )
    assert _file_descriptors() == descriptors_before
    assert caught.value.observation_error == "projection_failed"
    assert caught.value.original_failure is failure
    assert caught.value.model_verified is False
    assert receipt_path.read_bytes() == before
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"]) == (1, 1, 0)


def test_same_mode_bucket_replacement_between_prepare_and_publication_is_rejected(tmp_path, monkeypatch):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    failure = ModelUnavailable(usage_uncertain=False, kind="connection_refused")
    target = transport._record_path(receipt_path, 1)
    original_prepare = transport._prepare_private_evidence_parent

    def prepare_then_replace(path):
        expected = original_prepare(path)
        moved = target.parent.with_name(target.parent.name + ".validated-original")
        target.parent.rename(moved)
        target.parent.mkdir(mode=0o700)
        target.parent.chmod(0o700)
        return expected

    monkeypatch.setattr("sqwidix.nextgen_transport_failure._prepare_private_evidence_parent", prepare_then_replace)
    receipt_before = receipt_path.read_bytes()
    descriptors_before = _file_descriptors()
    with pytest.raises(TransportFailureObservationError) as caught:
        transport.record_transport_failure(
            budget=budget, failure=failure, attempt_ordinal=1, response_observed=False,
        )
    assert _file_descriptors() == descriptors_before
    assert caught.value.observation_error == "write_failed"
    assert caught.value.original_failure is failure
    assert not target.exists()
    assert list(target.parent.iterdir()) == []
    assert receipt_path.read_bytes() == receipt_before == _canonical(budget.receipt())
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"]) == (1, 1, 0)


def test_real_temporary_inode_and_content_substitution_cannot_publish(tmp_path, monkeypatch):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    receipt_before = receipt_path.read_bytes()
    failure = ModelUnavailable(
        usage_uncertain=False, kind="server_error", status=503, retry_after_s=10.0, reason=CANARY,
    )
    target = transport._record_path(receipt_path, 1)
    original_link = transport.os.link
    observed = {}

    def attempt_old_alias_substitution(*args, **kwargs):
        source = args[0]
        # The real source is an anonymous open file, not a named temporary link
        # that a substitution attack can replace independently of its descriptor.
        assert source.startswith("/proc/self/fd/")
        info = os.stat(source)
        observed["source_fd_open"] = True
        observed["source_inode"] = (info.st_dev, info.st_ino)
        observed["follow"] = kwargs["follow_symlinks"]
        os.rename(source, source + ".substitute")
        observed["original_link_called"] = True
        return original_link(*args, **kwargs)

    monkeypatch.setattr("sqwidix.nextgen_transport_failure.os.link", attempt_old_alias_substitution)
    descriptors_before = _file_descriptors()
    with pytest.raises(TransportFailureObservationError) as caught:
        transport.record_transport_failure(
            budget=budget, failure=failure, attempt_ordinal=1, response_observed=True,
        )
    assert _file_descriptors() == descriptors_before
    assert observed["source_fd_open"] is True
    assert observed["follow"] is True
    assert "original_link_called" not in observed
    assert caught.value.observation_error == "write_failed"
    assert caught.value.original_failure is failure
    assert caught.value.kind == "server_error" and caught.value.status == 503
    assert caught.value.retry_after_s == 10.0 and caught.value.usage_uncertain is True
    assert caught.value.model_verified is False
    assert not target.exists()
    assert receipt_path.read_bytes() == receipt_before == _canonical(budget.receipt())
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"], budget.receipt()["transport_incomplete"]) == (1, 1, 0, 1)


def test_partial_write_removes_only_owned_partial_inode_and_closes_descriptors(tmp_path, monkeypatch):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    receipt_before = receipt_path.read_bytes()
    target = transport._record_path(receipt_path, 1)
    transport._prepare_private_evidence_parent(target)
    prior = target.parent / "prior.tmp"
    prior.write_bytes(b"prior-inode-preserved\n")
    created = {}

    def partial_then_fail(descriptor, payload):
        info = os.fstat(descriptor)
        created["identity"] = (info.st_dev, info.st_ino)
        assert os.write(descriptor, payload[:23]) == 23
        raise OSError("synthetic real write failure")

    monkeypatch.setattr("sqwidix.nextgen_transport_failure._write_all_fd", partial_then_fail)
    failure = ModelUnavailable(usage_uncertain=False, kind="server_error", status=500)
    descriptors_before = _file_descriptors()
    with pytest.raises(TransportFailureObservationError) as caught:
        transport.record_transport_failure(
            budget=budget, failure=failure, attempt_ordinal=1, response_observed=True,
        )
    assert _file_descriptors() == descriptors_before
    assert created["identity"]
    assert caught.value.observation_error == "write_failed"
    assert caught.value.original_failure is failure
    assert created["identity"] not in {
        (info.st_dev, info.st_ino)
        for path in target.parent.iterdir() if (info := path.stat(follow_symlinks=False))
    }
    assert prior.read_bytes() == b"prior-inode-preserved\n"
    assert not target.exists()
    assert receipt_path.read_bytes() == receipt_before == _canonical(budget.receipt())
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"], budget.receipt()["transport_incomplete"]) == (1, 1, 0, 1)


def test_directory_sync_failure_preserves_valid_attempt_and_prior_evidence(tmp_path, monkeypatch):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 2).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    receipt_before = receipt_path.read_bytes()
    target = transport._record_path(receipt_path, 1)
    transport._prepare_private_evidence_parent(target)
    prior = target.parent / "attempt-0002.json"
    prior_bytes = b"prior-evidence-must-survive\n"
    prior.write_bytes(prior_bytes)
    prior.chmod(0o600)
    original_sync = transport.os.fsync
    directory_sync_calls = []

    def fail_directory_sync(descriptor):
        info = os.fstat(descriptor)
        if stat.S_ISDIR(info.st_mode):
            directory_sync_calls.append(descriptor)
            raise OSError("synthetic post-link directory sync failure")
        return original_sync(descriptor)

    monkeypatch.setattr("sqwidix.nextgen_transport_failure.os.fsync", fail_directory_sync)
    failure = ModelUnavailable(usage_uncertain=False, kind="server_error", status=503, retry_after_s=10.0)
    descriptors_before = _file_descriptors()
    with pytest.raises(TransportFailureObservationError) as caught:
        transport.record_transport_failure(
            budget=budget, failure=failure, attempt_ordinal=1, response_observed=True,
        )
    assert _file_descriptors() == descriptors_before
    assert len(directory_sync_calls) == 1
    assert caught.value.observation_error == "write_failed"
    assert caught.value.recovery_state == "canonical_attempt_preserved"
    assert caught.value.original_failure is failure
    raw = target.read_bytes()
    record = json.loads(raw)
    assert record["format"] == "nextgen.provider-transport-failure.v1"
    assert record["attempt_ordinal"] == 1 and record["model_verified"] is False
    assert record["allocation"]["role"] == "builder"
    assert raw == _canonical(record) and len(raw) <= MAX_RECORD_BYTES
    assert list(target.parent.glob("*.tmp")) == []
    assert prior.read_bytes() == prior_bytes
    assert receipt_path.read_bytes() == receipt_before == _canonical(budget.receipt())
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"], budget.receipt()["transport_incomplete"]) == (1, 1, 0, 1)


def test_fsync_target_substitution_restores_canonical_attempt_without_unlink(tmp_path, monkeypatch):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    receipt_before = receipt_path.read_bytes()
    failure = ModelUnavailable(
        usage_uncertain=False, kind="server_error", status=503, retry_after_s=10.0, reason=CANARY,
    )
    target = transport._record_path(receipt_path, 1)
    original_sync = transport.os.fsync
    state = {}
    injected = b'{"format":"nextgen.provider-transport-failure.v1","attacker":"synthetic-canary"}'

    def replace_then_fail(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            original = target.with_name(target.name + ".original-validated-inode")
            target.rename(original)
            state["canonical_inode"] = original.stat(follow_symlinks=False).st_ino
            replacement = target.with_name(target.name + ".substitute")
            replacement.write_bytes(injected)
            replacement.chmod(0o600)
            replacement.rename(target)
            state["substitute_inode"] = target.stat(follow_symlinks=False).st_ino
            raise OSError("synthetic post-link directory fsync error")
        return original_sync(descriptor)

    def forbid_unlink(*_args, **_kwargs):
        raise AssertionError("rollback must preserve all inodes; POSIX unlink is not atomic by directory")

    monkeypatch.setattr(transport.os, "fsync", replace_then_fail)
    monkeypatch.setattr(transport.os, "unlink", forbid_unlink)
    descriptors_before = _file_descriptors()
    with pytest.raises(TransportFailureObservationError) as caught:
        transport.record_transport_failure(
            budget=budget, failure=failure, attempt_ordinal=1, response_observed=True,
        )
    assert _file_descriptors() == descriptors_before
    observed = caught.value
    assert observed.observation_error == "write_failed"
    assert observed.recovery_state == "canonical_attempt_preserved"
    assert observed.original_failure is failure
    raw = target.read_bytes()
    record = json.loads(raw)
    assert record["format"] == "nextgen.provider-transport-failure.v1"
    assert record["attempt_ordinal"] == 1 and record["model_verified"] is False
    assert raw == _canonical(record)
    canonical_inode = target.stat(follow_symlinks=False).st_ino
    assert canonical_inode == state["canonical_inode"] != state["substitute_inode"]
    quarantines = list(target.parent.glob("*.foreign"))
    assert len(quarantines) == 1
    # Unknown foreign content was preserved by rename, not deleted or embraced.
    assert quarantines[0].joinpath("foreign").read_bytes() == injected
    assert quarantines[0].joinpath("foreign").stat(follow_symlinks=False).st_ino == state["substitute_inode"]
    assert target.with_name(target.name + ".original-validated-inode").read_bytes() == raw
    assert receipt_path.read_bytes() == receipt_before == _canonical(budget.receipt())
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"], budget.receipt()["transport_incomplete"]) == (1, 1, 0, 1)


def test_fifo_substitution_is_bounded_and_never_recognized_as_evidence(tmp_path, monkeypatch):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    receipt_before = receipt_path.read_bytes()
    failure = ModelUnavailable(usage_uncertain=False, kind="connection_refused")
    target = transport._record_path(receipt_path, 1)
    original_sync = transport.os.fsync
    state = {}

    def fifo_then_fail(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            original = target.with_name(target.name + ".original-inode")
            target.rename(original)
            replacement = target.with_name(target.name + ".replacement")
            os.mkfifo(replacement, 0o600)
            replacement.rename(target)
            state["substitution"] = target.stat(follow_symlinks=False).st_ino
            raise OSError("synthetic parent directory fsync error")
        return original_sync(descriptor)

    monkeypatch.setattr(transport.os, "fsync", fifo_then_fail)
    descriptors_before = _file_descriptors()
    with pytest.raises(TransportFailureObservationError) as caught:
        transport.record_transport_failure(
            budget=budget, failure=failure, attempt_ordinal=1, response_observed=False,
        )
    assert _file_descriptors() == descriptors_before
    assert caught.value.observation_error == "write_failed"
    assert caught.value.original_failure is failure
    record = json.loads(target.read_bytes())
    assert record["format"] == "nextgen.provider-transport-failure.v1"
    assert not stat.S_ISFIFO(target.stat(follow_symlinks=False).st_mode)
    quarantines = list(target.parent.glob("*.foreign"))
    assert len(quarantines) == 1
    assert stat.S_ISFIFO(quarantines[0].joinpath("foreign").stat(follow_symlinks=False).st_mode)
    assert quarantines[0].joinpath("foreign").stat(follow_symlinks=False).st_ino == state["substitution"]
    assert receipt_path.read_bytes() == receipt_before == _canonical(budget.receipt())
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"], budget.receipt()["transport_incomplete"]) == (1, 1, 0, 1)


def test_native_rename_noreplace_preserves_prior_file_and_descriptors(tmp_path):
    import sqwidix.nextgen_transport_failure as transport

    if transport._NATIVE_RENAMEAT2 is None:
        raise AssertionError("native non-replace primitive unavailable for this POSIX test")
    os.mkdir(tmp_path / "bucket", 0o700)
    descriptors_before = _file_descriptors()
    parent = os.open(tmp_path / "bucket", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.mkdir("quarantine", 0o700, dir_fd=parent)
        quarantine_fd = os.open("quarantine", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=parent)
        try:
            with open(tmp_path / "bucket" / "source", "wb") as source:
                source.write(b"canonical-source")
            with open(tmp_path / "bucket" / "quarantine" / "foreign", "wb") as prior:
                prior.write(b"independent-prior-evidence")
            with pytest.raises(FileExistsError):
                transport._rename_noreplace("source", "foreign", parent, quarantine_fd)
            assert (tmp_path / "bucket" / "source").read_bytes() == b"canonical-source"
            assert (tmp_path / "bucket" / "quarantine" / "foreign").read_bytes() == b"independent-prior-evidence"
        finally:
            os.close(quarantine_fd)
    finally:
        os.close(parent)
    assert _file_descriptors() == descriptors_before


@pytest.mark.parametrize("collision", [False, True], ids=["unsupported", "native-eexist"])
def test_quarantine_collision_or_unsupported_move_is_unknown_preserving_state(
    tmp_path, monkeypatch, collision,
):
    import sqwidix.nextgen_transport_failure as transport

    receipt_path = tmp_path / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    receipt_before = receipt_path.read_bytes()
    failure = ModelUnavailable(
        usage_uncertain=False, kind="server_error", status=503, retry_after_s=10.0, reason=CANARY,
    )
    target = transport._record_path(receipt_path, 1)
    original_sync = transport.os.fsync
    original_move = transport._rename_noreplace
    prior_bytes = b"independent-existing-quarantine-evidence"
    injected = b'{"format":"nextgen.provider-transport-failure.v1","attacker":"synthetic-canary"}'
    state = {"movement_calls": 0, "prior_installed": False}

    def invalidate_then_sync_error(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            original = target.with_name(target.name + ".original-canonical")
            target.rename(original)
            replacement = target.with_name(target.name + ".substitute")
            replacement.write_bytes(injected)
            replacement.chmod(0o600)
            replacement.rename(target)
            raise OSError("synthetic parent directory fsync error")
        return original_sync(descriptor)

    def insert_prior_then_move(source, destination, **kwargs):
        assert destination == "foreign"
        descriptor = os.open(
            destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC,
            0o600, dir_fd=kwargs["dst_dir_fd"],
        )
        try:
            assert os.write(descriptor, prior_bytes) == len(prior_bytes)
            state["prior_inode"] = os.fstat(descriptor).st_ino
        finally:
            os.close(descriptor)
        state["movement_calls"] += 1
        state["prior_installed"] = True
        return original_move(source, destination, **kwargs)

    monkeypatch.setattr(transport.os, "fsync", invalidate_then_sync_error)
    if collision:
        monkeypatch.setattr(transport, "_rename_noreplace", insert_prior_then_move)
    else:
        monkeypatch.setattr(transport, "_NATIVE_RENAMEAT2", None)
    descriptors_before = _file_descriptors()
    with pytest.raises(TransportFailureObservationError) as caught:
        transport.record_transport_failure(
            budget=budget, failure=failure, attempt_ordinal=1, response_observed=True,
        )
    assert _file_descriptors() == descriptors_before
    observed = caught.value
    assert observed.observation_error == "write_failed"
    assert observed.recovery_state == "unknown_state_reconcile_required"
    assert observed.original_failure is failure
    assert observed.kind == "server_error" and observed.retry_after_s == 10.0
    assert observed.original_failure.reason == CANARY
    assert observed.model_verified is False
    assert state["movement_calls"] == (1 if collision else 0)
    quarantines = list(target.parent.glob("*.recovery-*.foreign"))
    assert len(quarantines) == 1
    quarantined_foreign = quarantines[0] / "foreign"
    assert quarantined_foreign.exists() is collision
    if collision:
        assert state["prior_installed"] is True
        assert quarantined_foreign.read_bytes() == prior_bytes
        assert quarantined_foreign.stat().st_ino == state["prior_inode"]
    original = target.with_name(target.name + ".original-canonical")
    canonical = json.loads(original.read_bytes())
    assert canonical["format"] == "nextgen.provider-transport-failure.v1"
    assert canonical["attempt_ordinal"] == 1
    assert original.read_bytes() == _canonical(canonical)
    # The unrecognized target is not canonical restored evidence.
    assert target.read_bytes() == injected
    assert receipt_path.read_bytes() == receipt_before == _canonical(budget.receipt())
    assert (budget.receipt()["reserved_attempts"], budget.receipt()["transport_started"],
            budget.receipt()["transport_completed"], budget.receipt()["transport_incomplete"],
            budget.receipt()["remaining_allocation"]) == (1, 1, 0, 1, 0)


def _reader_case(tmp_path: Path):
    import sqwidix.nextgen_transport_failure as transport
    from sqwidix.atomic_write import file_identity

    receipt = tmp_path / "runtime" / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt)
    assert budget.reserve() == 1
    budget.transport_started()
    receipt_before = receipt.read_bytes()
    transport.record_transport_failure(
        budget=budget,
        failure=ModelUnavailable(
            usage_uncertain=True, kind="server_error", status=503,
            retry_after_s=10.0, reason=CANARY,
        ),
        attempt_ordinal=1, response_observed=True,
    )
    assert receipt.read_bytes() == receipt_before
    target = transport._record_path(receipt, 1)
    identity = file_identity(receipt.stat(follow_symlinks=False))
    return transport, budget, receipt, target, identity


def _reader(transport, receipt: Path, identity, ordinal=1):
    return transport._read_private_transport_failure(receipt, ordinal, identity)


def test_readonly_private_record_roundtrip_closes_every_descriptor(tmp_path):
    transport, budget, receipt, target, identity = _reader_case(tmp_path)
    original = target.read_bytes()
    receipt_before = receipt.read_bytes()
    descriptors_before = _file_descriptors()

    raw = _reader(transport, receipt, identity)
    assert raw == original
    projected = transport._validate_persisted_record(json.loads(raw), budget.receipt(), 1)
    assert projected == {
        "attempt_ordinal": 1, "kind": "server_error", "http_status": 503,
        "retry_after_seconds": 10.0, "usage_uncertain": True,
        "response_field_observed": True,
    }
    assert _file_descriptors() == descriptors_before
    assert target.read_bytes() == original and receipt.read_bytes() == receipt_before
    assert not list(target.parent.glob("*.tmp"))

    timed = transport._validate_persisted_record(
        json.loads(raw), budget.receipt(), 1, include_recovery_timing=True,
    )
    assert set(timed) == set(projected) | {
        "observed_at_unix_s", "retry_after_hint_only", "retry_eligibility",
    }
    assert {name: timed[name] for name in projected} == projected
    assert timed["retry_after_hint_only"] is True
    assert timed["retry_eligibility"] == "owner_reconcile_and_new_ack_required"
    assert type(timed["observed_at_unix_s"]) is int
    assert 0 <= timed["observed_at_unix_s"] <= transport.MAX_OBSERVED_AT_UNIX_S
    for hidden in ("allocation", "next_attempt_authorization", "new_attempt_exact_bindings",
                   "model_verified", "automatic_retry", "path", "identity", "receipt"):
        assert hidden not in timed
    with pytest.raises(ValueError, match="record_invalid"):
        transport._validate_persisted_record(
            json.loads(raw), budget.receipt(), 1, include_recovery_timing=1,
        )
    assert _file_descriptors() == descriptors_before
    assert target.read_bytes() == original and receipt.read_bytes() == receipt_before


def test_recovery_timing_validation_is_bounded_and_hint_only(tmp_path):
    transport, budget, _receipt, target, identity = _reader_case(tmp_path)
    original = target.read_bytes()
    record = json.loads(original)
    projected = transport._validate_persisted_record(
        record, budget.receipt(), 1, include_recovery_timing=True,
    )
    checklist = provider_inspection._retry_hint(projected, projected["observed_at_unix_s"] + 10)
    assert checklist["retry_after_seconds"] == 10.0
    assert checklist["retry_after_hint_only"] is True
    assert checklist["not_before_unix_s"] == projected["observed_at_unix_s"] + 10
    assert checklist["elapsed"] is True
    assert checklist["usage_uncertain"] is True

    record["observed_at_unix_s"] = None
    without_timestamp = transport._validate_persisted_record(
        record, budget.receipt(), 1, include_recovery_timing=True,
    )
    assert without_timestamp["observed_at_unix_s"] is None
    assert without_timestamp["retry_after_hint_only"] is True
    unavailable = provider_inspection._retry_hint(without_timestamp, 0)
    assert unavailable["timing_status"] == "observation-time-unavailable"
    assert unavailable["not_before_unix_s"] is None and unavailable["elapsed"] is None

    record["observed_at_unix_s"] = transport.MAX_OBSERVED_AT_UNIX_S
    overflow = transport._validate_persisted_record(
        record, budget.receipt(), 1, include_recovery_timing=True,
    )
    unavailable = provider_inspection._retry_hint(overflow, transport.MAX_OBSERVED_AT_UNIX_S)
    assert unavailable["timing_status"] == "deadline-out-of-bounds"
    assert unavailable["not_before_unix_s"] is None and unavailable["elapsed"] is None
    record["observed_at_unix_s"] = 2**2000
    with pytest.raises(ValueError, match="record_invalid"):
        transport._validate_persisted_record(
            record, budget.receipt(), 1, include_recovery_timing=True,
        )
    assert target.read_bytes() == original


def test_readonly_absence_creates_no_parent_or_fake_zero_and_closes_descriptors(tmp_path):
    import sqwidix.nextgen_transport_failure as transport
    from sqwidix.atomic_write import file_identity

    receipt = tmp_path / "runtime" / "provider-call-receipt.json"
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt)
    assert budget.reserve() == 1
    budget.transport_started()
    identity = file_identity(receipt.stat(follow_symlinks=False))
    target = transport._record_path(receipt, 1)
    failure_root = target.parent.parent
    receipt_before = receipt.read_bytes()
    descriptors_before = _file_descriptors()

    assert _reader(transport, receipt, identity) is None
    assert not failure_root.exists()
    assert _file_descriptors() == descriptors_before
    assert receipt.read_bytes() == receipt_before
    assert budget.receipt()["transport_started"] == 1


@pytest.mark.parametrize("attack", ["mode", "hardlink", "symlink", "directory-symlink", "owner"])
def test_readonly_hostile_file_and_namespace_identities_fail_without_leaking_fds(tmp_path, monkeypatch, attack):
    transport, _budget, receipt, target, identity = _reader_case(tmp_path)
    preserved = target.with_name("preserved.json")
    external = tmp_path / "external"
    external.mkdir(mode=0o700)
    if attack == "mode":
        target.chmod(0o644)
    elif attack == "hardlink":
        os.link(target, tmp_path / "collision-alias.json")
    elif attack == "symlink":
        target.rename(preserved)
        target.symlink_to(preserved)
    elif attack == "directory-symlink":
        victim = target.parent
        moved = victim.with_name(victim.name + ".preserved")
        victim.rename(moved)
        victim.symlink_to(external, target_is_directory=True)
    else:
        actual_uid = os.getuid()
        monkeypatch.setattr(transport.os, "getuid", lambda: actual_uid + 1)
    receipt_before = receipt.read_bytes()
    descriptors_before = _file_descriptors()

    with pytest.raises((ValueError, OSError, ToolError)):
        _reader(transport, receipt, identity)
    assert _file_descriptors() == descriptors_before
    assert receipt.read_bytes() == receipt_before
    assert list(external.iterdir()) == []


def test_readonly_rejects_max_size_plus_one_before_reading(tmp_path, monkeypatch):
    transport, _budget, receipt, target, identity = _reader_case(tmp_path)
    target.write_bytes(b" " * (MAX_RECORD_BYTES + 1))
    target.chmod(0o600)

    def forbidden_read(*_args, **_kwargs):
        raise AssertionError("oversize input reached pread")

    monkeypatch.setattr(transport.os, "pread", forbidden_read)
    descriptors_before = _file_descriptors()
    with pytest.raises(ValueError, match="read_file_identity"):
        _reader(transport, receipt, identity)
    assert _file_descriptors() == descriptors_before


@pytest.mark.parametrize("failure_kind", ["fstat", "permission"])
def test_readonly_fstat_and_permission_failures_close_pinned_descriptors(tmp_path, monkeypatch, failure_kind):
    transport, _budget, receipt, target, identity = _reader_case(tmp_path)
    original_open = transport.os.open
    original_fstat = transport.os.fstat
    original_pread = transport.os.pread
    opened = {}

    def remember_target(name, flags, **kwargs):
        descriptor = original_open(name, flags, **kwargs)
        if name == target.name:
            opened["target"] = descriptor
        return descriptor

    monkeypatch.setattr(transport.os, "open", remember_target)
    if failure_kind == "fstat":
        calls = []

        def fail_second_target_fstat(descriptor):
            if descriptor == opened.get("target"):
                calls.append(descriptor)
                if len(calls) == 2:
                    raise OSError(CANARY)
            return original_fstat(descriptor)

        monkeypatch.setattr(transport.os, "fstat", fail_second_target_fstat)
    else:
        def fail_target_read(descriptor, *_args):
            if descriptor == opened.get("target"):
                raise PermissionError(CANARY)
            return original_pread(descriptor, *_args)

        monkeypatch.setattr(transport.os, "pread", fail_target_read)
    descriptors_before = _file_descriptors()
    with pytest.raises(OSError):
        _reader(transport, receipt, identity)
    assert _file_descriptors() == descriptors_before


@pytest.mark.parametrize("component", ["file", "root", "bucket"])
def test_readonly_post_read_replacement_is_rejected_and_closes_descriptors(tmp_path, monkeypatch, component):
    transport, _budget, receipt, target, identity = _reader_case(tmp_path)
    original_open = transport.os.open
    original_pread = transport.os.pread
    opened = {}
    attacks = []

    def remember_target(name, flags, **kwargs):
        descriptor = original_open(name, flags, **kwargs)
        if name == target.name:
            opened["target"] = descriptor
        return descriptor

    def replace_after_read(descriptor, count, offset):
        data = original_pread(descriptor, count, offset)
        if descriptor == opened.get("target") and data and not attacks:
            victim = target if component == "file" else \
                target.parent.parent if component == "root" else target.parent
            moved = victim.with_name(victim.name + ".preserved")
            victim.rename(moved)
            if component == "file":
                victim.write_bytes(b'{"error_body":"' + CANARY.encode() + b'"}')
                victim.chmod(0o600)
            else:
                victim.mkdir(mode=0o700)
            attacks.append(victim)
        return data

    monkeypatch.setattr(transport.os, "open", remember_target)
    monkeypatch.setattr(transport.os, "pread", replace_after_read)
    descriptors_before = _file_descriptors()
    with pytest.raises((ValueError, OSError, ToolError)):
        _reader(transport, receipt, identity)
    assert len(attacks) == 1
    assert _file_descriptors() == descriptors_before


def test_readonly_never_browses_or_adopts_an_orphan_bucket(tmp_path, monkeypatch):
    transport, _budget, receipt, target, identity = _reader_case(tmp_path)
    orphan = target.parent.parent / ("0" * 24)
    orphan.mkdir(mode=0o700)
    orphan_record = orphan / "attempt-0001.json"
    orphan_record.write_bytes(b'{"error_body":"' + CANARY.encode() + b'"}')
    orphan_record.chmod(0o600)
    original = target.read_bytes()

    def forbid_discovery(*_args, **_kwargs):
        raise AssertionError("private observation performed directory discovery")

    monkeypatch.setattr(Path, "iterdir", forbid_discovery)
    monkeypatch.setattr(transport.os, "listdir", forbid_discovery)
    assert _reader(transport, receipt, identity) == original
    assert orphan_record.read_bytes() == b'{"error_body":"' + CANARY.encode() + b'"}'


def test_persisted_record_rejects_invalid_reservations_and_final_snapshot(tmp_path):
    transport, budget, receipt, _target, _identity = _reader_case(tmp_path)
    record = json.loads(_reader(transport, receipt, file_identity(receipt.stat())))
    final = budget.receipt()

    for ordinal in (True, False, 0, 2, 1.0, "1"):
        with pytest.raises(ValueError, match="record_invalid"):
            transport._validate_persisted_record(record, final, ordinal)
    empty = dict(final)
    empty.update(
        reserved_attempts=0, transport_started=0, transport_completed=0,
        transport_incomplete=0, remaining_allocation=1,
    )
    with pytest.raises(ValueError, match="record_invalid"):
        transport._validate_persisted_record(record, empty, 1)
    for invalid in ({}, {**final, "limit": 2**2000}, {**final, "reserved_attempts": True}):
        with pytest.raises(ValueError, match="record_invalid"):
            transport._validate_persisted_record(record, invalid, 1)
    foreign = dict(final)
    foreign["role"] = "technical"
    with pytest.raises(ValueError, match="record_invalid"):
        transport._validate_persisted_record(record, foreign, 1)


def _private_receipt_budget(tmp_path: Path, role: str = "builder", limit: int = 1):
    private_dir = tmp_path / "private"
    private_dir.mkdir(mode=0o700)
    private_dir.chmod(0o700)
    receipt_path = private_dir / "provider-call-receipt.json"
    budget = ProviderCallEntitlement(role, limit).create(receipt_path=receipt_path)
    return private_dir, receipt_path, budget


@pytest.mark.parametrize(("payload", "expected_line"), [
    (b"data: null\n\ndata: [DONE]\n\n", 1),
    (b'data: {"choices":[{"delta":{"content":"shape-uncommitted-text"}}]}\n\n'
     b'data: {"choices":"' + CANARY.encode() + b'"}\n\n'
     b"data: [DONE]\n\n", 3),
], ids=["scalar-null", "choices-non-list-after-content"])
def test_real_http_malformed_sse_shape_records_stream_partial_evidence(
    tmp_path, monkeypatch, payload, expected_line,
):
    private_dir, receipt_path, budget = _private_receipt_budget(tmp_path)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)

    def malformed_sse(_path, _body, _ordinal):
        return 200, payload, {"Content-Type": "text/event-stream"}, None

    with _loopback(malformed_sse) as (url, calls):
        model = HttpModel(_cfg(url + "/v1", stream=True), provider_call_budget=budget)
        with pytest.raises(ModelUnavailable) as caught:
            model.complete([])
        assert len(calls) == 1
    failure = caught.value
    assert type(failure) is ModelUnavailable
    assert failure.kind == "stream_partial"
    assert failure.status is None and failure.usage_uncertain is True
    assert failure.fallback_allowed is False and failure.retryable is False
    assert failure.reason == f"malformed_sse:shape:line={expected_line}"
    assert "shape-uncommitted-text" not in str(failure)
    assert CANARY not in str(failure)
    sidecar = _sidecar(receipt_path, 1)
    raw = sidecar.read_bytes()
    evidence = json.loads(raw)
    assert evidence["format"] == "nextgen.provider-transport-failure.v1"
    assert evidence["attempt_ordinal"] == 1
    assert evidence["kind"] == "stream_partial"
    assert evidence["http_status"] is None
    assert evidence["response_field_observed"] is True
    assert evidence["usage_uncertain"] is True
    assert evidence["model_verified"] is False
    assert evidence["retry_after_seconds"] is None
    assert evidence["retry_after_hint_only"] is False
    assert evidence["automatic_retry"] == "forbidden"
    assert evidence["retry_eligibility"] == "owner_reconcile_and_new_ack_required"
    assert evidence["allocation"] == {
        "role": "builder", "limit": 1, "reserved_attempts": 1,
        "transport_started": 1, "transport_completed": 0, "transport_incomplete": 1,
        "blocked_attempts": 0, "remaining_allocation": 0,
    }
    assert CANARY.encode() not in raw and b"shape-uncommitted-text" not in raw
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert stat.S_IMODE(sidecar.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
    assert sorted(path.name for path in private_dir.iterdir()) == ["provider-call-receipt.json"]
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt == budget.receipt()
    assert receipt_path.read_bytes() == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"],
            receipt["transport_completed"], receipt["transport_incomplete"]) == (1, 1, 0, 1)


def test_real_http_429_retry_after_ms_is_bounded_hint_only(tmp_path, monkeypatch):
    private_dir, receipt_path, budget = _private_receipt_budget(tmp_path)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)

    def limited(_path, _body, _ordinal):
        return 429, {"error": {"message": CANARY}}, {
            "Retry-After": "garbage", "Retry-After-Ms": "1250",
        }, CANARY

    with _loopback(limited) as (url, calls):
        model = HttpModel(_cfg(url + "/v1?fixture=" + CANARY), provider_call_budget=budget, retry_max=0)
        with pytest.raises(ModelUnavailable) as caught:
            model.complete([{"role": "user", "content": CANARY}])
        assert len(calls) == 1
    failure = caught.value
    assert (failure.kind, failure.status, failure.retry_after_s, failure.usage_uncertain) == (
        "rate_limited", 429, 1.25, False,
    )
    assert CANARY not in str(failure)
    assert "garbage" not in str(failure) and "1250" not in str(failure)
    sidecar = _sidecar(receipt_path, 1)
    raw = sidecar.read_bytes()
    evidence = json.loads(raw)
    assert evidence["kind"] == "rate_limited"
    assert evidence["http_status"] == 429
    assert evidence["retry_after_seconds"] == 1.25
    assert evidence["retry_after_hint_only"] is True
    assert evidence["automatic_retry"] == "forbidden"
    assert evidence["retry_eligibility"] == "no_automatic_retry"
    assert evidence["usage_uncertain"] is False
    assert evidence["model_verified"] is False
    assert evidence["response_field_observed"] is True
    assert evidence["next_attempt_authorization"] == "owner_reconcile_and_new_ack_required"
    assert len(raw) <= MAX_RECORD_BYTES
    assert CANARY.encode() not in raw
    assert b"garbage" not in raw and b"1250" not in raw and b"Retry-After-Ms" not in raw
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
    assert sorted(path.name for path in private_dir.iterdir()) == ["provider-call-receipt.json"]
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt == budget.receipt()
    assert receipt_path.read_bytes() == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"],
            receipt["transport_incomplete"], receipt["blocked_attempts"],
            receipt["exhaustion_count"]) == (1, 1, 0, 1, 0, 0)


def test_invalid_retry_after_ms_is_conservative_without_raw_header(tmp_path, monkeypatch):
    private_dir, receipt_path, budget = _private_receipt_budget(tmp_path)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)
    raw_ms = CANARY + "_604800001"
    calls = []

    def fail_local_transport(request, *, timeout):
        calls.append((request.get_method(), timeout))
        raise urllib.error.HTTPError(
            request.full_url, 429, CANARY,
            {"Retry-After": "not-a-date", "Retry-After-Ms": raw_ms},
            io.BytesIO(b'{"error":{"message":"' + CANARY.encode() + b'"}}'),
        )

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", fail_local_transport)
    model = HttpModel(_cfg("http://127.0.0.1:9/v1?fixture=" + CANARY), provider_call_budget=budget)
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([{"role": "user", "content": CANARY}])
    assert calls == [("POST", 2.0)]
    failure = caught.value
    assert failure.kind == "http_429" and failure.status == 429
    assert failure.retry_after_s is None and failure.usage_uncertain is False
    assert CANARY not in str(failure)
    assert raw_ms not in str(failure) and "not-a-date" not in str(failure)
    assert "Retry-After" not in str(failure)
    sidecar = _sidecar(receipt_path, 1)
    raw = sidecar.read_bytes()
    evidence = json.loads(raw)
    assert evidence["kind"] == "http_429"
    assert evidence["http_status"] == 429
    assert evidence["retry_after_seconds"] is None
    assert evidence["retry_after_hint_only"] is False
    assert evidence["automatic_retry"] == "forbidden"
    assert evidence["retry_eligibility"] == "no_automatic_retry"
    assert evidence["usage_uncertain"] is False
    assert evidence["response_field_observed"] is True
    assert CANARY.encode() not in raw
    assert b"not-a-date" not in raw and b"Retry-After" not in raw
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt == budget.receipt()
    assert receipt_path.read_bytes() == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"],
            receipt["transport_incomplete"]) == (1, 1, 0, 1)


def test_pre_reserved_concurrent_denial_disk_receipt_matches_memory_under_lock(tmp_path, monkeypatch):
    from sqwidix.model import ProviderCallBudget

    private_dir = tmp_path / "private"
    private_dir.mkdir(mode=0o700)
    private_dir.chmod(0o700)
    receipt_path = private_dir / "provider-call-receipt.json"
    original_write = ProviderCallBudget._write
    receipt_writes = []
    lock_held = []
    published = []

    def observe_receipt_write(budget, snapshot):
        if budget._receipt_path == receipt_path:
            receipt_writes.append(dict(snapshot))
            lock_held.append(budget._lock.locked())
            published.append((
                snapshot["reserved_attempts"], snapshot["transport_started"],
                snapshot["transport_completed"], snapshot["blocked_attempts"],
                snapshot["exhaustion_count"], snapshot["remaining_allocation"],
            ))
        return original_write(budget, snapshot)

    monkeypatch.setattr(ProviderCallBudget, "_write", observe_receipt_write)
    budget = ProviderCallEntitlement("builder", 1).create(receipt_path=receipt_path)
    assert budget.reserve() == 1
    budget.transport_started()
    url_calls = []

    def forbidden_transport(request, *, timeout):
        url_calls.append(request.full_url)
        raise AssertionError("denied pre-reserved attempts must never reach transport")

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", forbidden_transport)
    denied = []
    errors = []
    both = threading.Barrier(2)

    def invoke():
        try:
            both.wait(timeout=5)
            HttpModel(_cfg("http://127.0.0.1:9/v1"), provider_call_budget=budget).complete([])
        except ProviderCallLimit as exc:
            denied.append(exc)
        except BaseException as exc:  # surfaced through the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=invoke) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(denied) == 2 and all(type(exc) is ProviderCallLimit for exc in denied)
    assert url_calls == []
    assert len(receipt_writes) == len(lock_held) == len(published) == 5
    assert all(lock_held)
    assert published == [
        (0, 0, 0, 0, 0, 1),
        (1, 0, 0, 0, 0, 0),
        (1, 1, 0, 0, 0, 0),
        (1, 1, 0, 1, 1, 0),
        (1, 1, 0, 2, 2, 0),
    ]
    assert all(
        left[index] <= right[index]
        for left, right in zip(published, published[1:])
        for index in range(5)
    )
    assert all(entry[3] == entry[4] for entry in published)
    memory = budget.receipt()
    disk = json.loads(receipt_path.read_bytes())
    assert validate_provider_call_receipt(memory, expected_role="builder") == memory
    assert disk == memory
    assert receipt_path.read_bytes() == _canonical(memory)
    assert (memory["reserved_attempts"], memory["transport_started"], memory["transport_completed"],
            memory["transport_incomplete"], memory["blocked_attempts"], memory["exhaustion_count"],
            memory["remaining_allocation"]) == (1, 1, 0, 1, 2, 2, 0)
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
    assert sorted(path.name for path in private_dir.iterdir()) == ["provider-call-receipt.json"]
    assert not private_dir.with_name(private_dir.name + ".transport-failures").exists()


def test_quota_json_lowercase_retry_after_ms_keeps_bounded_hint_only_metadata(tmp_path, monkeypatch):
    private_dir, receipt_path, budget = _private_receipt_budget(tmp_path)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)
    calls = []

    class _QuotaResponse(io.BytesIO):
        status = 200
        headers = {"Content-Type": "application/json", "retry-after-ms": "1250"}

    def local_transport(request, *, timeout):
        calls.append((request.get_method(), timeout))
        return _QuotaResponse(json.dumps({"base_resp": {"status_code": 2056}}).encode())

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", local_transport)
    model = HttpModel(_cfg("http://127.0.0.1:9/v1?fixture=" + CANARY), provider_call_budget=budget)
    with pytest.raises(ModelUnavailable) as caught:
        model.complete([{"role": "user", "content": CANARY}])
    assert calls == [("POST", 2.0)]
    failure = caught.value
    assert (failure.kind, failure.status, failure.retry_after_s, failure.usage_uncertain) == (
        "quota_exhausted", 200, 1.25, False,
    )
    assert CANARY not in str(failure)
    assert "Retry-After-Ms" not in str(failure) and "1250" not in str(failure)
    sidecar = _sidecar(receipt_path, 1)
    raw = sidecar.read_bytes()
    evidence = json.loads(raw)
    assert evidence["format"] == "nextgen.provider-transport-failure.v1"
    assert evidence["attempt_ordinal"] == 1
    assert evidence["kind"] == "quota_exhausted"
    assert evidence["http_status"] == 200
    assert evidence["retry_after_seconds"] == 1.25
    assert evidence["retry_after_hint_only"] is True
    assert evidence["automatic_retry"] == "forbidden"
    assert evidence["retry_eligibility"] == "configuration_refusal_no_retry"
    assert evidence["next_attempt_authorization"] == "owner_reconcile_and_new_ack_required"
    assert evidence["usage_uncertain"] is False
    assert evidence["model_verified"] is False
    assert evidence["response_field_observed"] is True
    assert len(raw) <= MAX_RECORD_BYTES
    assert CANARY.encode() not in raw
    assert b"retry-after-ms" not in raw and b"1250" not in raw
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt == budget.receipt()
    assert receipt_path.read_bytes() == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"],
            receipt["transport_incomplete"], receipt["remaining_allocation"]) == (1, 1, 0, 1, 0)
    assert sorted(path.name for path in private_dir.iterdir()) == ["provider-call-receipt.json"]


@pytest.mark.parametrize(("server_headers", "expected_seconds"), [
    ({"retry-after-ms": "1250"}, 1.25),
    ({"retry-after": "5", "Retry-After-Ms": "1250"}, 5.0),
    ({"Retry-After": "garbage", "retry-after-ms": "1250"}, 1.25),
], ids=["lowercase-ms", "mixed-standard-wins", "mixed-invalid-standard-ms-fallback"])
def test_real_http_message_retry_headers_preserve_case_folding_and_hint_only(
    tmp_path, monkeypatch, server_headers, expected_seconds,
):
    private_dir, receipt_path, budget = _private_receipt_budget(tmp_path)
    monkeypatch.setattr("sqwidix.nextgen_transport_failure.time.time", lambda: OBSERVED_AT)

    def limited(_path, _body, _ordinal):
        return 429, {"error": {"message": CANARY}}, server_headers, CANARY

    with _loopback(limited) as (url, calls):
        model = HttpModel(_cfg(url + "/v1?fixture=" + CANARY), provider_call_budget=budget, retry_max=0)
        with pytest.raises(ModelUnavailable) as caught:
            model.complete([{"role": "user", "content": CANARY}])
        assert len(calls) == 1
    failure = caught.value
    assert (failure.kind, failure.status, failure.retry_after_s, failure.usage_uncertain) == (
        "rate_limited", 429, expected_seconds, False,
    )
    assert CANARY not in str(failure)
    assert "Retry-After-Ms" not in str(failure)
    assert "garbage" not in str(failure) and "1250" not in str(failure)
    sidecar = _sidecar(receipt_path, 1)
    raw = sidecar.read_bytes()
    evidence = json.loads(raw)
    assert evidence["kind"] == "rate_limited"
    assert evidence["http_status"] == 429
    assert evidence["retry_after_seconds"] == expected_seconds
    assert evidence["retry_after_hint_only"] is True
    assert evidence["automatic_retry"] == "forbidden"
    assert evidence["retry_eligibility"] == "no_automatic_retry"
    assert evidence["usage_uncertain"] is False
    assert evidence["model_verified"] is False
    assert CANARY.encode() not in raw
    assert b"garbage" not in raw and b"1250" not in raw
    assert b"retry-after-ms" not in raw
    receipt = validate_provider_call_receipt(json.loads(receipt_path.read_bytes()), expected_role="builder")
    assert receipt == budget.receipt()
    assert receipt_path.read_bytes() == _canonical(receipt)
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"],
            receipt["transport_incomplete"]) == (1, 1, 0, 1)
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
