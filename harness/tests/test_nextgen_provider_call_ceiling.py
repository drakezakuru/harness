"""Bounded provider transport reservations at real offline construction seams."""
from __future__ import annotations

import io
import hashlib
import json
import threading
import urllib.error
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from sqwidix.loop import run_task
from sqwidix.model import (
    FallbackModel, HttpModel, ProviderCallEntitlement, ProviderCallLimit,
    ModelError, ModelUnavailable, validate_provider_call_receipt,
)
from sqwidix.nextgen_executor import ExecutorSpec
from sqwidix.nextgen_provider_adapter import provider_intent, trusted_provider_runner
from sqwidix.nextgen_provider_cli import _composition
from sqwidix.nextgen_provider_runtime import (
    PROVIDER_BUILDER_ADAPTER, ProviderComposition, ProviderConfigError, configured_provider_builder,
)
from sqwidix.nextgen_review_models import Budget, ReviewError, canonical
from sqwidix.port import ToolError
from test_nextgen_provider_composition import (
    LoopbackProvider, assert_parent_clean, case_files, git as fixture_git, invoke,
)


LOOPBACK_URL = "http://127.0.0.1:9/v1"


def _envelope(text: str) -> io.BytesIO:
    return io.BytesIO(json.dumps({
        "id": "offline-cap-response",
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }).encode())


def _action(kind: str, **params) -> str:
    return json.dumps({"action": kind, "params": params})


def _case(tmp_path: Path, *, live: bool = False, fallback: bool = False):
    provider = SimpleNamespace(url=LOOPBACK_URL, mode="provider-call-cap")
    case = case_files(tmp_path, provider, live=live, fallback=fallback)
    fixture_git(case["source"], "config", "user.name", "Offline Fixture")
    fixture_git(case["source"], "config", "user.email", "fixture@localhost")
    return case


def _spy(monkeypatch, responder):
    calls = []

    def urlopen(request, *, timeout):
        body = None if request.data is None else json.loads(request.data)
        calls.append({"url": request.full_url, "timeout": timeout, "body": body,
                      "method": request.get_method()})
        return responder(request, body, len(calls))

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", urlopen)
    return calls


def _builder(case, composition, *, context: dict | None = None):
    payload = composition.executor_payload()
    if context is not None:
        payload["context"] = context
    inputs = case["state"] / "inputs"
    inputs.mkdir(mode=0o700, parents=True)
    config_ref = inputs / "gen-cap.json"
    config_ref.write_bytes(canonical(payload))
    config_ref.chmod(0o600)
    target_ref = Path(str(config_ref) + ".target")
    target_ref.write_bytes(canonical({
        "format": "nextgen.provider-target.v1", "target": composition.target,
        "config_sha256": __import__("hashlib").sha256(config_ref.read_bytes().rstrip(b"\n")).hexdigest(),
    }))
    target_ref.chmod(0o600)
    runtime = case["state"] / "runtime"
    spec = ExecutorSpec(
        "gen-cap", "provider-cap-test", str(case["source"]), case["head"],
        provider_intent(case["binding"], composition).title,
        str(case["state"] / "work"), str(runtime), Budget(seconds=20.0, steps=4, cycles=1),
        runtime_adapter=PROVIDER_BUILDER_ADAPTER, config_ref=str(config_ref),
        expected_model_identity=composition.primary.model,
        provider_call_entitlement=composition.call_entitlement("builder"),
    )
    cfg, deps = configured_provider_builder(spec, case["source"], runtime)
    cfg = replace(
        cfg,
        workspace=replace(cfg.workspace, root=str(case["source"])),
        session=replace(cfg.session, dir=str(runtime / "sessions")),
        limits=replace(cfg.limits, seconds=20.0, steps=2, cycles=1),
    )
    return cfg, deps


def _review_gateway(composition: ProviderComposition, case):
    path = case["state"] / "review-config.json"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(canonical(composition.reviewer_payload()))
    path.chmod(0o600)
    return composition.reviewer_gateway(str(path))


def test_real_http_builder_two_calls_then_third_denied_before_transport(monkeypatch):
    from sqwidix.config import ModelConfig

    budget = ProviderCallEntitlement("builder", 2).create()
    cfg = ModelConfig(base_url=LOOPBACK_URL, model="builder-mock", timeout=12.0,
                      retry_max=0, empty_retries=0)
    model = HttpModel(cfg, provider_call_budget=budget)
    messages = [{"role": "user", "content": "canonical bounded input"}]
    calls = _spy(monkeypatch, lambda _request, _body, _index: _envelope(_action("finish", summary="ok")))

    assert type(model) is HttpModel
    assert model.complete_with_timeout(messages, 30.0).text
    assert model.complete_with_timeout(messages, 4.0).text
    with pytest.raises(ProviderCallLimit, match="provider_call_limit") as failure:
        model.complete_with_timeout(messages, 3.0)

    assert len(calls) == 2
    assert [item["timeout"] for item in calls] == [12.0, 4.0]
    assert [item["url"] for item in calls] == [LOOPBACK_URL + "/chat/completions"] * 2
    assert [item["body"] for item in calls] == [{"model": "builder-mock", "messages": messages}] * 2
    assert all("max_tokens" not in item["body"] and "max_completion_tokens" not in item["body"] for item in calls)
    receipt = validate_provider_call_receipt(budget.receipt(), expected_role="builder")
    assert receipt == failure.value.receipt
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"]) == (2, 2, 2)
    assert (receipt["blocked_attempts"], receipt["exhaustion_count"], receipt["remaining_allocation"]) == (1, 1, 0)


def test_real_builder_and_model_compactor_share_two_call_entitlement(tmp_path, monkeypatch):
    case = _case(tmp_path)
    composition = _composition(str(case["composition"]), str(case["harness"]))
    composition = replace(composition, call_entitlements=(
        ProviderCallEntitlement("builder", 1), *composition.call_entitlements[1:],
    ))
    cfg, deps = _builder(case, composition, context={
        "max_chars": 1, "keep_groups": 1, "compaction": "model", "summary_chain": 2,
    })
    seen = []

    def respond(_request, body, index):
        assert index <= 1, "compaction and follow-up must be denied before HTTP"
        is_summary = body["messages"][0]["content"].startswith("Ты сжимаешь")
        seen.append("compaction" if is_summary else "builder")
        if not is_summary and index == 1:
            return _envelope(_action("write", path=composition.target, content=composition.content))
        return _envelope(_action("read", path=composition.target))

    calls = _spy(monkeypatch, respond)
    report = run_task(cfg, deps, provider_intent(case["binding"], composition).title, "cap-compaction")

    assert report.stop_reason == "model_error"
    assert "provider_call_limit" in report.summary
    assert seen == ["builder"]
    assert len(calls) == 1
    receipt = deps.model._provider_call_budget.receipt()
    assert receipt["reserved_attempts"] == receipt["transport_started"] == receipt["transport_completed"] == 1
    assert receipt["blocked_attempts"] >= 1 and receipt["remaining_allocation"] == 0
    journal = (Path(cfg.session.dir) / "cap-compaction" / "session.jsonl").read_text().splitlines()
    compaction = [json.loads(line) for line in journal if '"kind": "compaction"' in line]
    assert compaction and any("ProviderCallLimit" in line for line in journal)


def test_full_four_calls_and_fifth_denied_without_success_run_receipt(tmp_path, monkeypatch):
    case = _case(tmp_path)
    composition = _composition(str(case["composition"]), str(case["harness"]))
    cfg, deps = _builder(case, composition)
    builder_done = False

    def respond(_request, _body, index):
        if not builder_done:
            action = "write" if index == 1 else "finish"
            params = {"path": composition.target, "content": composition.content} if action == "write" else {"summary": "done"}
            return _envelope(_action(action, **params))
        return _envelope('{"schema_version":1}')

    calls = _spy(monkeypatch, respond)
    report = run_task(cfg, deps, provider_intent(case["binding"], composition).title, "cap-four")
    assert report.stop_reason == "finish"
    builder_done = True
    gateway = _review_gateway(composition, case)
    receipts = {"builder": deps.model._provider_call_budget.receipt()}
    for profile in composition.profiles():
        reply = gateway.complete(profile, [{"role": "user", "content": "bounded review"}], remaining_seconds=4.0)
        assert reply.model_identity == composition.primary.model and not reply.reply.used_fallback
        receipts[profile.view] = gateway._budget(profile).receipt()

    assert len(calls) == 4
    assert [receipts[role]["reserved_attempts"] for role in ("builder", "technical", "client")] == [2, 1, 1]
    assert sum(item["transport_completed"] for item in receipts.values()) == 4
    with pytest.raises(ProviderCallLimit, match="provider_call_limit"):
        deps.model.complete([{"role": "user", "content": "forbidden fifth"}])
    assert len(calls) == 4
    assert sum(item["blocked_attempts"] for item in [
        deps.model._provider_call_budget.receipt(), receipts["technical"], receipts["client"],
    ]) == 1
    # This direct real-factory composition never invokes the CLI admission path.
    assert not (case["state"] / "receipts").exists()
    assert not (case["state"] / "state.sqlite3").exists()


def test_each_fresh_reviewer_has_one_allocation_and_catchup_is_typed(tmp_path, monkeypatch):
    case = _case(tmp_path)
    composition = _composition(str(case["composition"]), str(case["harness"]))
    gateway = _review_gateway(composition, case)
    calls = _spy(monkeypatch, lambda _request, _body, _index: _envelope('{"schema_version":1}'))

    for profile in composition.profiles():
        gateway.complete(profile, [{"role": "user", "content": profile.view}], remaining_seconds=5.0)
    assert len(calls) == 2
    for profile in composition.profiles():
        with pytest.raises(ReviewError, match="provider_call_limit"):
            gateway.complete(profile, [{"role": "user", "content": "catch-up"}], remaining_seconds=5.0)
        receipt = gateway._budget(profile).receipt()
        assert receipt["reserved_attempts"] == receipt["transport_completed"] == 1
        assert receipt["blocked_attempts"] == receipt["exhaustion_count"] == 1
        assert receipt["remaining_allocation"] == 0
    assert len(calls) == 2


def test_live_fallback_is_rejected_before_ack_or_secret_resolution(tmp_path, monkeypatch):
    case = _case(tmp_path, live=True, fallback=True)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("live fallback must stop before ack and secrets")

    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", forbidden)
    monkeypatch.setattr("sqwidix.model.resolve_secret_ref", forbidden)
    monkeypatch.setattr("sqwidix.nextgen_provider_cli._consume_live_ack", forbidden)
    rc, out, err, _args = invoke(case, "run-once", "--live-ack", str(tmp_path / "unused-ack.json"))
    assert rc == 2 and not out and "live_fallback_not_bounded" in err
    assert not case["state"].exists()


@pytest.mark.parametrize("field", ["builder", "technical", "client"])
def test_parent_entitlements_cannot_exceed_four_calls(tmp_path, field):
    case = _case(tmp_path)
    value = _composition(str(case["composition"]), str(case["harness"]))
    entitlements = list(value.call_entitlements)
    index = ("builder", "technical", "client").index(field)
    entitlements[index] = ProviderCallEntitlement(field, 3 if field == "builder" else 2)
    with pytest.raises(ProviderConfigError, match="call_entitlements"):
        replace(value, call_entitlements=tuple(entitlements))


def test_offline_fallback_consumes_same_role_allocation(monkeypatch):
    from sqwidix.config import ModelConfig

    budget = ProviderCallEntitlement("builder", 2).create()
    primary = ModelConfig(base_url="http://127.0.0.1:9/primary/v1", model="primary", key_file=None)
    fallback = ModelConfig(base_url="http://127.0.0.1:9/fallback/v1", model="fallback", key_file=None)
    model = FallbackModel(primary, fallback, retry_max=0, provider_call_budget=budget)

    def respond(request, _body, _index):
        if request.full_url.startswith(primary.base_url):
            raise urllib.error.HTTPError(request.full_url, 503, "offline", {}, io.BytesIO(b"{}"))
        return _envelope(_action("finish", summary="fallback ok"))

    calls = _spy(monkeypatch, respond)
    reply = model.complete_step([], remaining=5.0, require_known_usage=False)
    assert reply.used_fallback and len(calls) == 2
    assert model._routes[0][0]._provider_call_budget is model._routes[1][0]._provider_call_budget is budget
    with pytest.raises(ProviderCallLimit):
        model.complete([])
    assert len(calls) == 2
    receipt = budget.receipt()
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"]) == (2, 2, 1)
    assert receipt["transport_incomplete"] == receipt["blocked_attempts"] == 1


def test_uncertain_primary_failure_cannot_hide_typed_fallback_limit(monkeypatch):
    from sqwidix.config import ModelConfig

    budget = ProviderCallEntitlement("technical", 1).create()
    primary = ModelConfig(base_url="http://127.0.0.1:9/primary/v1", model="primary", key_file=None)
    fallback = ModelConfig(base_url="http://127.0.0.1:9/fallback/v1", model="fallback", key_file=None)
    model = FallbackModel(primary, fallback, retry_max=0, provider_call_budget=budget)

    def fail_primary(request, _body, _index):
        raise urllib.error.HTTPError(request.full_url, 503, "offline", {}, io.BytesIO(b"{}"))

    calls = _spy(monkeypatch, fail_primary)
    with pytest.raises(ProviderCallLimit, match="provider_call_limit") as failure:
        model.complete_step([], remaining=5.0, require_known_usage=False)
    assert failure.value.kind == failure.value.code == "provider_call_limit"
    assert len(calls) == 1
    assert budget.receipt()["blocked_attempts"] == 1


def test_catalog_generation_and_late_diagnostic_share_allocation(monkeypatch):
    from sqwidix.config import ModelConfig

    budget = ProviderCallEntitlement("builder", 2).create()
    model = HttpModel(ModelConfig(base_url=LOOPBACK_URL, model="picked", key_file=None, timeout=None),
                      provider_call_budget=budget)

    def respond(request, _body, _index):
        if request.full_url.endswith("/models"):
            return io.BytesIO(b'{"data":[{"id":"picked"}]}')
        return _envelope("OK")

    calls = _spy(monkeypatch, respond)
    assert model.check(timeout=7) is True
    assert model.probe_generation().ok is True
    with pytest.raises(ProviderCallLimit, match="provider_call_limit"):
        model.diagnose_catalog()
    probe = model.probe_generation()
    assert not probe.ok and "provider_call_limit" in probe.detail
    assert len(calls) == 2
    assert calls[0]["method"] == "GET"
    assert budget.receipt()["transport_completed"] == 2
    assert budget.receipt()["blocked_attempts"] == 2


def test_failed_transport_does_not_refund_and_late_parse_closes_response(monkeypatch):
    from sqwidix.config import ModelConfig

    budget = ProviderCallEntitlement("builder", 2).create()
    model = HttpModel(ModelConfig(base_url=LOOPBACK_URL, model="picked", key_file=None, retry_max=0),
                      provider_call_budget=budget)
    responses = []

    def respond(_request, _body, index):
        if index == 1:
            raise urllib.error.URLError(ConnectionRefusedError("offline refusal"))
        response = io.BytesIO(b"not-json")
        responses.append(response)
        return response

    calls = _spy(monkeypatch, respond)
    with pytest.raises(ModelUnavailable, match="connection_refused"):
        model.complete([])
    with pytest.raises(ModelError):
        model.complete([])
    assert responses[0].closed
    assert len(calls) == 2
    receipt = budget.receipt()
    assert (receipt["reserved_attempts"], receipt["transport_started"], receipt["transport_completed"]) == (2, 2, 0)
    assert receipt["transport_incomplete"] == 2 and receipt["remaining_allocation"] == 0
    with pytest.raises(ProviderCallLimit):
        model.complete([])
    assert len(calls) == 2


def test_stop_before_flight_is_conservative_and_never_hits_urlopen(monkeypatch):
    from sqwidix.config import ModelConfig

    budget = ProviderCallEntitlement("builder", 1).create()
    model = HttpModel(ModelConfig(base_url=LOOPBACK_URL, model="picked", key_file=None),
                      provider_call_budget=budget)
    calls = _spy(monkeypatch, lambda _request, _body, _index: _envelope("must not run"))
    original_write = budget._write

    def stop_before_flight(snapshot):
        if snapshot["transport_started"]:
            raise ToolError("owned stop before flight")
        original_write(snapshot)

    monkeypatch.setattr(budget, "_write", stop_before_flight)
    with pytest.raises(ToolError, match="stop before flight"):
        model.complete([])
    assert calls == []
    assert budget.receipt()["reserved_attempts"] == budget.receipt()["transport_started"] == 1
    assert budget.receipt()["transport_completed"] == 0
    monkeypatch.setattr(budget, "_write", original_write)
    with pytest.raises(ProviderCallLimit):
        model.complete([])
    assert calls == [] and budget.receipt()["blocked_attempts"] == 1


def test_atomic_reservations_do_not_hold_lock_over_transport(monkeypatch):
    from sqwidix.config import ModelConfig

    budget = ProviderCallEntitlement("builder", 2).create()
    model = HttpModel(ModelConfig(base_url=LOOPBACK_URL, model="picked", key_file=None),
                      provider_call_budget=budget)
    in_transport = threading.Barrier(2)
    lock = threading.Lock()
    transport_count = 0

    def respond(_request, _body, _index):
        nonlocal transport_count
        # A direct receipt read would deadlock if reservation/start held its lock over I/O.
        assert budget.receipt()["reserved_attempts"] <= 2
        with lock:
            transport_count += 1
            current = transport_count
        if current <= 2:
            in_transport.wait(timeout=5)
        return _envelope("OK")

    calls = _spy(monkeypatch, respond)
    outcomes = []
    start = threading.Barrier(6)

    def invoke_model():
        start.wait(timeout=5)
        try:
            model.complete([])
            outcomes.append("completed")
        except ProviderCallLimit:
            outcomes.append("blocked")

    threads = [threading.Thread(target=invoke_model) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert outcomes.count("completed") == 2 and outcomes.count("blocked") == 4
    assert len(calls) == 2
    assert budget.receipt()["reserved_attempts"] == budget.receipt()["transport_completed"] == 2
    assert budget.receipt()["blocked_attempts"] == 4


def test_receipt_rewriter_cannot_spoof_success_or_add_payloads():
    budget = ProviderCallEntitlement("technical", 1).create()
    receipt = validate_provider_call_receipt(budget.receipt())
    assert set(receipt) == {
        "format", "scope", "role", "limit", "reserved_attempts", "transport_started",
        "transport_completed", "transport_incomplete", "blocked_attempts", "exhaustion_count",
        "remaining_allocation",
    }
    for bad in (
        {**receipt, "transport_completed": 1},
        {**receipt, "reserved_attempts": 2},
        {**receipt, "key_file": "forbidden"},
        {**receipt, "request_body": {}},
    ):
        with pytest.raises(ValueError, match="provider_call_receipt"):
            validate_provider_call_receipt(bad)
    with pytest.raises(TypeError, match="not_serializable"):
        import pickle
        pickle.dumps(budget)


def _tampered_usage_before_store_admission(mode, root: Path, admissions, *, replay=None):
    by_role = {item.role: item for item in admissions}
    target_role = "builder" if mode == "builder-incomplete" else "technical"
    technical = by_role[target_role]
    receipt_path = root / technical.receipt_path
    lineage_path = root / technical.lineage_path
    receipt = json.loads(receipt_path.read_bytes())
    lineage = json.loads(lineage_path.read_bytes())
    if mode == "missing":
        receipt_path.unlink()
        return
    if mode == "noncanonical":
        lineage_path.write_text(json.dumps(lineage, indent=2), encoding="utf-8")
        lineage_path.chmod(0o600)
        return
    if mode == "malformed":
        lineage_path.write_bytes(b'{"format":')
        lineage_path.chmod(0o600)
        return
    if mode == "extra":
        extra = root / by_role["client"].receipt_path
        duplicate = extra.with_name("client-extra-receipt.json")
        duplicate.write_bytes(extra.read_bytes())
        duplicate.chmod(0o600)
        return
    if mode == "cross-run":
        replay_receipt, replay_lineage = replay
        receipt_path.write_bytes(replay_receipt)
        lineage["source"] = replay_lineage["source"]
        lineage["source_sha256"] = replay_lineage["source_sha256"]
        lineage["receipt"] = receipt
        lineage["receipt_path"] = receipt_path.name
        lineage["receipt_sha256"] = hashlib.sha256(receipt_path.read_bytes().rstrip(b"\n")).hexdigest()
        lineage_path.write_bytes(canonical(lineage))
        lineage_path.chmod(0o600)
        receipt_path.chmod(0o600)
        return
    if mode in {"incomplete", "builder-incomplete", "denied"}:
        if mode in {"incomplete", "builder-incomplete"}:
            receipt["transport_completed"] -= 1
            receipt["transport_incomplete"] = 1
        else:
            receipt["blocked_attempts"] = receipt["exhaustion_count"] = 1
        receipt_path.write_bytes(canonical(receipt))
        # Keep the linkage schema and hash/source chain self-consistent. The
        # semantic usage fence must reject, not merely a stale digest check.
        lineage["receipt"] = receipt
        lineage["receipt_sha256"] = hashlib.sha256(receipt_path.read_bytes().rstrip(b"\n")).hexdigest()
        lineage_path.write_bytes(canonical(lineage))
    elif mode == "spoofed-session":
        lineage["source"]["session_id"] = "another-run-session"
        lineage["source_sha256"] = hashlib.sha256(canonical(lineage["source"])).hexdigest()
        lineage_path.write_bytes(canonical(lineage))
    else:
        raise AssertionError(mode)
    receipt_path.chmod(0o600)
    lineage_path.chmod(0o600)


def _real_admission_case(tmp_path, monkeypatch, *, mode=None, replay=None, tamper_stage="record"):
    from sqwidix.nextgen_store import NextGenStore
    from sqwidix.nextgen_work import TaskStatus

    tmp_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_path.chmod(0o700)
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        composition = _composition(str(case["composition"]), str(case["harness"]))
        original = NextGenStore.record_generation_review
        timeline = []
        candidate_artifact = {}
        lineage_context = {}

        def before_store_admission(store, lease, observed):
            assert observed.review.verdict == "accepted"
            assert store.outbox() == []
            timeline.append("before_admission")
            admissions = observed.admission.provider_calls
            assert len(admissions) == 3
            assert {item.role for item in admissions} == {"builder", "technical", "client"}
            root = store.directory / "composition"
            lineage_context.update(root=root, admissions=admissions)
            for item in admissions:
                assert hashlib.sha256((root / item.receipt_path).read_bytes().rstrip(b"\n")).hexdigest() \
                    == item.receipt_sha256
                assert hashlib.sha256((root / item.lineage_path).read_bytes().rstrip(b"\n")).hexdigest() \
                    == item.lineage_sha256
            assert provider.calls == [("mock-primary", "builder"), ("mock-primary", "builder"),
                                      ("mock-primary", "review"), ("mock-primary", "review")]
            candidate = observed.review.candidate
            candidate_artifact["path"] = Path(candidate.artifact_path)
            candidate_artifact["bytes"] = candidate_artifact["path"].read_bytes()
            if mode is not None and tamper_stage == "record":
                _tampered_usage_before_store_admission(mode, root, admissions, replay=replay)
            timeline.append("after_tamper" if mode is not None and tamper_stage == "record"
                            else "control_still_unpublished")
            try:
                return original(store, lease, observed)
            finally:
                # Healthy commits expose their first handoff only here. Every
                # rejection must still have no visible successful outbox.
                timeline.append("admission_exit_outbox_" + str(len(store.outbox())))

        original_reopen = NextGenStore._reopen_review

        def tamper_after_initial_validation(store, lease, review, **kwargs):
            assert tamper_stage == "after-initial"
            assert store.outbox() == []
            _tampered_usage_before_store_admission(
                mode, lineage_context["root"], lineage_context["admissions"], replay=replay)
            timeline.append("tampered_after_initial_validation")
            returned = original_reopen(store, lease, review, **kwargs)
            assert store.outbox() == []
            return returned

        with monkeypatch.context() as patched:
            patched.setattr(NextGenStore, "record_generation_review", before_store_admission)
            if tamper_stage == "after-initial":
                patched.setattr(NextGenStore, "_reopen_review", tamper_after_initial_validation)
            rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        result = json.loads(out)
        receipt = result["receipt"]
        expected_status = TaskStatus.REVIEWED if mode is None else TaskStatus.BLOCKED
        with NextGenStore(case["state"]) as reopened:
            outbox_count = len(reopened.outbox())
            actual_status = reopened.task("provider-task").status
            if mode is None:
                assert outbox_count == 1
                assert reopened.outbox()[0].payload["integration"] == "pending-separate-integrator"
            else:
                assert outbox_count == 0
                assert actual_status is not TaskStatus.REVIEWED
                resumed = trusted_provider_runner(case["binding"], composition, store=reopened)
                resumed.run_bounds(1, resume=True)
                assert not reopened.outbox()
                assert reopened.task("provider-task").status is not TaskStatus.REVIEWED
        assert actual_status is expected_status
        assert len(provider.calls) == 4  # admission/audit/resume add no model calls
        assert candidate_artifact["path"].read_bytes() == candidate_artifact["bytes"]
        assert_parent_clean(case)
        return receipt, timeline, provider.calls


def test_full_process_precommit_lineage_binds_clean_four_call_handoff(tmp_path, monkeypatch):
    receipt, timeline, _calls = _real_admission_case(tmp_path, monkeypatch)
    assert receipt["final_disposition"] == "detached-reviewed-not-integrated"
    assert receipt["task_status"] == "reviewed"
    assert receipt["provider_call_usage"]["total"]["transport_completed"] == 4
    assert timeline == ["before_admission", "control_still_unpublished", "admission_exit_outbox_1"]


@pytest.mark.parametrize("mode", [
    "builder-incomplete", "incomplete", "denied", "missing", "noncanonical", "malformed", "extra", "spoofed-session",
])
def test_full_process_usage_fence_rejects_before_any_handoff_or_resume(tmp_path, monkeypatch, mode):
    receipt, timeline, _calls = _real_admission_case(tmp_path, monkeypatch, mode=mode)
    assert receipt["final_disposition"] == "nonpass-not-integrated"
    assert receipt["task_status"] != "reviewed"
    assert receipt["candidate_sha"]  # immutable candidate/diagnostic evidence remains
    assert timeline == ["before_admission", "after_tamper", "admission_exit_outbox_0"]


def test_second_precommit_audit_rejects_before_uncommitted_handoff_can_escape(tmp_path, monkeypatch):
    receipt, timeline, calls = _real_admission_case(
        tmp_path, monkeypatch, mode="builder-incomplete", tamper_stage="after-initial")
    assert receipt["final_disposition"] == "nonpass-not-integrated"
    assert receipt["task_status"] != "reviewed"
    assert timeline == ["before_admission", "control_still_unpublished",
                        "tampered_after_initial_validation", "admission_exit_outbox_0"]
    assert len(calls) == 4


def test_cross_run_receipt_replay_fails_closed_before_admission(tmp_path, monkeypatch):
    # Obtain genuine real-child bytes from a separate healthy run; no synthetic
    # call ledger is accepted as a substitute for the replayed evidence.
    from sqwidix.nextgen_store import NextGenStore

    donor_root = tmp_path / "donor"
    donor_root.mkdir(mode=0o700)
    donor_root.chmod(0o700)
    with LoopbackProvider() as donor:
        donor_case = case_files(donor_root, donor)
        rc, out, err, _args = invoke(donor_case, "run-offline")
        assert rc == 0, err
        provider_root = donor_case["state"] / "composition" / "inputs" / \
            "gen-attempt-1.json.review.provider-calls"
        receipt_path = next(path for path in provider_root.iterdir()
                            if path.name.startswith("technical-") and not path.name.endswith(".lineage.json"))
        lineage_path = provider_root / receipt_path.name.removesuffix(".json")
        lineage_path = lineage_path.with_name(lineage_path.name + ".lineage.json")
        with NextGenStore(donor_case["state"]) as store:
            assert len(store.outbox()) == 1
        replay = (receipt_path.read_bytes(), json.loads(lineage_path.read_bytes()))

    receipt, timeline, calls = _real_admission_case(
        tmp_path / "current", monkeypatch, mode="cross-run", replay=replay)
    assert receipt["final_disposition"] == "nonpass-not-integrated"
    assert timeline == ["before_admission", "after_tamper", "admission_exit_outbox_0"]
    assert len(calls) == 4
