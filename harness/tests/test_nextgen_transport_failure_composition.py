"""Real composition collector regression for separated transport diagnostics."""
from __future__ import annotations

import base64
import json
import re
import stat
from pathlib import Path

import pytest

from sqwidix.nextgen_program_store import read_composition_file
from sqwidix.nextgen_provider_cli import (
    ProviderCliError, _composition, _provider_call_usage, _read_provider_call_receipt,
)
from sqwidix.nextgen_review_models import canonical
from sqwidix.nextgen_store import NextGenStore
from test_nextgen_provider_composition import (
    LoopbackProvider, assert_parent_clean, case_files, invoke, saved_provider_review,
)


def test_reviewer_transport_evidence_is_outside_allocation_enumeration(tmp_path):
    """This exact real caller failed with provider:call_receipt_mismatch on 151."""
    with LoopbackProvider("fallback") as provider:
        case = case_files(tmp_path, provider, fallback=True)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        result = json.loads(out)
        receipt = result["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        assert receipt["provider_call_usage"]["total"] == {
            "limit": 4, "reserved_attempts": 4, "transport_started": 4,
            "transport_completed": 2, "transport_incomplete": 2,
            "blocked_attempts": 2, "exhaustion_count": 2, "remaining_allocation": 0,
        }
        saved = saved_provider_review(case)
        review_result = json.loads(Path(saved.result_path).read_bytes())
        assert review_result["attempts"][0]["reasons"] == [
            "technical:provider_call_limit", "client:provider_call_limit",
        ]
        assert provider.calls == [
            ("mock-primary", "builder"), ("mock-primary", "builder"),
            ("mock-primary", "review"), ("mock-primary", "review"),
        ]
        composition = _composition(str(case["composition"]), str(case["harness"]))
        with NextGenStore(case["state"]) as store:
            assert _provider_call_usage(store, composition) == receipt["provider_call_usage"]
            assert not store.outbox()

    composition_root = case["state"] / "composition"
    receipt_root = composition_root / "inputs" / "gen-attempt-1.json.review.provider-calls"
    allocation_files = sorted(receipt_root.iterdir(), key=lambda path: path.name)
    assert len(allocation_files) == 2
    roles = set()
    for path in allocation_files:
        assert path.is_file()
        role = path.name.partition("-")[0]
        assert role in {"technical", "client"}
        relative = path.relative_to(composition_root)
        raw, _digest, info = read_composition_file(composition_root, relative)
        value = json.loads(raw)
        assert raw == canonical(value)
        allocated = _read_provider_call_receipt(composition_root, relative, role)
        assert allocated == value
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert (allocated["reserved_attempts"], allocated["transport_started"],
                allocated["transport_completed"], allocated["transport_incomplete"]) == (1, 1, 0, 1)
        roles.add(role)
    assert roles == {"technical", "client"}

    evidence_root = receipt_root.with_name(receipt_root.name + ".transport-failures")
    assert evidence_root.parent == receipt_root.parent
    buckets = sorted(evidence_root.iterdir(), key=lambda path: path.name)
    assert len(buckets) == 2
    observed_roles = set()
    for bucket in buckets:
        assert re.fullmatch(r"[0-9a-f]{24}", bucket.name)
        assert stat.S_IMODE(bucket.stat().st_mode) == 0o700
        records = sorted(bucket.iterdir(), key=lambda path: path.name)
        assert [path.name for path in records] == ["attempt-0001.json"]
        path = records[0]
        relative = path.relative_to(composition_root)
        raw, _digest, info = read_composition_file(composition_root, relative)
        value = json.loads(raw)
        assert raw == canonical(value)
        assert len(raw) <= 4096
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert value["format"] == "nextgen.provider-transport-failure.v1"
        assert value["kind"] == "server_error" and value["http_status"] == 500
        assert value["response_field_observed"] is True
        assert value["model_verified"] is False and value["usage_uncertain"] is True
        allocation = value["allocation"]
        assert (allocation["reserved_attempts"], allocation["transport_started"],
                allocation["transport_completed"], allocation["transport_incomplete"]) == (1, 1, 0, 1)
        observed_roles.add(allocation["role"])
    assert observed_roles == {"technical", "client"}

    # A record with valid transport format is still not valid allocation input.
    injected = receipt_root / "provider-transport-failure-0001.json"
    injected.write_bytes(records[0].read_bytes())
    injected.chmod(0o600)
    with NextGenStore(case["state"]) as store:
        with pytest.raises(ProviderCliError, match="^provider:call_receipt_mismatch$"):
            _provider_call_usage(store, composition)
    assert_parent_clean(case)


def test_failed_builder_cleanup_preserves_allocation_and_diagnostic_bytes(tmp_path):
    with LoopbackProvider("auth") as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "nonpass-not-integrated"
        assert receipt["candidate_sha"] == ""
        assert provider.calls == [("mock-primary", "builder")]

    root = case["state"] / "composition"
    result_raw, _digest, _info = read_composition_file(
        root, Path("executor") / "gen-attempt-1" / "results" / "gen-attempt-1.json",
    )
    execution_result = json.loads(result_raw)
    diagnostic = Path(execution_result["diagnostic_path"])
    relative = diagnostic.relative_to(root)
    proof_raw, _digest, _info = read_composition_file(root, relative)
    proof = json.loads(proof_raw)
    assert proof_raw == canonical(proof)
    assert proof["format"] == "nextgen.failed-attempt-evidence.v1"
    files = {entry["path"]: entry for entry in proof["files"]}
    assert "runtime/provider-call-receipt.json" in files
    record_paths = [name for name in files if name.startswith("runtime.transport-failures/")]
    assert len(record_paths) == 1
    assert re.fullmatch(
        r"runtime\.transport-failures/[0-9a-f]{24}/attempt-0001\.json", record_paths[0],
    )

    allocation = json.loads(base64.b64decode(files["runtime/provider-call-receipt.json"]["content_base64"]))
    assert allocation["format"] == "nextgen.provider-call-allocation.v1"
    assert (allocation["reserved_attempts"], allocation["transport_started"],
            allocation["transport_completed"], allocation["transport_incomplete"]) == (1, 1, 0, 1)
    raw = base64.b64decode(files[record_paths[0]]["content_base64"])
    evidence = json.loads(raw)
    assert raw == canonical(evidence)
    assert len(raw) <= 4096
    assert evidence["format"] == "nextgen.provider-transport-failure.v1"
    assert evidence["kind"] == "access_denied" and evidence["http_status"] == 401
    assert evidence["response_field_observed"] is True
    assert evidence["model_verified"] is False and evidence["usage_uncertain"] is False
    assert evidence["allocation"]["role"] == "builder"
    assert_parent_clean(case)
