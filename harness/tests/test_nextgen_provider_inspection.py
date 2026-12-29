"""Offline read-only inspection tests; all providers are loopback fixtures."""
from __future__ import annotations

import copy
import base64
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import io as string_io

import pytest

from sqwidix.model import (
    ModelUnavailable, ProviderCallEntitlement, ProviderCallLimit, validate_provider_call_receipt,
)
from sqwidix.nextgen_policy import NextGenPolicy, PinnedStateDirectory
from sqwidix.nextgen_provider_adapter import provider_grant, provider_intent
import sqwidix.nextgen_provider_cli as provider_cli
from sqwidix.nextgen_provider_cli import _composition, main
from sqwidix.nextgen_transport_failure import MAX_OBSERVED_AT_UNIX_S
from sqwidix.nextgen_program_store import (
    COMPOSITION_VERSION, CandidateProcessEvidence, CandidateRef, ComponentEvidence,
    ComponentObservation, GenerationExecution, GenerationNonpass, GenerationReview,
)
from sqwidix.nextgen_provider_inspection import (
    INSPECTION_FORMAT, RECOVERY_FORMAT, ProviderInspectionError, inspect_provider_state,
    project_recovery_checklist,
)
import sqwidix.nextgen_provider_inspection as provider_inspection
from sqwidix.nextgen_review_artifact import CandidateSnapshot, ReviewArtifact
from sqwidix.nextgen_review_models import Budget, canonical
from sqwidix.review_pipeline import _review_spec_binding
from sqwidix.nextgen_store import NextGenStore
from sqwidix.nextgen_supervisor import ProcessIdentityPort
from sqwidix.nextgen_work import ProcessIdentity, digest_json
from test_nextgen_provider_composition import LoopbackProvider, case_files, invoke
from test_nextgen_provider_runtime import ReadEditProvider, _read_edit_case


LOOPBACK_URL = "http://127.0.0.1:9/v1"
SENSITIVE_CANARY = "raw-private-provider-body-and-stderr-must-not-escape"


def _case(tmp_path: Path):
    provider = SimpleNamespace(url=LOOPBACK_URL, mode="offline-inspection")
    return case_files(tmp_path, provider)


def _planned(case, binding=None):
    composition = _composition(str(case["composition"]), str(case["harness"]))
    binding = case["binding"] if binding is None else binding
    with NextGenStore(case["state"]) as store:
        store.initialize(
            binding,
            NextGenPolicy(provider_grant(composition), max_pending_candidates=1),
            (provider_intent(binding, composition),),
            composition.config_digest,
        )
    return composition


def _snapshot(root: Path):
    if not root.exists():
        return None
    result = []
    for path in sorted([root, *root.rglob("*")]):
        info = path.lstat()
        common = (path.relative_to(root).as_posix(), info.st_mode, info.st_uid, info.st_nlink,
                  info.st_size, info.st_mtime_ns)
        digest = ""
        if stat.S_ISREG(info.st_mode):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        result.append((*common, digest))
    return result


def _forbidden_calls(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("inspection reached a forbidden constructor/provider/secret edge")

    for target in (
        "sqwidix.nextgen_provider_cli.NextGenStore",
        "sqwidix.nextgen_provider_cli.trusted_provider_runner",
        "sqwidix.nextgen_provider_cli._consume_live_ack",
        "sqwidix.nextgen_provider_runtime.read_secret_file",
        "sqwidix.model.resolve_secret_ref",
        "sqwidix.model.urllib.request.urlopen",
        "sqwidix.nextgen_program_store.ProgramGenerationStore",
    ):
        monkeypatch.setattr(target, forbidden)


def _inspect(case, *extra):
    before, stdout, stderr = None, string_io.StringIO(), string_io.StringIO()
    args = ["inspect-once", "--composition", str(case["composition"]),
            "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]), *extra]
    before = main(args, stdout=stdout, stderr=stderr)
    return before, stdout.getvalue(), stderr.getvalue()


def _recovery(case, report, *extra):
    original = copy.deepcopy(report)
    rc, text, error = _inspect(case, *extra)
    assert rc == 0 and error == "", error
    envelope = json.loads(text)
    assert envelope["format"] == RECOVERY_FORMAT
    assert envelope["read_only"] is True and envelope["execution"] == "none"
    assert envelope["owner_decision_required"] is True
    assert envelope["report"] == original == report
    assert envelope["source_report_sha256"] == hashlib.sha256(canonical(original)).hexdigest()
    assert len(canonical(envelope)) <= 40 * 1024
    assert [item["role"] for item in envelope["recovery_checklist"]["checkpoints"]] == [
        "builder", "technical", "client",
    ]
    permission = envelope["recovery_checklist"]["permission"]
    assert permission["metadata_only"] is True and permission["availability"] == "not-evaluated"
    assert permission["live_ack_consumed_by_inspection"] is False
    assert permission["after_reconcile"] == (
        "reissue-specific-permission-required" if permission["specific_reissue_required"] else "none"
    )
    _assert_public_json(case, text)
    assert "INVALID_API_KEY" not in text and "/root" not in text
    return envelope


def _assert_public_json(case, text: str):
    assert str(case["source"]) not in text
    assert str(case["state"]) not in text
    assert LOOPBACK_URL not in text
    assert "offline-test-value" not in text
    assert SENSITIVE_CANARY not in text
    for forbidden in ("key_file", "base_url", "stderr", "error_body", "content_base64"):
        assert forbidden not in text


def _rewrite_builder_failure(case, mutate=None, *, raw: bytes | None = None):
    proof_path = next((case["state"] / "composition" / "executor").glob("gen-*/evidence/gen-*.json"))
    proof = json.loads(proof_path.read_bytes())
    receipt_entry = next(item for item in proof["files"] if item["path"] == "runtime/provider-call-receipt.json")
    receipt = json.loads(base64.b64decode(receipt_entry["content_base64"], validate=True))
    entries = [item for item in proof["files"] if item["path"].startswith("runtime.transport-failures/")]
    assert len(entries) == 1
    entry = entries[0]
    if raw is None:
        record = json.loads(base64.b64decode(entry["content_base64"], validate=True))
        if mutate is not None:
            mutate(record, receipt)
        raw = canonical(record)
    entry.update(
        bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
        content_base64=base64.b64encode(raw).decode("ascii"),
    )
    proof_path.write_bytes(canonical(proof))
    proof_path.chmod(0o600)


def _remove_builder_failures(case):
    proof_path = next((case["state"] / "composition" / "executor").glob("gen-*/evidence/gen-*.json"))
    proof = json.loads(proof_path.read_bytes())
    proof["files"] = [
        item for item in proof["files"] if not item["path"].startswith("runtime.transport-failures/")
    ]
    proof_path.write_bytes(canonical(proof))
    proof_path.chmod(0o600)


def _assert_record_rejected(case):
    before = _snapshot(case["state"])
    rc, out, err = _inspect(case)
    assert rc == 2 and out == ""
    assert json.loads(err)["error"] == "provider:call_receipt_mismatch"
    assert SENSITIVE_CANARY not in err
    _assert_public_json(case, err)
    assert _snapshot(case["state"]) == before


def _completed_target_edit_case(tmp_path: Path):
    original = b"existing target parent\n"
    replacement = b"bounded targeted replacement\n"
    assert (len(original), len(replacement)) == (23, 29)
    tmp_path.chmod(0o700)
    with ReadEditProvider() as provider:
        case = _read_edit_case(provider, tmp_path, content=replacement.decode("ascii"))
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        receipt = json.loads(out)["receipt"]
        assert receipt["final_disposition"] == "detached-reviewed-not-integrated"
        assert receipt["budget"] == {"seconds": 30.0, "steps": 5, "cycles": 1}
        calls = list(provider.calls)
        assert provider.forbidden == []
        case["provider_url"] = provider.url
    assert calls == [
        ("mock-primary", "builder"),
        ("mock-primary", "builder"),
        ("mock-primary", "builder"),
        ("mock-primary", "review"),
        ("mock-primary", "review"),
    ]
    assert (case["source"] / "harness/tests/README").read_bytes() == original
    return case, receipt


def test_planned_only_has_unknown_usage_and_no_mutation(tmp_path, monkeypatch):
    case = _case(tmp_path)
    _planned(case)
    _forbidden_calls(monkeypatch)
    before = _snapshot(case["state"])

    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    assert report["format"] == INSPECTION_FORMAT
    assert report["state_present"] is True and report["read_only"] is True
    assert report["planned_limits"] == {
        "seconds": 30.0, "steps": 4, "cycles": 1,
        "provider_calls_by_role": {"builder": 2, "technical": 1, "client": 1},
    }
    assert report["queued"] is True and report["reaped"] is None
    assert report["task_status"] == "queued" and report["attempt_status"] is None
    assert report["candidate"] == {"present": False, "accepted": False, "pending": False}
    assert report["outbox"]["present"] is False and report["model_verified"] is False
    assert report["usage"]["total"]["receipts_present"] == 0
    for role, limit in (("builder", 2), ("technical", 1), ("client", 1)):
        usage = report["usage"]["roles"][role]
        assert usage["planned_limit"] == limit and usage["receipt_present"] is False
        assert all(usage[name] is None for name in (
            "reserved_attempts", "transport_started", "transport_completed",
            "transport_incomplete", "unknown", "blocked_attempts",
        ))
        assert report["outcome_counts_by_role"][role]["planned"] == 1
        assert usage["failure_observations"] == {"availability": "unavailable", "records": []}
    assert report["usage"]["total"]["reserved_attempts"] is None
    assert report["usage"]["total"]["unknown"] is None
    _assert_public_json(case, out)
    assert _snapshot(case["state"]) == before

    rc_again, out_again, err_again = _inspect(case)
    assert (rc_again, out_again, err_again) == (0, out, "")
    assert _snapshot(case["state"]) == before

    envelope = _recovery(case, report, "--recovery")
    checklist = envelope["recovery_checklist"]
    assert checklist["decision"] == "inspection"
    assert checklist["manual_reconcile_required"] is False
    assert checklist["permission"]["specific_reissue_required"] is False
    assert [item["role_ordinal"] for item in checklist["checkpoints"]] == [0, 1, 2]
    assert all(item["reserved_attempts"] is None and item["outcome"] == "planned"
               and item["failure_records"] == [] for item in checklist["checkpoints"])
    assert _snapshot(case["state"]) == before


def test_complete_accepted_loopback_fixture_is_lineage_verified(tmp_path, monkeypatch):
    with LoopbackProvider() as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        assert json.loads(out)["receipt"]["final_disposition"] == "detached-reviewed-not-integrated"
        assert provider.calls, "acceptance requires actual loopback model responses"
    _forbidden_calls(monkeypatch)
    before = _snapshot(case["state"])

    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    assert report["mode"] == "offline-loopback"
    assert report["model_verified"] is True
    assert report["candidate"] == {"present": True, "accepted": True, "pending": False}
    assert report["outbox"] == {"present": True, "accepted": True, "pending": True, "unknown": False}
    assert report["task_status"] == report["attempt_status"] == "reviewed"
    assert report["reaped"] is True and report["failure"] is None
    assert report["usage"]["total"] == {
        "planned_limit": 4, "receipts_present": 3, "reserved_attempts": 4,
        "transport_started": 4, "transport_completed": 4, "transport_incomplete": 0,
        "blocked_attempts": 0, "unknown": 0,
    }
    assert {role: report["usage"]["roles"][role]["reserved_attempts"]
            for role in ("builder", "technical", "client")} == {"builder": 2, "technical": 1, "client": 1}
    assert all(report["outcome_counts_by_role"][role]["accepted"] == 1
               for role in ("builder", "technical", "client"))
    assert all(report["usage"]["roles"][role]["failure_observations"] == {
        "availability": "not_recorded", "records": [],
    } for role in ("builder", "technical", "client"))
    _assert_public_json(case, out)
    assert _snapshot(case["state"]) == before

    envelope = _recovery(case, report, "--recovery-checklist", "--as-of-unix-s", "110")
    assert envelope["recovery_checklist"]["decision"] == "review"
    assert envelope["report"]["model_verified"] is True
    assert all(item["decision"] == "review" and item["outcome"] == "accepted"
               for item in envelope["recovery_checklist"]["checkpoints"])
    assert _snapshot(case["state"]) == before

    missing = copy.deepcopy(report)
    role = missing["usage"]["roles"]["builder"]
    role["receipt_present"] = False
    role["failure_observations"]["availability"] = "unavailable"
    for name in ("reserved_attempts", "transport_started", "transport_completed",
                 "transport_incomplete", "blocked_attempts", "unknown"):
        role[name] = None
        missing["usage"]["total"][name] = None
    missing["usage"]["total"]["receipts_present"] = 2
    with pytest.raises(ProviderInspectionError, match="recovery_source_invalid"):
        project_recovery_checklist(missing)
    assert _snapshot(case["state"]) == before


def test_completed_target_edit_has_five_clean_transports_and_read_only_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    case, receipt = _completed_target_edit_case(tmp_path)
    original = b"existing target parent\n"
    replacement = b"bounded targeted replacement\n"
    with NextGenStore(case["state"], readonly=True) as store:
        deliveries = store.outbox(pending_only=False)
    assert len(deliveries) == 1
    artifact = ReviewArtifact(Path(deliveries[0].payload["candidate_ref"]["artifact_path"])).validated_read()
    candidate_target = Path(artifact.candidate.candidate_path) / "harness/tests/README"
    assert candidate_target.read_bytes() == replacement
    assert hashlib.sha256(candidate_target.read_bytes()).hexdigest() == hashlib.sha256(replacement).hexdigest()
    assert artifact.candidate.parent_sha == case["head"]
    assert artifact.candidate.candidate_sha == receipt["candidate_sha"]

    _forbidden_calls(monkeypatch)
    state_before = _snapshot(case["state"])
    source_before = _snapshot(case["source"])
    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    assert report["format"] == INSPECTION_FORMAT
    assert report["mode"] == "offline-loopback"
    assert report["read_only"] is True and report["state_present"] is True
    assert report["planned_limits"] == {
        "seconds": 30.0, "steps": 5, "cycles": 1,
        "provider_calls_by_role": {"builder": 3, "technical": 1, "client": 1},
    }
    assert report["task_status"] == report["attempt_status"] == "reviewed"
    assert report["queued"] is False and report["reaped"] is True
    assert report["candidate"] == {"present": True, "accepted": True, "pending": False}
    assert report["outbox"] == {"present": True, "accepted": True, "pending": True, "unknown": False}
    # This is acceptance of the sealed offline mock fixture, not live model health.
    assert report["model_verified"] is True and report["failure"] is None
    assert report["usage"]["total"] == {
        "planned_limit": 5, "receipts_present": 3, "reserved_attempts": 5,
        "transport_started": 5, "transport_completed": 5, "transport_incomplete": 0,
        "unknown": 0, "blocked_attempts": 0,
    }
    for role, count in (("builder", 3), ("technical", 1), ("client", 1)):
        assert report["usage"]["roles"][role] == {
            "planned_limit": count, "receipt_present": True, "reserved_attempts": count,
            "transport_started": count, "transport_completed": count, "transport_incomplete": 0,
            "unknown": 0, "blocked_attempts": 0,
            "failure_observations": {"availability": "not_recorded", "records": []},
        }
        assert report["outcome_counts_by_role"][role] == {
            "planned": 0, "reserved": 0, "candidate_pending": 0,
            "accepted": 1, "nonpass": 0, "unknown": 0,
        }
    _assert_public_json(case, out)
    assert _snapshot(case["state"]) == state_before
    assert _snapshot(case["source"]) == source_before

    assert _inspect(case) == (0, out, "")
    envelope = _recovery(case, report, "--recovery")
    checklist = envelope["recovery_checklist"]
    assert checklist["decision"] == "review" and checklist["manual_reconcile_required"] is False
    assert [item["reserved_attempts"] for item in checklist["checkpoints"]] == [3, 1, 1]
    assert all(item["decision"] == "review" and item["outcome"] == "accepted"
               for item in checklist["checkpoints"])
    assert (case["source"] / "harness/tests/README").read_bytes() == original
    assert _snapshot(case["state"]) == state_before
    assert _snapshot(case["source"]) == source_before


def test_completed_legacy_and_target_edit_states_cannot_cross_modes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    target_case, _target_receipt = _completed_target_edit_case(tmp_path)
    original = b"existing target parent\n"
    replacement = b"bounded targeted replacement\n"
    legacy_body = copy.deepcopy(target_case["body"])
    assert legacy_body.pop("target_edit")["format"] == "nextgen.provider-target-edit.v1"
    legacy_body["target"] = "harness/tests/nextgen_provider_live_example.txt"
    assert not (target_case["source"] / legacy_body["target"]).exists()
    legacy_composition = tmp_path / "legacy-composition.json"
    legacy_composition.write_bytes(canonical(legacy_body))
    legacy_composition.chmod(0o600)

    with LoopbackProvider() as provider:
        provider.target_content = replacement.decode("ascii")
        harness_text = target_case["harness"].read_text()
        assert target_case["provider_url"] in harness_text
        legacy_harness = tmp_path / "legacy-harness.toml"
        legacy_harness.write_text(harness_text.replace(target_case["provider_url"], provider.url))
        legacy_harness.chmod(0o600)
        legacy_case = {
            **target_case,
            "composition": legacy_composition,
            "harness": legacy_harness,
            "state": tmp_path / "legacy-state",
            "body": legacy_body,
            "provider_url": provider.url,
        }
        rc, out, err, _args = invoke(legacy_case, "run-offline")
        assert rc == 0, err
        legacy_receipt = json.loads(out)["receipt"]
        assert legacy_receipt["final_disposition"] == "detached-reviewed-not-integrated"
        assert legacy_receipt["budget"] == {"seconds": 30.0, "steps": 4, "cycles": 1}
        assert provider.calls == [
            ("mock-primary", "builder"), ("mock-primary", "builder"),
            ("mock-primary", "review"), ("mock-primary", "review"),
        ]
        assert provider.forbidden == []

    _forbidden_calls(monkeypatch)
    before = _snapshot(tmp_path)
    rc, out, err = _inspect(legacy_case)
    assert rc == 0, err
    legacy_control = json.loads(out)
    assert legacy_control["planned_limits"]["provider_calls_by_role"] == {
        "builder": 2, "technical": 1, "client": 1,
    }
    assert legacy_control["usage"]["total"]["transport_completed"] == 4
    assert legacy_control["model_verified"] is True

    # Both accepted runs use the same clean source and real receipts for their declared target.
    # Neither configuration may adopt the other mode's state and call allocation lineage.
    for configured, evidence in ((target_case, legacy_case), (legacy_case, target_case)):
        crossed = {**configured, "state": evidence["state"]}
        rc, out, err = _inspect(crossed)
        assert rc == 2 and out == ""
        assert json.loads(err)["error"] == "provider:state_lineage"
        _assert_public_json(configured, err)
        _assert_public_json(evidence, err)
        assert _snapshot(tmp_path) == before
        assert (target_case["source"] / "harness/tests/README").read_bytes() == original


def test_failed_builder_receipt_is_decoded_without_echo_or_inferred_retry(tmp_path, monkeypatch):
    with LoopbackProvider("auth") as provider:
        case = case_files(tmp_path, provider)
        rc, out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        assert json.loads(out)["receipt"]["final_disposition"] == "nonpass-not-integrated"
        assert provider.calls, "failed transport fixture must really start once"
    _forbidden_calls(monkeypatch)
    before = _snapshot(case["state"])
    synthetic = ModelUnavailable(
        usage_uncertain=True, status=503, kind="server_error", retry_after_s=17.0,
        reason=SENSITIVE_CANARY,
    )
    assert "Retry-After 17s" in str(synthetic)

    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    builder = report["usage"]["roles"]["builder"]
    assert builder["receipt_present"] is True
    assert (builder["reserved_attempts"], builder["transport_started"],
            builder["transport_completed"]) == (1, 1, 0)
    assert builder["transport_incomplete"] == builder["unknown"] == 1
    assert report["usage"]["total"]["transport_incomplete"] is None
    assert report["usage"]["total"]["unknown"] is None
    assert report["model_verified"] is False
    assert report["candidate"] == {"present": False, "accepted": False, "pending": False}
    assert report["outbox"]["present"] is False
    assert report["outcome_counts_by_role"]["builder"]["unknown"] == 1
    assert report["failure"]["kind"] == "unknown"
    assert report["failure"]["retry_after_s"] is None
    assert report["failure"]["code"] not in {"server_error", "rate_limited", "503"}
    assert builder["failure_observations"] == {
        "availability": "observed",
        "records": [{
            "attempt_ordinal": 1, "kind": "access_denied", "http_status": 401,
            "retry_after_seconds": None, "usage_uncertain": False,
            "response_field_observed": True,
        }],
    }
    for role in ("technical", "client"):
        assert report["usage"]["roles"][role]["failure_observations"] == {
            "availability": "unavailable", "records": [],
        }
    # Generic failed-executor evidence cannot recover this synthetic exception.
    text = json.dumps(report, sort_keys=True)
    assert "Retry-After" not in text and "17.0" not in text and "503" not in text
    _assert_public_json(case, out)
    assert "invalid_api_key" not in out and str(synthetic) not in out
    assert _snapshot(case["state"]) == before

    envelope = _recovery(case, report, "--recovery")
    checklist = envelope["recovery_checklist"]
    assert checklist["decision"] == "manual-reconcile"
    assert checklist["manual_reconcile_required"] is True
    assert checklist["checkpoints"][0]["decision"] == "manual-reconcile"
    assert checklist["permission"]["specific_reissue_required"] is False
    observation = checklist["checkpoints"][0]["failure_records"][0]
    assert observation["retry_eligibility"] == "configuration_refusal_no_retry"
    assert observation["http_status"] == 401 and observation["usage_uncertain"] is False
    assert observation["timing_status"] == "retry-hint-unavailable"
    assert observation["not_before_unix_s"] is None and observation["elapsed"] is None
    assert _snapshot(case["state"]) == before


def test_unknown_nonpass_remains_unknown_and_incomplete_usage_reconciles(tmp_path, monkeypatch):
    with LoopbackProvider("review-auth") as provider:
        case = case_files(tmp_path, provider)
        rc, _out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
    _forbidden_calls(monkeypatch)
    before = _snapshot(case["state"])
    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    assert any(counts["nonpass"] == 1 for counts in report["outcome_counts_by_role"].values())
    assert report["failure"]["code"] == "unknown"
    assert any(view["receipt_present"] and view["transport_incomplete"] > 0
               for view in report["usage"]["roles"].values())
    envelope = _recovery(case, report, "--recovery")
    assert envelope["recovery_checklist"]["decision"] == "manual-reconcile"
    assert envelope["recovery_checklist"]["manual_reconcile_required"] is True
    assert envelope["owner_decision_required"] is True
    assert envelope["execution"] == "none"
    assert envelope["report"]["model_verified"] is False
    for item in envelope["recovery_checklist"]["checkpoints"]:
        if item["outcome"] != "nonpass":
            continue
        role = item["role"]
        incomplete = report["usage"]["roles"][role]["transport_incomplete"]
        assert item["decision"] == ("manual-reconcile" if incomplete else "unknown-not-ready")

    # Exercise the explicit typed stable reason without interpreting the real
    # legacy unknown reason as either a provider status or a rejection detail.
    deterministic = copy.deepcopy(report)
    deterministic["failure"] = {"kind": "unknown", "code": "review.rejected", "retry_after_s": None}
    projected = project_recovery_checklist(deterministic)
    # Deterministic nonpass does not erase the same real incomplete usage.
    assert projected["recovery_checklist"]["decision"] == "manual-reconcile"
    assert projected["recovery_checklist"]["manual_reconcile_required"] is True
    assert projected["execution"] == "none" and projected["owner_decision_required"] is True
    assert projected["report"]["model_verified"] is False
    assert _snapshot(case["state"]) == before


def _failed_builder_case(tmp_path: Path):
    with LoopbackProvider("auth") as provider:
        case = case_files(tmp_path, provider)
        rc, _out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        assert provider.calls
    return case


def _orphaned_builder_case(tmp_path: Path, *, observation_requests=("gen-attempt-1",),
                           generation_mismatch=False, correlation="generation:attempt-1"):
    """Sealed-timeout-derived orphan: no execution/review/non-pass is ever appended."""
    case = _case(tmp_path)
    composition = _planned(case)
    with NextGenStore(case["state"], pid_alive=lambda identity: True) as store:
        run = store.acquire_run("run-orphaned-sealed-observation", ProcessIdentityPort().current())
        claim = store.claim(run)
        assert claim is not None and claim.lease.attempt_id == "attempt-1"
        lease = claim.lease
        store.prepare_execution(lease, {claim.task.intent.evidence_paths[0]: None})
        generation_id = digest_json({
            "run_id": lease.run_id, "run_epoch": lease.run_epoch, "attempt_id": lease.attempt_id,
            "lease_epoch": lease.epoch, "task_id": lease.task_id,
            "intent_digest": claim.task.intent.intent_digest,
            "parent_base_sha": claim.task.intent.parent_base_sha,
        })
        for index, request_id in enumerate(observation_requests):
            identity = ProcessIdentity(999999 - index, str(index + 1))
            observed_generation = digest_json({"foreign": generation_id}) \
                if generation_mismatch and index == 0 else generation_id
            observation = ComponentObservation(
                COMPOSITION_VERSION, observed_generation, "builder", request_id, correlation,
                identity, identity.pid,
                hashlib.sha256(canonical(["fixture-builder", request_id, index])).hexdigest(),
                float(index + 1), float(index + 1),
            )
            store.record_component_process(
                lease, identity, component="builder", correlation_id=correlation,
            )
            store.program().append(lease, "process", observation)
        assert [item["kind"] for item in store.program().records(lease)] == [
            "process" for _item in observation_requests
        ]

    request = "gen-attempt-1"
    attempt_root = case["state"] / "composition" / "executor" / request
    results = attempt_root / "results"
    evidence = attempt_root / "evidence"
    for directory in (attempt_root.parent, attempt_root, results, evidence):
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
    result_path = results / (request + ".json")
    evidence_path = evidence / (request + ".json")
    # Safe typed values and exact receipt bytes derive from the observed timeout.
    # Only these two absolute result references are canonically fixture-rerooted.
    result = {
        "format": "nextgen.execution-result.v1", "request_id": request,
        "status": "inconclusive", "reason": "builder_timeout",
        "budget": {
            "allocated_seconds": 29.588402077089995, "remaining_seconds": 0.0,
            "allocated_cycles": 1, "remaining_cycles": 1,
            "steps_reported": 0, "remaining_steps": 4, "stop_reason": "builder_timeout",
        },
        "artifact_path": "", "candidate_sha": "", "builder_provider_identity": "",
        "builder_model_identity": "", "diagnostic_path": str(evidence_path),
        "execution_result_path": str(result_path),
    }
    result_path.write_bytes(canonical(result))
    result_path.chmod(0o600)
    receipt = validate_provider_call_receipt({
        "format": "nextgen.provider-call-allocation.v1", "role": "builder", "limit": 2,
        "scope": "process-local", "reserved_attempts": 2, "transport_started": 2,
        "transport_completed": 1, "transport_incomplete": 1, "blocked_attempts": 0,
        "exhaustion_count": 0, "remaining_allocation": 0,
    }, expected_role="builder")
    raw_receipt = canonical(receipt)
    # These are the actual safe sealed receipt facts: two transport starts are not
    # duplicate ComponentObservations and do not imply a finished model artifact.
    assert len(raw_receipt) == 259
    assert hashlib.sha256(raw_receipt).hexdigest() == \
        "b96fc82785f509a0464680bb488f438feb13f73e00cedaf5cd8ac7452eb62bae"
    proof = {
        "format": "nextgen.failed-attempt-evidence.v1", "request_id": request,
        "execution_state": "terminated", "candidate_retained": False,
        "files": [{
            "path": "runtime/provider-call-receipt.json", "bytes": len(raw_receipt),
            "sha256": hashlib.sha256(raw_receipt).hexdigest(),
            "content_base64": base64.b64encode(raw_receipt).decode("ascii"),
        }],
    }
    evidence_path.write_bytes(canonical(proof))
    evidence_path.chmod(0o600)
    assert composition.seconds == 30.0
    return case, result_path, evidence_path


def _assert_orphan_unknown(case):
    before = _snapshot(case["state"])
    rc, out, err = _inspect(case)
    assert rc == 0 and err == ""
    report = json.loads(out)
    builder = report["usage"]["roles"]["builder"]
    assert builder["receipt_present"] is False
    assert report["usage"]["total"]["receipts_present"] == 0
    assert builder["transport_incomplete"] is None
    assert report["usage"]["total"]["transport_incomplete"] is None
    assert report["model_verified"] is False and report["reaped"] is not True
    assert _snapshot(case["state"]) == before
    return report


def _assert_orphan_rejected(case, expected_error=None):
    before = _snapshot(case["state"])
    rc, out, err = _inspect(case)
    assert rc == 2 and out == ""
    error = json.loads(err)["error"]
    assert error.startswith("provider:")
    if expected_error is not None:
        assert error == expected_error
    _assert_public_json(case, err)
    assert _snapshot(case["state"]) == before


def test_orphaned_observed_timeout_projects_sealed_receipt_without_success(tmp_path):
    case, result_path, evidence_path = _orphaned_builder_case(tmp_path)
    before = _snapshot(case["state"])
    source = Path(provider_inspection.__file__)
    source_before = hashlib.sha256(source.read_bytes()).hexdigest()
    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    builder = report["usage"]["roles"]["builder"]
    assert builder == {
        "planned_limit": 2, "receipt_present": True, "reserved_attempts": 2,
        "transport_started": 2, "transport_completed": 1, "transport_incomplete": 1,
        "unknown": 1, "blocked_attempts": 0,
        "failure_observations": {"availability": "not_recorded", "records": []},
    }
    assert report["usage"]["total"] == {
        "planned_limit": 4, "receipts_present": 1, "reserved_attempts": None,
        "transport_started": None, "transport_completed": None, "transport_incomplete": None,
        "unknown": None, "blocked_attempts": None,
    }
    assert report["outcome_counts_by_role"]["builder"]["unknown"] == 1
    assert report["model_verified"] is False and report["reaped"] is False
    assert report["candidate"] == {"present": False, "accepted": False, "pending": False}
    assert report["outbox"] == {"present": False, "accepted": False, "pending": False, "unknown": False}
    assert report["task_status"] == "running" and report["attempt_status"] == "implementing"
    assert result_path.is_file() and evidence_path.is_file()
    _assert_public_json(case, out)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_before
    assert _snapshot(case["state"]) == before

    envelope = _recovery(case, report, "--recovery")
    assert envelope["recovery_checklist"]["decision"] == "manual-reconcile"
    assert envelope["recovery_checklist"]["manual_reconcile_required"] is True
    assert envelope["recovery_checklist"]["checkpoints"][0]["transport_incomplete"] == 1
    assert envelope["recovery_checklist"]["checkpoints"][0]["decision"] == "manual-reconcile"
    assert _snapshot(case["state"]) == before


@pytest.mark.parametrize("kwargs", [
    {"observation_requests": ()},
    {"observation_requests": ("gen-foreign",)},
    {"observation_requests": ("gen-attempt-1", "gen-attempt-1")},
    {"observation_requests": ("gen-attempt-1", "gen-foreign")},
    {"generation_mismatch": True},
    {"correlation": "foreign-correlation"},
], ids=["unscoped-orphan", "request-mismatch", "duplicate", "ambiguous", "generation", "correlation"])
def test_orphaned_receipt_requires_exactly_one_scoped_builder_observation(tmp_path, kwargs):
    case, _result_path, _evidence_path = _orphaned_builder_case(tmp_path, **kwargs)
    report = _assert_orphan_unknown(case)
    assert report["candidate"]["present"] is False and report["outbox"]["present"] is False


@pytest.mark.parametrize(("field", "value"), [
    ("request_id", "gen-foreign"),
    ("format", "nextgen.untrusted-result.v1"),
    ("reason", ""),
    ("reason", None),
    ("status", "candidate_ready"),
    ("status", "accepted"),
    ("status", True),
    ("candidate_sha", "a" * 40),
    ("artifact_path", "/foreign/candidate"),
    ("builder_provider_identity", "foreign-provider"),
    ("builder_model_identity", "foreign-model"),
    ("execution_result_path", "relative/result.json"),
    ("execution_result_path", "/foreign/result.json"),
    ("diagnostic_path", "../evidence/gen-attempt-1.json"),
    ("diagnostic_path", "/foreign/evidence.json"),
])
def test_orphaned_receipt_rejects_noncanonical_success_and_path_claims(tmp_path, field, value):
    case, result_path, _evidence_path = _orphaned_builder_case(tmp_path)
    result = json.loads(result_path.read_bytes())
    result[field] = value
    result_path.write_bytes(canonical(result))
    result_path.chmod(0o600)
    _assert_orphan_rejected(case)


@pytest.mark.parametrize("field", [
    "candidate_sha", "artifact_path", "builder_provider_identity", "builder_model_identity",
])
@pytest.mark.parametrize("value", [None, False, 0, [], {}, " "],
                         ids=["null", "false", "zero", "empty-list", "empty-dict", "whitespace"])
def test_orphaned_receipt_requires_literal_empty_admission_strings(tmp_path, field, value):
    case, result_path, _evidence_path = _orphaned_builder_case(tmp_path)
    result = json.loads(result_path.read_bytes())
    result[field] = value
    result_path.write_bytes(canonical(result))
    result_path.chmod(0o600)
    _assert_orphan_rejected(case, "provider:composition_lineage")


def test_orphaned_receipt_rejects_missing_admission_field(tmp_path):
    case, result_path, _evidence_path = _orphaned_builder_case(tmp_path)
    result = json.loads(result_path.read_bytes())
    result.pop("candidate_sha")
    result_path.write_bytes(canonical(result))
    result_path.chmod(0o600)
    _assert_orphan_rejected(case, "provider:composition_lineage")


def test_orphaned_receipt_rejects_malformed_and_noncanonical_result(tmp_path):
    for index, raw in enumerate((b'{"format":', b'{}', b'{"format":"nextgen.execution-result.v1",}')):
        nested = tmp_path / str(index)
        nested.mkdir(mode=0o700)
        case, result_path, _evidence_path = _orphaned_builder_case(nested)
        result_path.write_bytes(raw)
        result_path.chmod(0o600)
        _assert_orphan_rejected(case)


def test_orphaned_receipt_rejects_surviving_unconfirmed_attempt_diagnostic(tmp_path):
    case, result_path, _evidence_path = _orphaned_builder_case(tmp_path)
    result = json.loads(result_path.read_bytes())
    result["diagnostic_path"] = str(result_path.parents[1])
    result_path.write_bytes(canonical(result))
    result_path.chmod(0o600)
    _assert_orphan_unknown(case)


@pytest.mark.parametrize("field", ["execution_result_path", "diagnostic_path"])
def test_orphaned_receipt_rejects_noncanonical_dotdot_alias(tmp_path, field):
    case, result_path, evidence_path = _orphaned_builder_case(tmp_path)
    result = json.loads(result_path.read_bytes())
    canonical_path = result_path if field == "execution_result_path" else evidence_path
    alias = canonical_path.parent / ".." / canonical_path.parent.name / canonical_path.name
    assert str(alias) != str(canonical_path)
    result[field] = str(alias)
    result_path.write_bytes(canonical(result))
    result_path.chmod(0o600)
    _assert_orphan_rejected(case)


@pytest.mark.parametrize("target", ["result", "evidence"])
def test_orphaned_receipt_missing_expected_file_fails_closed(tmp_path, target):
    case, result_path, evidence_path = _orphaned_builder_case(tmp_path)
    (result_path if target == "result" else evidence_path).unlink()
    _assert_orphan_rejected(case)


def test_orphaned_receipt_rejects_noncanonical_envelope_and_bad_digest(tmp_path):
    for change in ("noncanonical", "digest", "base64", "duplicate", "malformed"):
        nested = tmp_path / change
        nested.mkdir(mode=0o700)
        case, _result_path, evidence_path = _orphaned_builder_case(nested)
        proof = json.loads(evidence_path.read_bytes())
        if change == "noncanonical":
            raw = json.dumps(proof).encode()
        elif change == "malformed":
            raw = b'{"files":'
        else:
            entry = proof["files"][0]
            if change == "digest":
                entry["sha256"] = "0" * 64
            elif change == "base64":
                entry["content_base64"] = "%%%"
            elif change == "duplicate":
                proof["files"].append(copy.deepcopy(entry))
            raw = canonical(proof)
        evidence_path.write_bytes(raw)
        evidence_path.chmod(0o600)
        _assert_orphan_rejected(case)


def test_orphaned_receipt_missing_receipt_remains_unknown(tmp_path):
    case, _result_path, evidence_path = _orphaned_builder_case(tmp_path)
    proof = json.loads(evidence_path.read_bytes())
    proof["files"] = []
    evidence_path.write_bytes(canonical(proof))
    evidence_path.chmod(0o600)
    _assert_orphan_unknown(case)


@pytest.mark.parametrize("target", ["result", "evidence"])
def test_orphaned_receipt_rejects_symlink_alias_without_following_it(tmp_path, target):
    case, result_path, evidence_path = _orphaned_builder_case(tmp_path)
    regular = result_path if target == "result" else evidence_path
    external = tmp_path / ("external-" + target + ".json")
    external.write_bytes(regular.read_bytes())
    external.chmod(0o600)
    regular.unlink()
    regular.symlink_to(external)
    _assert_orphan_rejected(case)
    assert external.is_file() and not external.is_symlink()


def test_sealed_typed_503_retry_and_response_metadata_are_projected_not_health(tmp_path, monkeypatch):
    case = _failed_builder_case(tmp_path)

    def server_failure(record, _receipt):
        record.update(
            kind="server_error", http_status=503, retry_after_seconds=10.0,
            usage_uncertain=True, response_field_observed=True,
            retry_eligibility="owner_reconcile_and_new_ack_required", retry_after_hint_only=True,
            observed_at_unix_s=100,
        )

    _rewrite_builder_failure(case, server_failure)
    before = _snapshot(case["state"])
    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    observed = report["usage"]["roles"]["builder"]["failure_observations"]
    assert observed == {
        "availability": "observed",
        "records": [{
            "attempt_ordinal": 1, "kind": "server_error", "http_status": 503,
            "retry_after_seconds": 10.0, "usage_uncertain": True,
            "response_field_observed": True,
        }],
    }
    assert report["model_verified"] is False and report["failure"]["retry_after_s"] is None
    assert "healthy" not in out and "provider_health" not in out
    _assert_public_json(case, out)
    assert _snapshot(case["state"]) == before

    _forbidden_calls(monkeypatch)
    for operator_clock, elapsed, timing in (
        (None, None, "operator-clock-unavailable"),
        (99, None, "operator-clock-before-observation"),
        (106, False, "available"), (109, False, "available"), (110, True, "available"),
    ):
        args = ["--recovery"] if operator_clock is None else [
            "--recovery", "--as-of-unix-s", str(operator_clock),
        ]
        envelope = _recovery(case, report, *args)
        checklist = envelope["recovery_checklist"]
        assert checklist["decision"] == "manual-reconcile"
        assert checklist["manual_reconcile_required"] is True
        assert checklist["permission"]["specific_reissue_required"] is True
        assert checklist["permission"]["after_reconcile"] == "reissue-specific-permission-required"
        record = checklist["checkpoints"][0]["failure_records"][0]
        assert record == {
            "attempt_ordinal": 1, "kind": "server_error", "http_status": 503,
            "usage_uncertain": True, "response_field_observed": True,
            "retry_after_seconds": 10.0, "retry_after_hint_only": True,
            "retry_eligibility": "owner_reconcile_and_new_ack_required",
            "observed_at_unix_s": 100,
            "not_before_unix_s": 110 if timing == "available" else None,
            "timing_status": timing, "elapsed": elapsed,
        }
        assert _snapshot(case["state"]) == before

    assert set(report["usage"]["roles"]["builder"]["failure_observations"]["records"][0]) == {
        "attempt_ordinal", "kind", "http_status", "retry_after_seconds",
        "usage_uncertain", "response_field_observed",
    }
    relative_only = project_recovery_checklist(report)
    relative_record = relative_only["recovery_checklist"]["checkpoints"][0]["failure_records"][0]
    assert relative_record["observed_at_unix_s"] is None
    assert relative_record["retry_after_hint_only"] is None
    assert relative_record["retry_eligibility"] == "unavailable"
    assert relative_record["not_before_unix_s"] is None and relative_record["elapsed"] is None
    assert relative_only["recovery_checklist"]["manual_reconcile_required"] is True
    assert _snapshot(case["state"]) == before


@pytest.mark.parametrize("response", [False, None], ids=["pre-response", "unknown-response"])
def test_sealed_incomplete_usage_and_response_unknown_remain_distinct(tmp_path, response):
    case = _failed_builder_case(tmp_path)

    def before_response(record, _receipt):
        record.update(
            kind="connection_refused", http_status=None, retry_after_seconds=None,
            usage_uncertain=True, response_field_observed=response,
            retry_eligibility="owner_reconcile_and_new_ack_required", retry_after_hint_only=False,
        )

    _rewrite_builder_failure(case, before_response)
    rc, out, err = _inspect(case)
    assert rc == 0, err
    record = json.loads(out)["usage"]["roles"]["builder"]["failure_observations"]["records"][0]
    assert record["http_status"] is None and record["retry_after_seconds"] is None
    assert record["usage_uncertain"] is True
    assert record["response_field_observed"] is response
    assert record["attempt_ordinal"] == 1
    _assert_public_json(case, out)

    envelope = _recovery(case, json.loads(out), "--recovery", "--as-of-unix-s", "1000")
    record = envelope["recovery_checklist"]["checkpoints"][0]["failure_records"][0]
    assert record["http_status"] is None and record["retry_after_seconds"] is None
    assert record["response_field_observed"] is response
    assert record["not_before_unix_s"] is None and record["elapsed"] is None
    assert record["timing_status"] == "retry-hint-unavailable"
    assert envelope["recovery_checklist"]["decision"] == "manual-reconcile"


def test_legacy_sealed_attempt_without_sidecar_is_not_zero_calls_or_receipts(tmp_path):
    case = _failed_builder_case(tmp_path)
    _remove_builder_failures(case)
    before = _snapshot(case["state"])
    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    builder = report["usage"]["roles"]["builder"]
    assert builder["receipt_present"] is True
    assert (builder["reserved_attempts"], builder["transport_started"]) == (1, 1)
    assert builder["transport_incomplete"] == 1
    assert builder["failure_observations"] == {"availability": "not_recorded", "records": []}
    assert report["model_verified"] is False and report["candidate"]["present"] is False
    assert _snapshot(case["state"]) == before

    envelope = _recovery(case, report, "--recovery")
    assert envelope["recovery_checklist"]["decision"] == "manual-reconcile"
    assert envelope["recovery_checklist"]["manual_reconcile_required"] is True
    assert envelope["recovery_checklist"]["checkpoints"][0]["decision"] == "manual-reconcile"
    assert envelope["recovery_checklist"]["permission"]["specific_reissue_required"] is False
    assert envelope["recovery_checklist"]["checkpoints"][0]["failure_records"] == []
    assert envelope["recovery_checklist"]["checkpoints"][0]["transport_incomplete"] == 1
    assert _snapshot(case["state"]) == before


def test_malformed_record_json_fails_typed_without_raw_canary_or_mutation(tmp_path):
    case = _failed_builder_case(tmp_path)
    _rewrite_builder_failure(case, raw=b'{"error_body":"' + SENSITIVE_CANARY.encode() + b'"')
    _assert_record_rejected(case)


@pytest.mark.parametrize(("field", "value"), [
    ("format", SENSITIVE_CANARY),
    ("kind", SENSITIVE_CANARY),
    ("http_status", True),
    ("http_status", 600),
    ("retry_after_seconds", 2**2000),
    ("retry_after_seconds", True),
    ("usage_uncertain", 1),
    ("response_field_observed", "unknown-is-not-null"),
    ("observed_at_unix_s", True),
    ("model_verified", True),
    ("attempt_ordinal", True),
])
def test_invalid_record_scalar_types_fail_closed_without_coercion(tmp_path, field, value):
    case = _failed_builder_case(tmp_path)

    def invalidate(record, _receipt):
        record[field] = value

    _rewrite_builder_failure(case, invalidate)
    _assert_record_rejected(case)


def test_unlisted_and_missing_record_fields_are_never_normalized_to_unknown(tmp_path):
    for change in ("extra", "missing"):
        nested = tmp_path / change
        nested.mkdir(mode=0o700)
        case = _failed_builder_case(nested)

        def invalidate(record, _receipt):
            if change == "extra":
                record["error_body"] = SENSITIVE_CANARY
            else:
                record.pop("response_field_observed")

        _rewrite_builder_failure(case, invalidate)
        _assert_record_rejected(case)


@pytest.mark.parametrize("role", ["technical", "Builder"])
def test_record_role_and_cross_receipt_snapshots_fail_closed(tmp_path, role):
    case = _failed_builder_case(tmp_path)

    def foreign_role(record, _receipt):
        record["allocation"]["role"] = role

    _rewrite_builder_failure(case, foreign_role)
    _assert_record_rejected(case)


def test_record_from_a_later_allocation_snapshot_is_not_accepted_as_prefix(tmp_path):
    case = _failed_builder_case(tmp_path)

    def later_snapshot(record, _receipt):
        record["allocation"].update(
            reserved_attempts=2, transport_started=2, transport_completed=0,
            transport_incomplete=2, remaining_allocation=0,
        )

    _rewrite_builder_failure(case, later_snapshot)
    _assert_record_rejected(case)


def test_sealed_duplicate_and_case_mismatched_paths_are_lineage_conflicts(tmp_path):
    for collision in (True, False):
        nested = tmp_path / ("duplicate" if collision else "case")
        nested.mkdir(mode=0o700)
        case = _failed_builder_case(nested)
        proof_path = next((case["state"] / "composition" / "executor").glob("gen-*/evidence/gen-*.json"))
        proof = json.loads(proof_path.read_bytes())
        entry = next(item for item in proof["files"] if item["path"].startswith("runtime.transport-failures/"))
        if collision:
            proof["files"].append(json.loads(canonical(entry)))
        else:
            directory, filename = entry["path"].rsplit("/", 1)
            bucket = directory.rsplit("/", 1)[1]
            entry["path"] = directory.rsplit("/", 1)[0] + "/" + "A" + bucket[1:] + "/" + filename
        proof_path.write_bytes(canonical(proof))
        proof_path.chmod(0o600)
        _assert_record_rejected(case)


def test_reviewers_use_typed_lineage_not_reverse_filename_order(tmp_path, monkeypatch):
    with LoopbackProvider("fallback") as provider:
        case = case_files(tmp_path, provider, fallback=True)
        rc, _out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        assert provider.calls
    review_root = case["state"] / "composition" / "inputs" / "gen-attempt-1.json.review.provider-calls"
    original_iterdir = Path.iterdir

    def reversed_review_entries(path):
        if path == review_root:
            return iter(sorted(original_iterdir(path), key=lambda item: item.name, reverse=True))
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", reversed_review_entries)
    _forbidden_calls(monkeypatch)
    before = _snapshot(case["state"])
    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    for role in ("technical", "client"):
        usage = report["usage"]["roles"][role]
        assert usage["failure_observations"] == {
            "availability": "observed",
            "records": [{
                "attempt_ordinal": 1, "kind": "server_error", "http_status": 500,
                "retry_after_seconds": None, "usage_uncertain": True,
                "response_field_observed": True,
            }],
        }
    assert report["model_verified"] is False
    _assert_public_json(case, out)
    assert _snapshot(case["state"]) == before

    envelope = _recovery(case, report, "--recovery")
    checkpoints = envelope["recovery_checklist"]["checkpoints"]
    assert [(item["role"], item["failure_records"][0]["http_status"])
            for item in checkpoints[1:]] == [("technical", 500), ("client", 500)]
    assert checkpoints[0]["outcome"] == "candidate_pending"
    assert all(item["decision"] == "manual-reconcile" for item in checkpoints[1:])
    assert _snapshot(case["state"]) == before


def test_transport_completion_without_candidate_is_not_model_verified(tmp_path):
    with LoopbackProvider("auth") as provider:
        case = case_files(tmp_path, provider)
        rc, _out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
    proof_path = next((case["state"] / "composition" / "executor").glob("gen-*/evidence/gen-*.json"))
    proof = json.loads(proof_path.read_bytes())
    entry = next(item for item in proof["files"] if item["path"] == "runtime/provider-call-receipt.json")
    receipt = json.loads(base64.b64decode(entry["content_base64"], validate=True))
    receipt.update(transport_completed=1, transport_incomplete=0)
    raw = canonical(receipt)
    entry.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                 content_base64=base64.b64encode(raw).decode("ascii"))
    # Keep the counter fixture coherent: a receipt with no incomplete attempt
    # cannot retain a failed-attempt record for the same allocation.
    proof["files"] = [
        item for item in proof["files"] if not item["path"].startswith("runtime.transport-failures/")
    ]
    proof_path.write_bytes(canonical(proof))
    proof_path.chmod(0o600)
    before = _snapshot(case["state"])

    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    assert report["usage"]["roles"]["builder"]["transport_completed"] == 1
    assert report["usage"]["roles"]["builder"]["transport_incomplete"] == 0
    assert report["model_verified"] is False
    assert report["candidate"]["present"] is False
    assert report["outbox"]["accepted"] is False
    assert _snapshot(case["state"]) == before

    envelope = _recovery(case, report, "--recovery")
    assert envelope["report"]["model_verified"] is False
    assert envelope["recovery_checklist"]["decision"] == "unknown-not-ready"
    assert envelope["recovery_checklist"]["checkpoints"][0]["transport_completed"] == 1
    assert _snapshot(case["state"]) == before


def test_live_configuration_needs_no_ack_or_credentials_for_inspection(tmp_path, monkeypatch):
    case = _case(tmp_path)
    body = json.loads(case["composition"].read_bytes())
    body["decision_ref"] = "owner:one-time-live:inspection-not-consumed"
    case["composition"].write_bytes(canonical(body))
    case["composition"].chmod(0o600)
    _planned(case)
    _forbidden_calls(monkeypatch)
    before = _snapshot(case["state"])

    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    assert report["mode"] == "live-ack-not-consumed"
    assert report["model_verified"] is False and report["queued"] is True
    assert not (case["state"] / "live-acks").exists()
    assert _snapshot(case["state"]) == before

    envelope = _recovery(case, report, "--recovery")
    assert envelope["report"]["mode"] == "live-ack-not-consumed"
    assert envelope["recovery_checklist"]["permission"]["specific_reissue_required"] is False
    assert not (case["state"] / "live-acks").exists()
    assert _snapshot(case["state"]) == before


def test_overflow_in_failed_builder_receipt_is_typed_failure(tmp_path):
    with LoopbackProvider("auth") as provider:
        case = case_files(tmp_path, provider)
        rc, _out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
    proof_paths = list((case["state"] / "composition" / "executor").glob("gen-*/evidence/gen-*.json"))
    assert len(proof_paths) == 1
    proof_path = proof_paths[0]
    proof = json.loads(proof_path.read_bytes())
    entries = [item for item in proof["files"] if item["path"] == "runtime/provider-call-receipt.json"]
    assert len(entries) == 1
    entry = entries[0]
    receipt = json.loads(base64.b64decode(entry["content_base64"], validate=True))
    receipt.update(limit=2**32, reserved_attempts=2**32, remaining_allocation=0)
    raw = canonical(receipt)
    entry.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                 content_base64=base64.b64encode(raw).decode("ascii"))
    proof_path.write_bytes(canonical(proof))
    proof_path.chmod(0o600)
    before = _snapshot(case["state"])

    rc, out, err = _inspect(case)
    assert rc == 2 and out == ""
    assert json.loads(err)["error"] == "provider:call_receipt_mismatch"
    assert str(2**32) not in err
    assert _snapshot(case["state"]) == before


def test_missing_malformed_and_foreign_state_fail_without_initializing(tmp_path, monkeypatch):
    case = _case(tmp_path)
    _forbidden_calls(monkeypatch)
    missing = case["state"]
    rc, out, err = _inspect(case)
    assert rc == 2 and out == "" and json.loads(err)["error"] == "provider:state_missing"
    assert not missing.exists()

    missing.mkdir(mode=0o700)
    database = missing / "state.sqlite3"
    database.write_bytes(b"not-a-provider-state-backend")
    database.chmod(0o600)
    before = _snapshot(missing)
    rc, out, err = _inspect(case)
    assert rc == 2 and out == "" and json.loads(err)["error"] == "provider:state_invalid"
    assert _snapshot(missing) == before


def test_foreign_lineage_and_ack_illegal_mode_are_typed_failures(tmp_path, monkeypatch):
    case = _case(tmp_path)
    _forbidden_calls(monkeypatch)
    rc, out, err, _args = invoke(case, "inspect-once", "--live-ack", str(tmp_path / "absent-ack.json"))
    assert rc == 2 and out == ""
    assert json.loads(err)["error"] == "provider:unexpected_ack_or_resume"
    assert not case["state"].exists()

    _planned(case)
    original = _snapshot(case["state"])
    body = json.loads(case["composition"].read_bytes())
    body["task_id"] = "foreign-tenant-task"
    case["composition"].write_bytes(canonical(body))
    case["composition"].chmod(0o600)
    before = _snapshot(case["state"])
    assert before == original
    rc, out, err = _inspect(case)
    assert rc == 2 and out == "" and json.loads(err)["error"] == "provider:state_lineage"
    assert _snapshot(case["state"]) == before


def test_live_module_entrypoint_invokes_inspection_without_creating_state(tmp_path):
    case = _case(tmp_path)
    _planned(case)
    before = _snapshot(case["state"])
    args = [sys.executable, "-m", "sqwidix.nextgen_provider_cli", "inspect-once",
            "--composition", str(case["composition"]), "--harness-config", str(case["harness"]),
            "--state-dir", str(case["state"])]
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(args, cwd=Path(__file__).parents[1], env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=20, check=False)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["format"] == INSPECTION_FORMAT and report["queued"] is True
    assert report["model_verified"] is False
    assert result.stderr == ""
    _assert_public_json(case, result.stdout)
    assert _snapshot(case["state"]) == before


def test_report_projection_rejects_fabricated_presence_and_unbounded_values(tmp_path):
    case = _case(tmp_path)
    _planned(case)
    rc, out, err = _inspect(case)
    assert rc == 0, err
    original = json.loads(out)
    record = {
        "attempt_ordinal": 1, "kind": "server_error", "http_status": 503,
        "retry_after_seconds": 10.0, "usage_uncertain": True,
        "response_field_observed": True,
    }

    def prepared(change):
        report = json.loads(canonical(original))
        view = report["usage"]["roles"]["builder"]
        view["receipt_present"] = True
        view["reserved_attempts"] = 1
        view["failure_observations"] = {"availability": "observed", "records": [dict(record)]}
        change(report)
        return report

    variants = [
        prepared(lambda report: report["usage"]["roles"]["builder"].update(
            failure_observations={"availability": "not_recorded", "records": [dict(record)]},
        )),
        prepared(lambda report: report["usage"]["roles"]["builder"]["failure_observations"]["records"][0].update(
            retry_after_seconds=2**2000,
        )),
        prepared(lambda report: report["usage"]["roles"]["builder"]["failure_observations"]["records"][0].update(
            attempt_ordinal=True,
        )),
        prepared(lambda report: report["usage"]["roles"]["builder"]["failure_observations"]["records"][0].update(
            response_field_observed="unknown",
        )),
        prepared(lambda report: report["usage"]["roles"]["builder"]["failure_observations"]["records"][0].update(
            kind="healthy",
        )),
    ]
    before = _snapshot(case["state"])
    for report in variants:
        with pytest.raises(ProviderInspectionError, match="^provider:inspection_report$"):
            provider_inspection._validate_report(report)
    assert _snapshot(case["state"]) == before


def _set_record_reason(case, source: str, reason: str):
    if source == "task":
        with sqlite3.connect(case["state"] / "state.sqlite3") as conn:
            conn.execute("UPDATE tasks SET reason=?", (reason,))
        return
    kind = "nonpass" if source == "nonpass" else "reviewed"
    database = case["state"] / "composition" / "state.sqlite3"
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM records ORDER BY sequence").fetchall()
        previous = "0" * 64
        changed = 0
        for row in rows:
            value = json.loads(row["record_json"])
            if row["kind"] == kind:
                value["record"]["reason"] = reason
                changed += 1
            raw = canonical(value).decode("utf-8")
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            conn.execute(
                "UPDATE records SET record_json=?,record_digest=?,previous_digest=? WHERE sequence=?",
                (raw, digest, previous, row["sequence"]),
            )
            previous = digest
        assert changed == 1


def _reason_fixture(tmp_path: Path, source: str):
    if source == "task":
        case = _case(tmp_path)
        _planned(case)
        return case
    mode = "auth" if source == "nonpass" else "malformed"
    with LoopbackProvider(mode) as provider:
        case = case_files(tmp_path, provider)
        rc, _out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        assert provider.calls
    return case


@pytest.mark.parametrize("source", ["task", "nonpass", "review"])
def test_failure_reason_allowlist_blocks_canary_and_preserves_known_codes(tmp_path, monkeypatch, source):
    case = _reason_fixture(tmp_path, source)
    _forbidden_calls(monkeypatch)
    checks = [
        (SENSITIVE_CANARY, "unknown", "unknown"),
        ("adapter_failed", "adapter_failed", "unknown"),
        ("provider_call_limit", "provider_call_limit", "provider_call_limit"),
        ("review_cancelled", "review_cancelled", "unknown"),
        ("builder_timeout", "builder_timeout", "unknown"),
    ]
    for supplied, expected_code, expected_kind in checks:
        _set_record_reason(case, source, supplied)
        before = _snapshot(case["state"])
        rc, out, err = _inspect(case)
        assert rc == 0, (source, supplied, err)
        assert SENSITIVE_CANARY not in out
        failure = json.loads(out)["failure"]
        assert failure == {"kind": expected_kind, "code": expected_code, "retry_after_s": None}
        assert _snapshot(case["state"]) == before


@pytest.mark.parametrize("stage", ["before", "after"])
@pytest.mark.parametrize("sidecar_kind", ["symlink", "hardlink", "mode"])
def test_unsafe_journal_sidecars_fail_closed_around_reads(tmp_path, monkeypatch, sidecar_kind, stage):
    case = _case(tmp_path)
    _planned(case)
    journal = case["state"] / "state.sqlite3-journal"

    def plant():
        assert not journal.exists() and not journal.is_symlink()
        if sidecar_kind == "mode":
            journal.write_bytes(b"synthetic-invalid-private-journal")
            journal.chmod(0o644)
            return
        target = tmp_path / (sidecar_kind + "-journal-target")
        target.write_bytes(b"synthetic-sidecar-target")
        target.chmod(0o600)
        if sidecar_kind == "symlink":
            journal.symlink_to(target)
        else:
            os.link(target, journal)

    if stage == "before":
        plant()
    else:
        original_close_connection = PinnedStateDirectory.close_connection
        planted = []
        after_plant = {}

        def close_then_plant(self, connection):
            plant()
            planted.append(True)
            # The fixture deliberately created this attack input.  Compare the
            # original observer's close/validation effects from this point on.
            after_plant["snapshot"] = _snapshot(case["state"])
            return original_close_connection(self, connection)

        monkeypatch.setattr(PinnedStateDirectory, "close_connection", close_then_plant)
    _forbidden_calls(monkeypatch)
    before = _snapshot(case["state"])

    rc, out, err = _inspect(case)
    assert rc == 2 and out == ""
    assert json.loads(err)["error"] == "provider:private_state_required"
    if stage == "after":
        assert planted == [True]
        before = after_plant["snapshot"]
    assert _snapshot(case["state"]) == before

    rc, out, err = _inspect(case, "--recovery")
    assert (rc, out, json.loads(err)["error"]) == (2, "", "provider:private_state_required")
    if stage == "after":
        before = after_plant["snapshot"]
    assert _snapshot(case["state"]) == before


def test_public_inspection_rejects_database_path_replacement_after_read(tmp_path, monkeypatch):
    case = _case(tmp_path)
    _planned(case)
    database = case["state"] / "state.sqlite3"
    replacement = tmp_path / "replacement.sqlite3"
    original_schema = provider_inspection._schema
    replaced = []

    def schema_then_replace(conn, table, version):
        original_schema(conn, table, version)
        if table == "programs":
            replacement.write_bytes(database.read_bytes())
            replacement.chmod(0o600)
            os.replace(replacement, database)
            replaced.append(True)

    monkeypatch.setattr(provider_inspection, "_schema", schema_then_replace)
    _forbidden_calls(monkeypatch)
    rc, out, err = _inspect(case)
    assert rc == 2 and out == ""
    assert json.loads(err)["error"] == "provider:private_state_required"
    assert replaced == [True] and not replacement.exists()


@pytest.mark.parametrize("body_failure", [False, True])
def test_close_fstat_failure_closes_connection_and_preserves_typed_error(tmp_path, monkeypatch, body_failure):
    case = _case(tmp_path)
    _planned(case)
    captured = {}
    injected = {"remaining": 1, "seen": 0}
    real_close_connection = PinnedStateDirectory.close_connection
    real_fstat = os.fstat

    if body_failure:
        def fail_primary(*_args):
            raise ProviderInspectionError("provider:inspection_test_primary")

        monkeypatch.setattr(provider_inspection, "_schema", fail_primary)

    def close_with_fstat_failure(self, connection):
        captured["connection"] = connection
        target = self._fd

        def failing_fstat(descriptor):
            if injected["remaining"] and descriptor == target:
                injected["remaining"] -= 1
                injected["seen"] += 1
                raise OSError(SENSITIVE_CANARY)
            return real_fstat(descriptor)

        monkeypatch.setattr(os, "fstat", failing_fstat)
        return real_close_connection(self, connection)

    monkeypatch.setattr(PinnedStateDirectory, "close_connection", close_with_fstat_failure)
    before = _snapshot(case["state"])
    rc, out, err = _inspect(case)
    assert rc == 2 and out == ""
    expected = "provider:inspection_test_primary" if body_failure else "provider:state_changed"
    assert json.loads(err)["error"] == expected
    assert injected == {"remaining": 0, "seen": 1}
    assert SENSITIVE_CANARY not in err
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        captured["connection"].execute("SELECT 1")
    assert _snapshot(case["state"]) == before


def test_recovery_operator_clock_refusals_are_typed_and_do_not_read_state(tmp_path, monkeypatch):
    case = _case(tmp_path)
    _planned(case)
    _forbidden_calls(monkeypatch)
    before = _snapshot(case["state"])
    for clock in (True, False, -1, 1.0, "1", MAX_OBSERVED_AT_UNIX_S + 1, 2**2000):
        source = copy.deepcopy(json.loads(_inspect(case)[1]))
        original = copy.deepcopy(source)
        with pytest.raises(ProviderInspectionError) as error:
            project_recovery_checklist(source, as_of_unix_s=clock)
        assert str(error.value) == "provider:recovery_clock_invalid"
        assert source == original

    for clock in ("True", "-1", "1.0", "1" * 5000, str(MAX_OBSERVED_AT_UNIX_S + 1)):
        rc, out, err = _inspect(case, "--recovery", "--as-of-unix-s", clock)
        assert rc == 2 and out == ""
        assert json.loads(err)["error"] == "provider:recovery_clock_invalid"
    rc, out, err = _inspect(case, "--as-of-unix-s", "1")
    assert rc == 2 and out == ""
    assert json.loads(err)["error"] == "provider:recovery_clock_requires_recovery"
    for flag in (("--live-ack", "/root/protected-ack"), ("--resume",)):
        rc, out, err = _inspect(case, "--recovery", *flag)
        assert rc == 2 and out == ""
        assert json.loads(err)["error"] == "provider:unexpected_ack_or_resume"
    assert not (case["state"] / "live-acks").exists()
    assert _snapshot(case["state"]) == before


def test_recovery_invalid_source_and_bounds_never_normalize_or_leak(tmp_path, monkeypatch):
    case = _case(tmp_path)
    _planned(case)
    source = json.loads(_inspect(case)[1])
    original = copy.deepcopy(source)
    for field, invalid in (
        ("reserved_attempts", True), ("transport_started", 2**2000),
        ("transport_completed", -1), ("transport_incomplete", "unknown"),
    ):
        source["usage"]["roles"]["builder"][field] = invalid
        with pytest.raises(ProviderInspectionError) as error:
            project_recovery_checklist(source)
        assert str(error.value) in {"provider:inspection_report", "provider:recovery_source_invalid"}
        assert "2**2000" not in str(error.value)
        source = copy.deepcopy(original)
    source["task_status"] = SENSITIVE_CANARY
    with pytest.raises(ProviderInspectionError) as error:
        project_recovery_checklist(source)
    assert SENSITIVE_CANARY not in str(error.value)
    source = copy.deepcopy(original)
    monkeypatch.setattr(provider_inspection, "RECOVERY_MAX_BYTES", 1)
    with pytest.raises(ProviderInspectionError, match="recovery_bounds"):
        project_recovery_checklist(source)
    assert source == original


def test_recovery_matches_observations_and_pure_projection_does_no_io(tmp_path, monkeypatch):
    case = _failed_builder_case(tmp_path)
    before = _snapshot(case["state"])
    report = json.loads(_inspect(case)[1])
    _forbidden_calls(monkeypatch)
    envelope = _recovery(case, report, "--recovery", "--as-of-unix-s", "110")
    observations = {role: [] for role in ("builder", "technical", "client")}
    for checkpoint in envelope["recovery_checklist"]["checkpoints"]:
        for record in checkpoint["failure_records"]:
            observations[checkpoint["role"]].append({
                name: record[name] for name in (
                    "attempt_ordinal", "kind", "http_status", "retry_after_seconds",
                    "usage_uncertain", "response_field_observed", "observed_at_unix_s",
                    "retry_after_hint_only", "retry_eligibility",
                )
            })
    original_report, original_observations = copy.deepcopy(report), copy.deepcopy(observations)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("pure recovery projection reached a reader")

    monkeypatch.setattr(provider_inspection, "_readonly_database", forbidden)
    monkeypatch.setattr(provider_inspection, "_read_private_transport_failure", forbidden)
    monkeypatch.setattr(provider_inspection.os, "open", forbidden)
    same = project_recovery_checklist(report, recovery_observations=observations, as_of_unix_s=110)
    assert same == envelope
    assert same["source_report_sha256"] == envelope["source_report_sha256"]
    assert same["report"] == report == original_report
    assert observations == original_observations
    later = project_recovery_checklist(report, recovery_observations=observations, as_of_unix_s=111)
    assert later["operator_as_of_unix_s"] == 111
    # Ledger reconciliation does not change with the operator-only clock.
    assert report["usage"]["roles"]["builder"]["receipt_present"] is True
    assert report["usage"]["roles"]["builder"]["transport_incomplete"] == 1
    assert later["recovery_checklist"]["decision"] == "manual-reconcile"
    assert later["recovery_checklist"]["manual_reconcile_required"] is True
    assert later["recovery_checklist"]["checkpoints"][0]["decision"] == "manual-reconcile"
    assert later["recovery_checklist"]["permission"]["specific_reissue_required"] is False
    observations["builder"][0]["http_status"] = 200
    with pytest.raises(ProviderInspectionError, match="recovery_observations_invalid"):
        project_recovery_checklist(report, recovery_observations=observations, as_of_unix_s=110)
    assert _snapshot(case["state"]) == before


@pytest.fixture(scope="module")
def _verified_recovery_source(tmp_path_factory):
    root = tmp_path_factory.mktemp("verified-recovery-source")
    with LoopbackProvider() as provider:
        case = case_files(root, provider)
        rc, _out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
    rc, out, err = _inspect(case)
    assert rc == 0, err
    report = json.loads(out)
    assert report["model_verified"] is True
    assert report["candidate"]["accepted"] is True and report["outbox"]["accepted"] is True
    assert report["failure"] is None and report["reaped"] is True
    return case, report, _snapshot(case["state"])


def _assert_recovery_source_rejected(case, report, before, *, exact_code=False):
    original = copy.deepcopy(report)
    with pytest.raises(ProviderInspectionError) as error:
        project_recovery_checklist(report)
    code = str(error.value)
    if exact_code:
        assert code == "provider:recovery_source_invalid"
    else:
        assert code in {"provider:inspection_report", "provider:recovery_source_invalid",
                        "provider:recovery_invalid"}
    _assert_public_json(case, code)
    assert report == original
    assert _snapshot(case["state"]) == before


def test_recovery_rejects_extra_and_missing_outcome_roles(_verified_recovery_source):
    case, verified, before = _verified_recovery_source
    rogue = copy.deepcopy(verified)
    rogue["outcome_counts_by_role"]["rogue-reviewer"] = {
        **{name: 0 for name in ("planned", "reserved", "candidate_pending", "accepted", "nonpass", "unknown")},
        "accepted": 1,
    }
    _assert_recovery_source_rejected(case, rogue, before, exact_code=True)
    for role in ("builder", "technical", "client"):
        missing = copy.deepcopy(verified)
        del missing["outcome_counts_by_role"][role]
        _assert_recovery_source_rejected(case, missing, before)


@pytest.mark.parametrize("failure", [
    {"kind": "unknown", "code": "unknown", "retry_after_s": None},
    {"kind": "unknown", "code": "program.unknown", "retry_after_s": None},
    {"kind": "provider_call_limit", "code": "review.rejected", "retry_after_s": None},
    {"kind": "unknown", "code": "provider_call_limit", "retry_after_s": None},
])
def test_recovery_rejects_verified_source_with_current_or_mismatched_failure(
        _verified_recovery_source, failure):
    case, verified, before = _verified_recovery_source
    corrupted = copy.deepcopy(verified)
    corrupted["failure"] = failure
    _assert_recovery_source_rejected(case, corrupted, before, exact_code=True)


def test_verified_history_without_current_failure_retains_owner_review(_verified_recovery_source):
    case, verified, before = _verified_recovery_source
    report = copy.deepcopy(verified)
    report["usage"]["roles"]["builder"]["failure_observations"] = {
        "availability": "observed",
        "records": [{
            "attempt_ordinal": 1, "kind": "access_denied", "http_status": 401,
            "retry_after_seconds": None, "usage_uncertain": False,
            "response_field_observed": True,
        }],
    }
    original = copy.deepcopy(report)
    expected_digest = hashlib.sha256(canonical(report)).hexdigest()
    envelope = project_recovery_checklist(report)
    assert envelope["source_report_sha256"] == expected_digest
    assert envelope["report"] == report == original
    assert envelope["report"]["model_verified"] is True and envelope["report"]["failure"] is None
    assert envelope["recovery_checklist"]["decision"] == "review"
    assert envelope["recovery_checklist"]["permission"]["specific_reissue_required"] is False
    assert _snapshot(case["state"]) == before


def test_nonpass_requires_an_exact_typed_rejection_reason(tmp_path, monkeypatch):
    case = _reason_fixture(tmp_path, "review")
    _forbidden_calls(monkeypatch)
    cases = (
        ("program.unknown", "unknown-not-ready"),
        ("review.inconclusive", "unknown-not-ready"),
        ("termination_unconfirmed", "unknown-not-ready"),
        ("unknown", "unknown-not-ready"),
        ("builder_timeout", "unknown-not-ready"),
        ("review.repair_required", "unknown-not-ready"),
        ("review.rejected", "stop-integration-decision"),
    )
    for reason, expected in cases:
        _set_record_reason(case, "review", reason)
        before = _snapshot(case["state"])
        rc, out, err = _inspect(case)
        assert rc == 0, (reason, err)
        report = json.loads(out)
        assert report["failure"] == {"kind": "unknown", "code": reason, "retry_after_s": None}
        assert report["model_verified"] is False
        assert all(view["transport_incomplete"] in (None, 0)
                   for view in report["usage"]["roles"].values())
        assert not any(record["usage_uncertain"]
                       for view in report["usage"]["roles"].values()
                       for record in view["failure_observations"]["records"])
        _assert_public_json(case, out)
        envelope = _recovery(case, report, "--recovery")
        checklist = envelope["recovery_checklist"]
        assert checklist["decision"] == expected, reason
        assert checklist["manual_reconcile_required"] is False
        assert [(item["role"], item["role_ordinal"]) for item in checklist["checkpoints"]] == [
            ("builder", 0), ("technical", 1), ("client", 2),
        ]
        assert any(item["outcome"] == "nonpass" for item in checklist["checkpoints"])
        assert all(item["decision"] == expected
                   for item in checklist["checkpoints"] if item["outcome"] == "nonpass")
        assert _snapshot(case["state"]) == before

    # Even the supported deterministic rejection cannot override an incomplete
    # validated usage ledger or imply a fresh permission from that uncertainty.
    incomplete = copy.deepcopy(report)
    view = incomplete["usage"]["roles"]["builder"]
    assert view["receipt_present"] and view["transport_started"] > 0
    view["transport_completed"] -= 1
    view["transport_incomplete"] = view["unknown"] = 1
    for name in ("transport_completed", "transport_incomplete", "unknown"):
        values = [uncertain[name] for uncertain in incomplete["usage"]["roles"].values()]
        incomplete["usage"]["total"][name] = sum(values) if all(value is not None for value in values) else None
    projected = project_recovery_checklist(incomplete)
    checklist = projected["recovery_checklist"]
    assert checklist["decision"] == "manual-reconcile"
    assert checklist["manual_reconcile_required"] is True
    assert checklist["checkpoints"][0]["decision"] == "manual-reconcile"
    assert checklist["permission"]["specific_reissue_required"] is False


def _budget_counter_projection(tmp_path):
    """Seed exact existing-budget counters, then project a fresh report copy."""
    case = _case(tmp_path)
    _planned(case)
    report = json.loads(_inspect(case)[1])
    before = _snapshot(case["state"])
    path = tmp_path / "private-budget" / "builder-receipt.json"
    budget = ProviderCallEntitlement("builder", 2).create(receipt_path=path)
    for _ in range(2):
        budget.reserve()
        budget.transport_started()
        budget.transport_completed()
    with pytest.raises(ProviderCallLimit) as denial:
        budget.reserve()
    receipt = validate_provider_call_receipt(budget.receipt(), expected_role="builder")
    assert receipt == denial.value.receipt
    assert (receipt["reserved_attempts"], receipt["blocked_attempts"],
            receipt["remaining_allocation"]) == (2, 1, 0)
    view = report["usage"]["roles"]["builder"]
    view["receipt_present"] = True
    for name in ("reserved_attempts", "transport_started", "transport_completed",
                 "transport_incomplete", "blocked_attempts"):
        view[name] = receipt[name]
    view["unknown"] = view["transport_incomplete"]
    view["failure_observations"] = {"availability": "not_recorded", "records": []}
    report["usage"]["total"]["receipts_present"] = 1
    for name in ("reserved_attempts", "transport_started", "transport_completed",
                 "transport_incomplete", "blocked_attempts", "unknown"):
        report["usage"]["total"][name] = None
    report["failure"] = {
        "kind": "provider_call_limit", "code": "provider_call_limit", "retry_after_s": None,
    }
    return case, report, receipt, before


def test_budget_limit_requires_exact_quota_and_denial_evidence(tmp_path):
    case, report, receipt, before = _budget_counter_projection(tmp_path)
    assert receipt["transport_completed"] == report["usage"]["roles"]["builder"]["transport_completed"]
    original = copy.deepcopy(report)
    projected = project_recovery_checklist(report)
    checklist = projected["recovery_checklist"]
    assert checklist["decision"] == "manual-reconcile"
    assert checklist["manual_reconcile_required"] is True
    assert checklist["permission"] == {
        "specific_reissue_required": True,
        "after_reconcile": "reissue-specific-permission-required",
        "metadata_only": True, "availability": "not-evaluated",
        "live_ack_consumed_by_inspection": False,
    }
    assert projected["source_report_sha256"] == hashlib.sha256(canonical(original)).hexdigest()
    assert projected["report"] == original
    assert checklist["checkpoints"][0]["decision"] == "manual-reconcile"
    assert all(item["decision"] == "inspection" for item in checklist["checkpoints"][1:])
    assert _snapshot(case["state"]) == before

    partial = copy.deepcopy(report)
    view = partial["usage"]["roles"]["builder"]
    view.update(reserved_attempts=1, transport_started=1, transport_completed=1,
                transport_incomplete=0, unknown=0, blocked_attempts=1)
    _assert_recovery_source_rejected(case, partial, before, exact_code=True)
    # A sum matching the limit is not an exhaustion reservation proof.
    assert view["reserved_attempts"] + view["blocked_attempts"] == view["planned_limit"]

    no_denial = copy.deepcopy(report)
    no_denial["usage"]["roles"]["builder"]["blocked_attempts"] = 0
    _assert_recovery_source_rejected(case, no_denial, before, exact_code=True)


def test_partial_budget_limit_source_is_rejected_without_quota_proof(tmp_path):
    case = _failed_builder_case(tmp_path)
    report = json.loads(_inspect(case)[1])
    original = copy.deepcopy(report)
    before = _snapshot(case["state"])
    # A pure typed projection fixture: an actual historical partial receipt
    # must not be promoted to a full-quota denial or fresh-permission evidence.
    report["usage"]["roles"]["builder"]["blocked_attempts"] = 1
    report["failure"] = {"kind": "provider_call_limit", "code": "provider_call_limit", "retry_after_s": None}
    with pytest.raises(ProviderInspectionError, match="^provider:recovery_source_invalid$") as error:
        project_recovery_checklist(report)
    _assert_public_json(case, str(error.value))
    assert report["usage"]["total"]["blocked_attempts"] is None
    assert report != original and original["failure"]["kind"] == "unknown"
    assert _snapshot(case["state"]) == before


def _expiry_git(cwd, *args):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0", "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=20, check=False,
    )
    if result.returncode:
        raise AssertionError((args, result.stderr))
    return result.stdout.strip()


def _expiry_private_dirs(path: Path) -> None:
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)


def _expiry_write(path: Path, raw: bytes) -> None:
    _expiry_private_dirs(path.parent)
    path.write_bytes(raw)
    path.chmod(0o600)


def _expiry_claim(tmp_path: Path):
    case = _case(tmp_path)
    composition = _planned(case)
    with NextGenStore(case["state"]) as store:
        run = store.acquire_run("run-expiry-inspection", ProcessIdentityPort().current())
        claim = store.claim(run)
        assert claim is not None and claim.lease.attempt_id == "attempt-1"
        lease = claim.lease
        store.prepare_execution(lease, {claim.task.intent.evidence_paths[0]: None})
        identity = ProcessIdentity(999999, "1")
        store.record_component_process(
            lease, identity, component="builder",
            correlation_id="generation:" + lease.attempt_id,
        )
    return case, composition, claim, lease, identity


def _expiry_identity(lease, intent):
    return digest_json({
        "run_id": lease.run_id, "run_epoch": lease.run_epoch,
        "attempt_id": lease.attempt_id, "lease_epoch": lease.epoch,
        "task_id": lease.task_id, "intent_digest": intent.intent_digest,
        "parent_base_sha": intent.parent_base_sha,
    })


def _expiry_builder(generation_id, parent_base_sha, request, identity):
    argv_sha = hashlib.sha256(canonical(["fixture-builder", request, 0])).hexdigest()
    observation = ComponentObservation(
        COMPOSITION_VERSION, generation_id, "builder", request,
        "generation:" + request.removeprefix("gen-"), identity, identity.pid,
        argv_sha, 100.0, 10.0,
    )
    evidence = CandidateProcessEvidence(
        identity, argv_sha, 100.0, 101.0, 10.0, 11.0, 0, True, True, parent_base_sha,
    )
    return observation, evidence, ComponentEvidence(observation, evidence)


def _expiry_artifact(case, tmp_path: Path, request: str, *, extra_parent: bool = False):
    candidate_tree = tmp_path / ("candidate-tree-" + request)
    _expiry_git(case["source"], "worktree", "add", "--detach", "-q",
                str(candidate_tree), case["head"])
    parent_sha = case["head"]
    if extra_parent:
        # Different commit SHA with the identical tree; a tree-only binding must
        # not substitute it for the exact source base SHA.
        _expiry_git(candidate_tree, "-c", "user.name=Offline Fixture", "-c",
                    "user.email=fixture@localhost", "commit", "--allow-empty", "-q",
                    "-m", "same-tree-parent")
        parent_sha = _expiry_git(candidate_tree, "rev-parse", "HEAD")
    (candidate_tree / "harness/tests/README").write_text("fixture candidate delta\n")
    _expiry_git(candidate_tree, "add", "harness/tests/README")
    _expiry_git(candidate_tree, "-c", "user.name=Offline Fixture", "-c",
                "user.email=fixture@localhost", "commit", "-q", "-m", "fixture candidate")
    snapshot = CandidateSnapshot.capture(
        case["source"], candidate_tree, request_id=request, parent_sha=parent_sha,
        builder_body="fixture builder body\n",
    )
    composition_root = case["state"] / "composition"
    if composition_root.exists():
        composition_root.chmod(0o700)
    artifacts = composition_root / "artifacts"
    _expiry_private_dirs(artifacts)
    artifact = ReviewArtifact.create(artifacts / ("bundle-" + request), snapshot)
    return artifact, snapshot, parent_sha


def _expiry_result(case, composition, lease, request, artifact, snapshot, *, mutate=None):
    result_path = (case["state"] / "composition" / "executor" / request /
                   "results" / (request + ".json"))
    result = {
        "format": "nextgen.execution-result.v1", "request_id": request,
        "status": "candidate_ready", "reason": "real_run_task_finished",
        "budget": {
            "allocated_seconds": 30.0, "remaining_seconds": 1.0,
            "allocated_cycles": 1, "remaining_cycles": 1,
            "steps_reported": 1, "remaining_steps": 3, "stop_reason": "",
        },
        "artifact_path": str(artifact.path), "candidate_sha": snapshot.candidate_sha,
        "builder_provider_identity": composition.builder_provider_identity,
        "builder_model_identity": composition.primary.model,
        "diagnostic_path": "", "execution_result_path": str(result_path),
    }
    if mutate is not None:
        mutate(result)
    raw = canonical(result)
    _expiry_write(result_path, raw)
    return result, result_path, hashlib.sha256(raw).hexdigest()


def _expiry_anchor(case, composition, lease):
    limit = composition.call_entitlement("builder").limit
    receipt = validate_provider_call_receipt({
        "format": "nextgen.provider-call-allocation.v1", "role": "builder",
        "limit": limit, "scope": "process-local", "reserved_attempts": limit,
        "transport_started": limit, "transport_completed": limit,
        "transport_incomplete": 0, "blocked_attempts": 0,
        "exhaustion_count": 0, "remaining_allocation": 0,
    }, expected_role="builder")
    request = "gen-" + lease.attempt_id
    path = (case["state"] / "composition" / "executor" / request / request /
            "runtime" / "provider-call-receipt.json")
    _expiry_write(path, canonical(receipt))


def _expiry_set_parent(case, lease, mode: str, candidate_digest=None):
    task = {}
    attempt = {}
    if mode in {"blocked_recovery", "blocked_budget", "blocked_interrupted"}:
        reason = {"blocked_recovery": "recovery.candidate_unadmitted",
                  "blocked_budget": "attempt.budget_exhausted",
                  "blocked_interrupted": "recovery.interrupted"}[mode]
        interrupted = mode == "blocked_interrupted"
        task = {
            "status": "blocked", "reason": reason, "active_attempt_id": None,
            "lease_epoch": 0,
            "run_id": None if interrupted else lease.run_id,
            "run_epoch": None if interrupted else lease.run_epoch,
            "wait_kind": "none", "not_before_wall_seconds": 0.0,
            "candidate_digest": None,
        }
        attempt = {
            "active": 0, "status": "blocked",
            "phase": "waiting_owner" if interrupted else "implement",
            "result_json": None, "review_json": None,
        }
    elif mode == "pending":
        task = {
            "status": "review_wait", "reason": None,
            "active_attempt_id": lease.attempt_id, "lease_epoch": lease.epoch,
            "run_id": lease.run_id, "run_epoch": lease.run_epoch,
            "wait_kind": "review", "not_before_wall_seconds": 0.0,
            "candidate_digest": candidate_digest,
        }
        attempt = {
            "active": 1, "status": "whole_body_review", "phase": "whole_body_review",
            "result_json": None, "review_json": None, "ended_wall_seconds": None,
        }
    elif mode == "crash":
        task = {
            "status": "running", "reason": None,
            "active_attempt_id": lease.attempt_id, "lease_epoch": lease.epoch,
            "run_id": lease.run_id, "run_epoch": lease.run_epoch,
            "wait_kind": "none", "not_before_wall_seconds": 0.0,
            "candidate_digest": None,
        }
        attempt = {
            "active": 1, "status": "implementing", "phase": "implement",
            "result_json": None, "review_json": None,
        }
    elif mode == "reviewed":
        task = {
            "status": "reviewed", "reason": None, "active_attempt_id": None,
            "lease_epoch": 0, "run_id": None, "run_epoch": None,
            "wait_kind": "integration", "not_before_wall_seconds": 0.0,
            "candidate_digest": candidate_digest,
        }
        attempt = {
            "active": 0, "status": "reviewed", "phase": "next",
            "result_json": None, "review_json": None,
        }
    else:
        raise AssertionError("unknown fixture mode")
    with sqlite3.connect(case["state"] / "state.sqlite3") as conn:
        for name, value in task.items():
            conn.execute(f"UPDATE tasks SET {name}=? WHERE task_id=?", (value, lease.task_id))
        for name, value in attempt.items():
            conn.execute(f"UPDATE attempts SET {name}=? WHERE attempt_id=?", (value, lease.attempt_id))


def _expiry_nonpass_fixture(tmp_path: Path, *, extra_parent: bool = False,
                            with_anchor: bool = False, empty: bool = False,
                            result_mutate=None, process_identity=None,
                            include_observation: bool = True,
                            include_evidence: bool = True):
    case, composition, claim, lease, identity = _expiry_claim(tmp_path)
    intent = claim.task.intent
    request = "gen-" + lease.attempt_id
    generation_id = _expiry_identity(lease, intent)
    builder_identity = identity if process_identity is None else process_identity
    if empty:
        artifact = snapshot = result = result_path = None
        result_sha = ""
        processes = ()
        observation = evidence = builder = None
    else:
        artifact, snapshot, _ = _expiry_artifact(
            case, tmp_path, request, extra_parent=extra_parent)
        result, result_path, result_sha = _expiry_result(
            case, composition, lease, request, artifact, snapshot, mutate=result_mutate)
        observation, evidence, builder = _expiry_builder(
            generation_id, intent.parent_base_sha, request, builder_identity)
        processes = (builder,)
    nonpass = GenerationNonpass(
        generation_id, "unknown", "generation_deadline_expired", processes,
        str(result_path) if result_path is not None else "", result_sha,
    )
    with NextGenStore(case["state"]) as store:
        if not empty:
            if include_observation:
                store.program().append(lease, "process", observation)
            if include_evidence:
                store.program().append(lease, "process", {
                    "observation": observation.to_dict(), "evidence": evidence.to_dict(),
                })
        store.program().append(lease, "nonpass", nonpass)
    if with_anchor:
        _expiry_anchor(case, composition, lease)
    _expiry_set_parent(case, lease, "blocked_budget")
    return {
        "case": case, "composition": composition, "claim": claim, "lease": lease,
        "identity": identity, "builder_identity": builder_identity,
        "artifact": artifact, "snapshot": snapshot,
        "result": result, "result_path": result_path, "result_sha": result_sha,
        "observation": observation, "evidence": evidence, "builder": builder,
        "generation_id": generation_id, "nonpass": nonpass,
    }


def _expiry_candidate_fixture(tmp_path: Path, mode: str = "pending", *,
                              extra_parent: bool = False,
                              pending_transmission: bool = False):
    case, composition, claim, lease, identity = _expiry_claim(tmp_path)
    intent = claim.task.intent
    request = "gen-" + lease.attempt_id
    artifact, snapshot, _ = _expiry_artifact(
        case, tmp_path, request, extra_parent=extra_parent)
    result, result_path, result_sha = _expiry_result(
        case, composition, lease, request, artifact, snapshot)
    generation_id = _expiry_identity(lease, intent)
    observation, evidence, builder = _expiry_builder(
        generation_id, intent.parent_base_sha, request, identity)
    view = ReviewArtifact(artifact.path).validated_read()
    ref = CandidateRef.create(
        lease, intent.intent_digest, intent.parent_base_sha,
        candidate_sha=snapshot.candidate_sha, artifact_path=str(artifact.path),
        artifact_sha256=hashlib.sha256(artifact.path.read_bytes()).hexdigest(),
        input_sha256=view.input_sha256, body_sha256=view.body_sha256,
        tail_sha256=view.tail_sha256,
    )
    execution = GenerationExecution(
        ref, (builder,), hashlib.sha256(canonical(result)).hexdigest(), str(result_path))
    with NextGenStore(case["state"]) as store:
        store.program().append(lease, "candidate", execution)
    _expiry_set_parent(case, lease, mode, candidate_digest=ref.candidate_digest)
    if pending_transmission:
        transmission = {
            "attempt_id": lease.attempt_id,
            "correlation_id": digest_json({
                "attempt": lease.attempt_id, "run": lease.run_id,
                "epoch": lease.epoch, "task": lease.task_id,
            }),
            "candidate_digest": ref.candidate_digest,
            "run_id": lease.run_id, "run_epoch": lease.run_epoch,
            "lease_epoch": lease.epoch, "status": "pending",
        }
        with sqlite3.connect(case["state"] / "state.sqlite3") as conn:
            conn.execute("UPDATE attempts SET review_json=? WHERE attempt_id=?",
                         (canonical(transmission).decode("utf-8"), lease.attempt_id))
    return {
        "case": case, "composition": composition, "claim": claim, "lease": lease,
        "identity": identity, "artifact": artifact, "snapshot": snapshot,
        "result": result, "result_path": result_path, "result_sha": result_sha,
        "observation": observation, "evidence": evidence, "builder": builder,
        "generation_id": generation_id, "candidate": ref, "execution": execution,
    }


def _expiry_edit_records(case, *, kind, mutate, match=None):
    db = case["state"] / "composition" / "state.sqlite3"
    changed = 0
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM records ORDER BY sequence").fetchall()
        previous = "0" * 64
        for row in rows:
            value = json.loads(row["record_json"])
            if value["kind"] == kind and (match is None or match(value)):
                mutate(value)
                changed += 1
            raw = canonical(value).decode("utf-8")
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            conn.execute(
                "UPDATE records SET record_json=?,record_digest=?,previous_digest=? WHERE sequence=?",
                (raw, digest, previous, row["sequence"]),
            )
            previous = digest
    assert changed == 1, changed


def _expiry_edit_process(case, mutate, *, evidence: bool):
    def match(value):
        record = value["record"]
        is_evidence = isinstance(record, dict) and "observation" in record and "evidence" in record
        return is_evidence == evidence
    _expiry_edit_records(case, kind="process", mutate=mutate, match=match)


def _expiry_public(fixture, **kwargs):
    report = inspect_provider_state(
        fixture["composition"], fixture["case"]["binding"], fixture["case"]["state"],
        **kwargs,
    )
    return report


def _expiry_recovery(fixture, report):
    envelope = inspect_provider_state(
        fixture["composition"], fixture["case"]["binding"], fixture["case"]["state"],
        recovery=True,
    )
    assert envelope["format"] == RECOVERY_FORMAT
    assert envelope["read_only"] is True and envelope["execution"] == "none"
    assert envelope["owner_decision_required"] is True
    assert envelope["report"] == report
    assert envelope["source_report_sha256"] == hashlib.sha256(canonical(report)).hexdigest()
    assert len(canonical(envelope)) <= 40 * 1024
    permission = envelope["recovery_checklist"]["permission"]
    assert permission["metadata_only"] is True and permission["availability"] == "not-evaluated"
    assert permission["live_ack_consumed_by_inspection"] is False
    return envelope


def _expiry_assert_rejected(fixture, code: str = "provider:composition_lineage"):
    before = _snapshot(fixture["case"]["state"])
    with pytest.raises(ProviderInspectionError) as error:
        inspect_provider_state(
            fixture["composition"], fixture["case"]["binding"], fixture["case"]["state"],
        )
    assert str(error.value) == code
    _assert_public_json(fixture["case"], str(error.value))
    assert _snapshot(fixture["case"]["state"]) == before


def _expiry_replace_result(fixture, mutate):
    result = copy.deepcopy(fixture["result"])
    mutate(result)
    raw = canonical(result)
    _expiry_write(fixture["result_path"], raw)
    _expiry_edit_records(
        fixture["case"], kind="nonpass",
        mutate=lambda value: value["record"].update(
            result_sha256=hashlib.sha256(raw).hexdigest()),
    )
    fixture["result"] = result


def _expiry_update_task(case, lease, **fields):
    allowed = {"status", "reason", "active_attempt_id", "lease_epoch", "run_id",
               "run_epoch", "wait_kind", "candidate_digest"}
    assert set(fields) <= allowed
    with sqlite3.connect(case["state"] / "state.sqlite3") as conn:
        for column, value in fields.items():
            conn.execute(f"UPDATE tasks SET {column}=? WHERE task_id=?",
                         (value, lease.task_id))


def _expiry_set_pending_transmission(fixture, *, run_id=None, run_epoch=None,
                                     lease_epoch=None, correlation_id=None):
    lease = fixture["lease"]
    candidate = fixture["candidate"]
    run_id = lease.run_id if run_id is None else run_id
    run_epoch = lease.run_epoch if run_epoch is None else run_epoch
    lease_epoch = lease.epoch if lease_epoch is None else lease_epoch
    if correlation_id is None:
        correlation_id = digest_json({
            "attempt": lease.attempt_id, "run": run_id,
            "epoch": lease_epoch, "task": lease.task_id,
        })
    transmission = {
        "attempt_id": lease.attempt_id, "correlation_id": correlation_id,
        "candidate_digest": candidate.candidate_digest,
        "run_id": run_id, "run_epoch": run_epoch,
        "lease_epoch": lease_epoch, "status": "pending",
    }
    with sqlite3.connect(fixture["case"]["state"] / "state.sqlite3") as conn:
        conn.execute("UPDATE attempts SET review_json=? WHERE attempt_id=?",
                     (canonical(transmission).decode("utf-8"), lease.attempt_id))
    return transmission


def _expiry_insert_outbox(case, attempt_id="attempt-1", task_id="provider-task"):
    payload = {}
    raw_payload = canonical(payload).decode("utf-8")
    with sqlite3.connect(case["state"] / "state.sqlite3") as conn:
        conn.execute(
            "INSERT INTO outbox VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("delivery-expiry", "nextgen:delivery-expiry", task_id, attempt_id,
             "candidate", raw_payload, digest_json(payload), "pending", 0, 0.0, None),
        )


def test_expired_candidate_ready_nonpass_public_report_is_bounded_unknown(tmp_path):
    fixture = _expiry_nonpass_fixture(tmp_path)
    case = fixture["case"]
    before = _snapshot(case["state"])
    assert inspect_provider_state is provider_inspection.inspect_provider_state
    assert callable(inspect_provider_state)
    assert Path(provider_inspection.__file__).name == "nextgen_provider_inspection.py"
    report = _expiry_public(fixture)
    assert set(report) == {
        "format", "read_only", "state_present", "mode", "planned_limits",
        "task_status", "attempt_status", "queued", "reaped", "candidate", "outbox",
        "model_verified", "usage", "outcome_counts_by_role", "failure",
    }
    assert report["format"] == INSPECTION_FORMAT and report["read_only"] is True
    assert report["model_verified"] is False
    assert report["candidate"] == {"present": False, "accepted": False, "pending": False}
    assert report["outbox"] == {
        "present": False, "accepted": False, "pending": False, "unknown": False,
    }
    assert report["outcome_counts_by_role"]["builder"]["unknown"] == 1
    assert report["outcome_counts_by_role"]["builder"]["candidate_pending"] == 0
    assert report["failure"] == {
        "kind": "unknown", "code": "generation_deadline_expired", "retry_after_s": None,
    }
    _assert_public_json(case, json.dumps(report, sort_keys=True))
    assert _snapshot(case["state"]) == before
    assert _expiry_public(fixture) == report
    envelope = _expiry_recovery(fixture, report)
    assert envelope["recovery_checklist"]["decision"] == "unknown-not-ready"
    assert envelope["recovery_checklist"]["checkpoints"][0]["outcome"] == "unknown"
    assert _snapshot(case["state"]) == before
    assert _expiry_public(fixture, recovery=True) == envelope


def test_expired_candidate_ready_fail_generation_nonpass_is_unknown_not_ready(tmp_path):
    fixture = _expiry_nonpass_fixture(tmp_path, empty=True)
    before = _snapshot(fixture["case"]["state"])
    report = _expiry_public(fixture)
    assert report["model_verified"] is False
    assert report["candidate"] == {"present": False, "accepted": False, "pending": False}
    assert report["outcome_counts_by_role"]["builder"]["unknown"] == 1
    assert report["failure"] == {
        "kind": "unknown", "code": "generation_deadline_expired", "retry_after_s": None,
    }
    envelope = _expiry_recovery(fixture, report)
    assert envelope["recovery_checklist"]["decision"] == "unknown-not-ready"
    assert _snapshot(fixture["case"]["state"]) == before


def test_expired_candidate_ready_validation_runs_with_builder_receipt_anchor(tmp_path):
    fixture = _expiry_nonpass_fixture(tmp_path, with_anchor=True)
    before = _snapshot(fixture["case"]["state"])
    report = _expiry_public(fixture)
    builder = report["usage"]["roles"]["builder"]
    assert builder["receipt_present"] is True
    assert (builder["reserved_attempts"], builder["transport_completed"],
            builder["transport_incomplete"]) == (2, 2, 0)
    assert report["model_verified"] is False
    assert report["candidate"] == {"present": False, "accepted": False, "pending": False}
    assert report["outcome_counts_by_role"]["builder"]["unknown"] == 1
    assert report["failure"] == {
        "kind": "unknown", "code": "generation_deadline_expired", "retry_after_s": None,
    }
    envelope = _expiry_recovery(fixture, report)
    assert envelope["recovery_checklist"]["decision"] == "unknown-not-ready"
    assert _snapshot(fixture["case"]["state"]) == before
    # The sealed candidate_ready snapshot is still validated when the builder
    # receipt anchor exists; a tampered artifact cannot ride on that receipt.
    artifact = fixture["artifact"]
    artifact.path.chmod(0o600)
    artifact.path.write_bytes(b"{}")
    artifact.path.chmod(0o600)
    _expiry_assert_rejected(fixture)


def test_expired_candidate_ready_result_and_nonpass_bindings_fail_closed(tmp_path):
    variants = []
    variants.append(("nonpass-rejected", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"].update(status="rejected"))))
    variants.append(("nonpass-reason", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass",
        mutate=lambda v: v["record"].update(reason="builder_timeout"))))
    variants.append(("result-status-accepted", lambda f: _expiry_replace_result(
        f, lambda r: r.update(status="accepted"))))
    variants.append(("result-status-rejected", lambda f: _expiry_replace_result(
        f, lambda r: r.update(status="rejected"))))
    variants.append(("result-request", lambda f: _expiry_replace_result(
        f, lambda r: r.update(request_id="gen-foreign"))))
    variants.append(("result-execution-path", lambda f: _expiry_replace_result(
        f, lambda r: r.update(execution_result_path="/foreign/result.json"))))
    variants.append(("result-model", lambda f: _expiry_replace_result(
        f, lambda r: r.update(builder_model_identity="foreign-model"))))
    variants.append(("result-provider", lambda f: _expiry_replace_result(
        f, lambda r: r.update(builder_provider_identity="foreign-provider"))))
    variants.append(("result-candidate-sha", lambda f: _expiry_replace_result(
        f, lambda r: r.update(candidate_sha="a" * 40))))
    variants.append(("result-candidate-uppercase", lambda f: _expiry_replace_result(
        f, lambda r: r.update(candidate_sha=r["candidate_sha"].upper()))))
    variants.append(("result-artifact-foreign", lambda f: _expiry_replace_result(
        f, lambda r: r.update(artifact_path="/foreign/candidate"))))
    variants.append(("result-artifact-relative", lambda f: _expiry_replace_result(
        f, lambda r: r.update(artifact_path="relative/artifact.json"))))
    variants.append(("result-artifact-traversal", lambda f: _expiry_replace_result(
        f, lambda r: r.update(artifact_path=str(
            f["case"]["state"] / "composition" / "artifacts" / ".." / ".." / "outside")))))
    variants.append(("nonpass-generation-id", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass",
        mutate=lambda v: v["record"].update(generation_id="sha256:" + "b" * 64))))
    variants.append(("result-extra-field", lambda f: _expiry_replace_result(
        f, lambda r: r.update(extra=True))))
    variants.append(("result-missing-field", lambda f: _expiry_replace_result(
        f, lambda r: r.pop("candidate_sha"))))
    variants.append(("result-budget-type", lambda f: _expiry_replace_result(
        f, lambda r: r["budget"].update(allocated_seconds=True))))
    variants.append(("result-budget-missing", lambda f: _expiry_replace_result(
        f, lambda r: r["budget"].pop("stop_reason"))))
    variants.append(("result-budget-steps-float", lambda f: _expiry_replace_result(
        f, lambda r: r["budget"].update(steps_reported=1.0))))
    variants.append(("result-reason-empty", lambda f: _expiry_replace_result(
        f, lambda r: r.update(reason=""))))
    variants.append(("result-reason-int", lambda f: _expiry_replace_result(
        f, lambda r: r.update(reason=0))))
    variants.append(("result-diagnostic-type", lambda f: _expiry_replace_result(
        f, lambda r: r.update(diagnostic_path=None))))
    variants.append(("result-diagnostic-path", lambda f: _expiry_replace_result(
        f, lambda r: r.update(diagnostic_path="/foreign/evidence.json"))))
    variants.append(("digest-uppercase", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass",
        mutate=lambda v: v["record"].update(result_sha256=v["record"]["result_sha256"].upper()))))
    variants.append(("digest-wrong", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass",
        mutate=lambda v: v["record"].update(result_sha256="0" * 64))))
    variants.append(("path-foreign", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass",
        mutate=lambda v: v["record"].update(result_path="/foreign/result.json"))))
    for name, mutate in variants:
        nested = tmp_path / name
        nested.mkdir(mode=0o700)
        fixture = _expiry_nonpass_fixture(nested)
        mutate(fixture)
        _expiry_assert_rejected(fixture)
    # Non-canonical bytes with an otherwise matching canonical digest are refused.
    nested = tmp_path / "noncanonical"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    raw = b'{"format": "nextgen.execution-result.v1"}'
    _expiry_write(fixture["result_path"], raw)
    _expiry_assert_rejected(fixture)
    # Truncated and missing result files fail with the same typed lineage code.
    nested = tmp_path / "truncated"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    _expiry_write(fixture["result_path"], canonical(fixture["result"])[:12])
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "missing-result"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    fixture["result_path"].unlink()
    _expiry_assert_rejected(fixture)
    # A symlink alias for the private result and artifact envelope is never followed.
    nested = tmp_path / "symlink-result"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    backup = fixture["result_path"].with_name("original-result.json")
    fixture["result_path"].rename(backup)
    fixture["result_path"].symlink_to(backup)
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "symlink-artifact"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    artifact = fixture["artifact"]
    original = artifact.path.with_name("original-envelope.json")
    artifact.path.rename(original)
    artifact.path.symlink_to(original)
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "truncated-artifact-body"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    body = fixture["artifact"].path.parent / "body.json"
    body.chmod(0o600)
    body.write_bytes(b"{}")
    body.chmod(0o600)
    _expiry_assert_rejected(fixture)


def test_expired_candidate_ready_requires_exact_blocked_parent(tmp_path):
    def mutate_parent(name, case, lease):
        with sqlite3.connect(case["state"] / "state.sqlite3") as conn:
            if name == "early-running":
                conn.execute(
                    "UPDATE tasks SET status='running',reason=NULL,active_attempt_id=?,"
                    "lease_epoch=?,run_id=?,run_epoch=?,wait_kind='none',candidate_digest=NULL "
                    "WHERE task_id=?",
                    (lease.attempt_id, lease.epoch, lease.run_id, lease.run_epoch, lease.task_id),
                )
                conn.execute(
                    "UPDATE attempts SET active=1,status='implementing',phase='implement' "
                    "WHERE attempt_id=?",
                    (lease.attempt_id,),
                )
            elif name == "unadmitted-reason":
                conn.execute(
                    "UPDATE tasks SET reason='recovery.candidate_unadmitted' WHERE task_id=?",
                    (lease.task_id,),
                )
            elif name == "pending-json":
                conn.execute(
                    "UPDATE attempts SET pending_json='{}' WHERE attempt_id=?",
                    (lease.attempt_id,),
                )
            else:
                raise AssertionError(name)
    for name in ("early-running", "unadmitted-reason", "pending-json"):
        nested = tmp_path / name
        nested.mkdir(mode=0o700)
        fixture = _expiry_nonpass_fixture(nested)
        mutate_parent(name, fixture["case"], fixture["lease"])
        _expiry_assert_rejected(fixture)
    nested = tmp_path / "outbox"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    _expiry_insert_outbox(fixture["case"], fixture["lease"].attempt_id,
                          fixture["lease"].task_id)
    _expiry_assert_rejected(fixture)


def test_expired_nonpass_beside_review_wait_without_candidate_fails_closed(tmp_path):
    fixture = _expiry_nonpass_fixture(tmp_path, empty=True)
    lease = fixture["lease"]
    with sqlite3.connect(fixture["case"]["state"] / "state.sqlite3") as conn:
        conn.execute(
            "UPDATE tasks SET status='review_wait',wait_kind='review',active_attempt_id=?,"
            "lease_epoch=?,run_id=?,run_epoch=?,candidate_digest=NULL,reason=NULL WHERE task_id=?",
            (lease.attempt_id, lease.epoch, lease.run_id, lease.run_epoch, lease.task_id),
        )
        conn.execute(
            "UPDATE attempts SET active=1,status='whole_body_review',phase='whole_body_review',"
            "result_json=NULL,review_json=NULL WHERE attempt_id=?",
            (lease.attempt_id,),
        )
    _expiry_assert_rejected(fixture)


def test_expired_candidate_ready_requires_exact_source_parent_not_similar_tree(tmp_path):
    fixture = _expiry_nonpass_fixture(tmp_path, extra_parent=True)
    assert fixture["snapshot"].candidate_sha != fixture["case"]["head"]
    _expiry_assert_rejected(fixture)


def test_expired_candidate_ready_process_receipt_bindings_fail_closed(tmp_path):
    variants = []
    variants.append(("no-process", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"].update(processes=[]))))
    variants.append(("request-mismatch", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["observation"].update(
            request_id="gen-foreign"))))
    variants.append(("correlation-mismatch", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["observation"].update(
            correlation_id="generation:foreign"))))
    variants.append(("pid-one", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: (
            v["record"]["processes"][0]["observation"]["identity"].update(pid=1),
            v["record"]["processes"][0]["observation"].update(pgid=1),
            v["record"]["processes"][0]["evidence"]["identity"].update(pid=1),
        ))))
    variants.append(("pid-bool", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: (
            v["record"]["processes"][0]["observation"]["identity"].update(pid=True),
            v["record"]["processes"][0]["observation"].update(pgid=True),
            v["record"]["processes"][0]["evidence"]["identity"].update(pid=True),
        ))))
    variants.append(("waiter-int", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["evidence"].update(
            waiter_observed_exit=1))))
    variants.append(("group-false", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["evidence"].update(
            group_reaped=False))))
    variants.append(("exit-bool", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["evidence"].update(
            exit_code=True))))
    variants.append(("argv-mismatch", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["observation"].update(
            argv_sha256="0" * 64))))
    variants.append(("started-wall-mismatch", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["observation"].update(
            started_wall_seconds=99.0))))
    variants.append(("started-mono-mismatch", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["observation"].update(
            started_monotonic=9.0))))
    variants.append(("candidate-commit-not-parent", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["evidence"].update(
            candidate_sha=f["snapshot"].candidate_sha))))
    variants.append(("reversed-times", lambda f: _expiry_edit_records(
        f["case"], kind="nonpass", mutate=lambda v: v["record"]["processes"][0]["evidence"].update(
            ended_wall_seconds=99.0))))
    variants.append(("process-record-mismatch", lambda f: _expiry_edit_process(
        f["case"], lambda v: v["record"]["evidence"].update(candidate_sha=f["snapshot"].candidate_sha),
        evidence=True)))
    variants.append(("process-record-foreign", lambda f: _expiry_edit_process(
        f["case"], lambda v: v["record"].update(request_id="gen-foreign"), evidence=False)))
    for name, mutate in variants:
        nested = tmp_path / name
        nested.mkdir(mode=0o700)
        fixture = _expiry_nonpass_fixture(nested)
        mutate(fixture)
        _expiry_assert_rejected(fixture)


def test_orphan_candidate_pending_requires_exact_active_review_binding(tmp_path):
    fixture = _expiry_candidate_fixture(tmp_path, "pending")
    case = fixture["case"]
    before = _snapshot(case["state"])
    report = _expiry_public(fixture)
    assert report["model_verified"] is False
    assert report["candidate"] == {"present": True, "accepted": False, "pending": True}
    assert report["outbox"]["present"] is False
    assert report["outcome_counts_by_role"]["builder"]["candidate_pending"] == 1
    assert report["outcome_counts_by_role"]["builder"]["unknown"] == 0
    assert report["failure"] is None
    assert report["reaped"] is True
    assert _snapshot(case["state"]) == before
    envelope = _expiry_recovery(fixture, report)
    assert envelope["recovery_checklist"]["decision"] == "inspection"
    assert envelope["recovery_checklist"]["checkpoints"][0]["outcome"] == "candidate_pending"
    transmission_root = tmp_path / "transmission"
    transmission_root.mkdir(mode=0o700)
    transmission_fixture = _expiry_candidate_fixture(
        transmission_root, "pending", pending_transmission=True)
    transmission_report = _expiry_public(transmission_fixture)
    assert transmission_report["candidate"]["pending"] is True
    assert transmission_report["failure"] is None
    # Exact pending requires every active review binding; any partial/tampered
    # binding fails closed rather than reporting pending review or health.
    variants = []
    variants.append(("wait-kind", {"wait_kind": "none"}, {}))
    variants.append(("candidate-digest-none", {"candidate_digest": None}, {}))
    variants.append(("candidate-digest-other", {"candidate_digest": "sha256:" + "a" * 64}, {}))
    variants.append(("active-attempt-none",
                     {"active_attempt_id": None},
                     {"active": 0, "status": "blocked", "phase": "recover"}))
    variants.append(("attempt-status", {}, {"active": 1, "status": "implementing",
                                             "phase": "implement"}))
    variants.append(("attempt-phase", {}, {"active": 1, "phase": "implement"}))
    variants.append(("outbox-present", {}, {}))
    for name, task_change, attempt_change in variants:
        nested = tmp_path / name
        nested.mkdir(mode=0o700)
        fixture = _expiry_candidate_fixture(nested, "pending")
        with sqlite3.connect(fixture["case"]["state"] / "state.sqlite3") as conn:
            for column, value in task_change.items():
                conn.execute(f"UPDATE tasks SET {column}=? WHERE task_id=?",
                             (value, fixture["lease"].task_id))
            for column, value in attempt_change.items():
                conn.execute(f"UPDATE attempts SET {column}=? WHERE attempt_id=?",
                             (value, fixture["lease"].attempt_id))
        if name == "outbox-present":
            _expiry_insert_outbox(fixture["case"], fixture["lease"].attempt_id,
                                  fixture["lease"].task_id)
        _expiry_assert_rejected(fixture)


def test_orphan_candidate_blocked_and_crash_evidence_is_not_pending(tmp_path):
    expectations = {
        "blocked_recovery": ("unknown", "recovery.candidate_unadmitted"),
        "blocked_budget": ("unknown", "unknown"),
        "blocked_interrupted": ("unknown", "unknown"),
        "crash": ("unknown", "unknown"),
    }
    for mode, (kind, code) in expectations.items():
        nested = tmp_path / mode
        nested.mkdir(mode=0o700)
        fixture = _expiry_candidate_fixture(nested, mode)
        before = _snapshot(fixture["case"]["state"])
        report = _expiry_public(fixture)
        assert report["candidate"] == {"present": True, "accepted": False, "pending": False}
        assert report["model_verified"] is False
        assert report["outbox"]["present"] is False
        assert report["outcome_counts_by_role"]["builder"]["unknown"] == 1
        assert report["outcome_counts_by_role"]["builder"]["candidate_pending"] == 0
        assert report["failure"] == {
            "kind": kind, "code": code, "retry_after_s": None,
        }
        # Reaped is only a process cleanup fact here, never acceptance or health.
        assert report["reaped"] is True
        envelope = _expiry_recovery(fixture, report)
        assert envelope["recovery_checklist"]["decision"] == "unknown-not-ready"
        assert _snapshot(fixture["case"]["state"]) == before
    # Reviewed without full bindings is a tampered acceptance claim, not pending.
    nested = tmp_path / "reviewed"
    nested.mkdir(mode=0o700)
    fixture = _expiry_candidate_fixture(nested, "reviewed")
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "blocked-outbox"
    nested.mkdir(mode=0o700)
    fixture = _expiry_candidate_fixture(nested, "blocked_recovery")
    _expiry_insert_outbox(fixture["case"], fixture["lease"].attempt_id,
                          fixture["lease"].task_id)
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "epoch-mismatch"
    nested.mkdir(mode=0o700)
    fixture = _expiry_candidate_fixture(nested, "pending")
    _expiry_edit_records(
        fixture["case"], kind="candidate",
        mutate=lambda value: value["lease"].update(epoch=value["lease"]["epoch"] + 1))
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "nonpass-lease-epoch"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    _expiry_edit_records(
        fixture["case"], kind="nonpass",
        mutate=lambda value: value["lease"].update(epoch=value["lease"]["epoch"] + 1))
    _expiry_assert_rejected(fixture)


def _expiry_review_fixture(tmp_path: Path):
    fixture = _expiry_candidate_fixture(tmp_path, "pending")
    lease = fixture["lease"]
    request = "gen-" + lease.attempt_id
    spec = fixture["composition"].review_spec(
        "review-" + lease.attempt_id + "-" + "a" * 32,
        digest_json({
            "attempt": lease.attempt_id, "run": lease.run_id,
            "epoch": lease.epoch, "task": lease.task_id,
        }),
        fixture["artifact"].path, Budget(seconds=1.0, steps=2),
    )
    review = GenerationReview(
        fixture["candidate"], fixture["candidate"].candidate_sha,
        "verification_required", "technical:server_error", "0" * 64,
        "unobserved", "unobserved",
        hashlib.sha256(fixture["artifact"].path.read_bytes()).hexdigest(),
        _review_spec_binding(spec),
        str(fixture["case"]["state"] / "composition" / "review" / "unused.json"),
    )
    with NextGenStore(fixture["case"]["state"]) as store:
        store.program().append(lease, "reviewed", review)
    review_directory = (fixture["case"]["state"] / "composition" / "inputs" /
                        (request + ".json.review.provider-calls"))
    _expiry_private_dirs(review_directory)
    with sqlite3.connect(fixture["case"]["state"] / "state.sqlite3") as conn:
        conn.execute(
            "UPDATE tasks SET status='blocked',reason=?,active_attempt_id=NULL,"
            "lease_epoch=0,run_id=NULL,run_epoch=NULL,wait_kind='none',"
            "not_before_wall_seconds=0.0 WHERE task_id=?",
            ("technical:server_error", lease.task_id),
        )
        conn.execute(
            "UPDATE attempts SET active=0,status='blocked',phase='waiting_owner',"
            "result_json=NULL,review_json=NULL WHERE attempt_id=?",
            (lease.attempt_id,),
        )
    fixture["review"] = review
    return fixture


def test_historical_failed_review_candidate_is_not_pending_or_accepted(tmp_path):
    fixture = _expiry_review_fixture(tmp_path)
    before = _snapshot(fixture["case"]["state"])
    report = _expiry_public(fixture)
    assert report["candidate"] == {"present": True, "accepted": False, "pending": False}
    assert report["model_verified"] is False
    assert report["outcome_counts_by_role"]["builder"]["candidate_pending"] == 1
    assert report["outcome_counts_by_role"]["technical"]["nonpass"] == 1
    assert report["outcome_counts_by_role"]["client"]["nonpass"] == 1
    assert report["failure"] == {"kind": "unknown", "code": "unknown", "retry_after_s": None}
    envelope = _expiry_recovery(fixture, report)
    assert envelope["recovery_checklist"]["decision"] == "unknown-not-ready"
    assert _snapshot(fixture["case"]["state"]) == before


def test_recovery_projection_rejects_stale_pending_and_forged_acceptance(tmp_path):
    fixture = _expiry_candidate_fixture(tmp_path, "pending")
    report = _expiry_public(fixture)
    original = copy.deepcopy(report)
    assert project_recovery_checklist(report)["recovery_checklist"]["decision"] == "inspection"
    assert report == original
    corrupted_variants = []
    stale_task = copy.deepcopy(report)
    stale_task["task_status"] = "blocked"
    corrupted_variants.append(stale_task)
    stale_attempt = copy.deepcopy(report)
    stale_attempt["attempt_status"] = "implementing"
    corrupted_variants.append(stale_attempt)
    int_pending = copy.deepcopy(report)
    int_pending["candidate"]["pending"] = 1
    corrupted_variants.append(int_pending)
    missing_present = copy.deepcopy(report)
    missing_present["candidate"]["present"] = False
    corrupted_variants.append(missing_present)
    forged_accepted = copy.deepcopy(report)
    forged_accepted["candidate"]["accepted"] = True
    corrupted_variants.append(forged_accepted)
    for corrupted in corrupted_variants:
        with pytest.raises(ProviderInspectionError) as error:
            project_recovery_checklist(corrupted)
        assert str(error.value) == "provider:recovery_source_invalid"
        assert report == original


def test_orphan_candidate_reserved_deadline_reason_is_not_structural_orphan(tmp_path):
    fixture = _expiry_candidate_fixture(tmp_path, "blocked_recovery")
    _expiry_update_task(fixture["case"], fixture["lease"],
                        reason="generation_deadline_expired")
    _expiry_assert_rejected(fixture)


def test_expired_reserved_nonpass_requires_task_run_and_record_revision_lineage(tmp_path):
    cases = (
        ("task-run-foreign", {"run_id": "run-foreign"}),
        ("task-epoch-foreign", {"run_epoch": 77}),
        ("task-run-null", {"run_id": None, "run_epoch": None}),
    )
    for name, changes in cases:
        nested = tmp_path / name
        nested.mkdir(mode=0o700)
        fixture = _expiry_nonpass_fixture(nested)
        _expiry_update_task(fixture["case"], fixture["lease"], **changes)
        _expiry_assert_rejected(fixture)
    nested = tmp_path / "record-revision"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    _expiry_edit_records(
        fixture["case"], kind="nonpass",
        mutate=lambda value: value["lease"].update(
            task_revision=value["lease"]["task_revision"] + 5),
    )
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "empty-task-run-foreign"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested, empty=True)
    _expiry_update_task(fixture["case"], fixture["lease"], run_id="run-foreign", run_epoch=77)
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "empty-record-revision"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested, empty=True)
    _expiry_edit_records(
        fixture["case"], kind="nonpass",
        mutate=lambda value: value["lease"].update(
            task_revision=value["lease"]["task_revision"] + 5),
    )
    _expiry_assert_rejected(fixture)


def test_pending_transmission_requires_full_recovered_run_correlation_binding(tmp_path):
    negative_cases = (
        ("foreign-correlation", {"correlation_id": "sha256:" + "f" * 64}),
        ("foreign-run", {"run_id": "run-foreign"}),
        ("foreign-epoch", {"run_epoch": 77}),
        ("foreign-lease-epoch", {"lease_epoch": 77}),
    )
    for name, updates in negative_cases:
        nested = tmp_path / name
        nested.mkdir(mode=0o700)
        fixture = _expiry_candidate_fixture(nested, "pending", pending_transmission=True)
        _expiry_set_pending_transmission(fixture, **updates)
        _expiry_assert_rejected(fixture)
    # Recovered review lineage: task run may be the current review owner run
    # while attempt.run remains the builder run; both are actual stored lineage.
    nested = tmp_path / "recovered-current-run"
    nested.mkdir(mode=0o700)
    fixture = _expiry_candidate_fixture(nested, "pending", pending_transmission=True)
    _expiry_update_task(fixture["case"], fixture["lease"],
                        run_id="run-review-2", run_epoch=7)
    _expiry_set_pending_transmission(fixture, run_id="run-review-2", run_epoch=7)
    report = _expiry_public(fixture)
    assert report["candidate"] == {"present": True, "accepted": False, "pending": True}
    assert report["model_verified"] is False
    assert report["outcome_counts_by_role"]["builder"]["candidate_pending"] == 1
    # The same recovered task with a foreign transmission run still fails.
    nested = tmp_path / "recovered-foreign-run"
    nested.mkdir(mode=0o700)
    fixture = _expiry_candidate_fixture(nested, "pending", pending_transmission=True)
    _expiry_update_task(fixture["case"], fixture["lease"],
                        run_id="run-review-2", run_epoch=7)
    _expiry_set_pending_transmission(fixture, run_id="run-foreign", run_epoch=77)
    _expiry_assert_rejected(fixture)
    # Base recover() clears task.run/run_epoch and records recovery.interrupted;
    # the saved pending transmission still binds the builder attempt run.
    nested = tmp_path / "recovered-cleared-task-run"
    nested.mkdir(mode=0o700)
    fixture = _expiry_candidate_fixture(nested, "pending", pending_transmission=True)
    _expiry_update_task(fixture["case"], fixture["lease"],
                        run_id=None, run_epoch=None, reason="recovery.interrupted")
    report = _expiry_public(fixture)
    assert report["candidate"] == {"present": True, "accepted": False, "pending": True}
    assert report["model_verified"] is False
    assert report["outcome_counts_by_role"]["builder"]["candidate_pending"] == 1
    # A task run_epoch without a task run_id is not a paired lineage.
    nested = tmp_path / "unpaired-task-run"
    nested.mkdir(mode=0o700)
    fixture = _expiry_candidate_fixture(nested, "pending", pending_transmission=True)
    _expiry_update_task(fixture["case"], fixture["lease"], run_id=None)
    _expiry_assert_rejected(fixture)


def test_expired_candidate_ready_requires_registered_builder_and_both_process_sidecars(tmp_path):
    valid_root = tmp_path / "valid"
    valid_root.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(valid_root)
    report = _expiry_public(fixture)
    assert report["candidate"] == {"present": False, "accepted": False, "pending": False}
    assert report["model_verified"] is False and report["reaped"] is True
    assert report["failure"] == {
        "kind": "unknown", "code": "generation_deadline_expired", "retry_after_s": None,
    }
    for name, identity in (
        ("unregistered-pid", ProcessIdentity(888888, "1")),
        ("unregistered-start", ProcessIdentity(999999, "2")),
    ):
        nested = tmp_path / name
        nested.mkdir(mode=0o700)
        fixture = _expiry_nonpass_fixture(nested, process_identity=identity)
        _expiry_assert_rejected(fixture)
    for name, observation, evidence in (
        ("missing-observation", False, True),
        ("missing-evidence", True, False),
        ("missing-both-process-sidecars", False, False),
    ):
        nested = tmp_path / name
        nested.mkdir(mode=0o700)
        fixture = _expiry_nonpass_fixture(
            nested, include_observation=observation, include_evidence=evidence)
        _expiry_assert_rejected(fixture)


def test_expired_candidate_ready_rejects_noncanonical_result_path_spelling(tmp_path):
    fixture = _expiry_nonpass_fixture(tmp_path)
    expected = fixture["result_path"]
    assert _expiry_public(fixture)["failure"] == {
        "kind": "unknown", "code": "generation_deadline_expired", "retry_after_s": None,
    }
    raw_path = str(expected.parent) + "/./" + expected.name
    assert raw_path != str(expected) and Path(raw_path) == expected
    _expiry_edit_records(
        fixture["case"], kind="nonpass",
        mutate=lambda value: value["record"].update(result_path=raw_path),
    )
    _expiry_assert_rejected(fixture)


def test_rehashed_boolean_schema_version_is_rejected_without_boolean_flag_loss(tmp_path):
    nested = tmp_path / "outer-schema"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    _expiry_edit_records(
        fixture["case"], kind="nonpass",
        mutate=lambda value: value.update(schema_version=True),
    )
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "embedded-schema"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    _expiry_edit_records(
        fixture["case"], kind="nonpass",
        mutate=lambda value: value["record"]["processes"][0]["observation"].update(
            schema_version=True),
    )
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "sidecar-observation-schema"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    _expiry_edit_process(
        fixture["case"],
        lambda value: value["record"].update(schema_version=True),
        evidence=False,
    )
    _expiry_assert_rejected(fixture)
    nested = tmp_path / "candidate-schema"
    nested.mkdir(mode=0o700)
    fixture = _expiry_candidate_fixture(nested, "pending")
    _expiry_edit_records(
        fixture["case"], kind="candidate",
        mutate=lambda value: value["record"]["candidate"].update(schema_version=True),
    )
    _expiry_assert_rejected(fixture)
    # Real integer schema_version=1 records still work with boolean flags intact.
    nested = tmp_path / "integer-schema-valid"
    nested.mkdir(mode=0o700)
    fixture = _expiry_nonpass_fixture(nested)
    report = _expiry_public(fixture)
    assert report["candidate"] == {"present": False, "accepted": False, "pending": False}
    assert report["model_verified"] is False


def test_owner_two_argument_typed_records_compatibility_preserved(tmp_path):
    fixture = _expiry_candidate_fixture(tmp_path, "pending")
    case = fixture["case"]
    current = provider_inspection._read_main_state(
        case["state"], fixture["composition"], case["binding"])
    records = provider_inspection._read_records(case["state"], current["attempt"])
    execution, review, nonpass, reservations, observations, evidence = \
        provider_inspection._typed_records(records, current["task"])
    assert execution is not None and execution.candidate == fixture["candidate"]
    assert review is None and nonpass is None
    assert reservations == [] and observations == [] and evidence == []
    # The full inspection path still supplies the attempt/generation context and
    # gets the same typed result without breaking the two-argument owner helper.
    assert _expiry_public(fixture)["candidate"]["pending"] is True


@pytest.mark.parametrize("extra", [(), ("--recovery",)], ids=["inspect", "recovery-inspect"])
def test_inspect_rejects_malformed_decision_ref_before_state_or_live_eligibility(
        tmp_path, monkeypatch, extra):
    case = _case(tmp_path)
    _planned(case)
    before = _snapshot(case["state"])
    invalid_ref = "owner:one-time-live:bad suffix https://provider.invalid/v1 ack-canary"
    body = json.loads(case["composition"].read_bytes())
    body["decision_ref"] = invalid_ref
    case["composition"].write_bytes(canonical(body))
    case["composition"].chmod(0o600)
    counters = {
        "composition_reads": 0, "other_reads": 0, "route_loads": 0,
        "clean_binding": 0, "inspect_state": 0, "cred_check": 0,
        "cred_read": 0, "ack_consume": 0, "socket_attempts": 0,
    }
    original_read = provider_cli.read_private_json

    def read_spy(path):
        if str(path) == str(case["composition"]):
            counters["composition_reads"] += 1
        else:
            counters["other_reads"] += 1
        return original_read(path)

    def forbidden(label):
        def reject(*_args, **_kwargs):
            counters[label] += 1
            raise AssertionError("inspection reached a forbidden edge before decision ref validation: " + label)
        return reject

    monkeypatch.setattr(provider_cli, "read_private_json", read_spy)
    monkeypatch.setattr(provider_cli, "load_provider_routes", forbidden("route_loads"))
    monkeypatch.setattr(provider_cli, "_clean_binding", forbidden("clean_binding"))
    monkeypatch.setattr(provider_cli, "inspect_provider_state", forbidden("inspect_state"))
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime._check_secret_reference", forbidden("cred_check"))
    monkeypatch.setattr("sqwidix.nextgen_provider_runtime.read_secret_file", forbidden("cred_read"))
    monkeypatch.setattr(provider_cli, "_consume_live_ack", forbidden("ack_consume"))
    monkeypatch.setattr("socket.socket", forbidden("socket_attempts"))
    rc, out, err = _inspect(case, *extra)
    assert rc == 2 and out == ""
    assert err == canonical({"error": "provider:decision_ref"}).decode("utf-8") + "\n"
    for forbidden_text in (invalid_ref, "provider.invalid", "ack-canary", "bad suffix",
                           str(case["composition"]), str(case["harness"]), str(case["state"])):
        assert forbidden_text not in err
    assert counters == {
        "composition_reads": 1, "other_reads": 0, "route_loads": 0,
        "clean_binding": 0, "inspect_state": 0, "cred_check": 0,
        "cred_read": 0, "ack_consume": 0, "socket_attempts": 0,
    }
    assert _snapshot(case["state"]) == before
    assert not (case["state"] / "live-acks").exists()
