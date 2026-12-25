"""Offline read-only inspection tests; all providers are loopback fixtures."""
from __future__ import annotations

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

from sqwidix.model import ModelUnavailable
from sqwidix.nextgen_policy import NextGenPolicy, PinnedStateDirectory
from sqwidix.nextgen_provider_adapter import provider_grant, provider_intent
from sqwidix.nextgen_provider_cli import _composition, main
from sqwidix.nextgen_provider_inspection import INSPECTION_FORMAT, ProviderInspectionError
import sqwidix.nextgen_provider_inspection as provider_inspection
from sqwidix.nextgen_review_models import canonical
from sqwidix.nextgen_store import NextGenStore
from test_nextgen_provider_composition import LoopbackProvider, case_files, invoke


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


def _inspect(case):
    before, stdout, stderr = None, string_io.StringIO(), string_io.StringIO()
    args = ["inspect-once", "--composition", str(case["composition"]),
            "--harness-config", str(case["harness"]), "--state-dir", str(case["state"])]
    before = main(args, stdout=stdout, stderr=stderr)
    return before, stdout.getvalue(), stderr.getvalue()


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


def _failed_builder_case(tmp_path: Path):
    with LoopbackProvider("auth") as provider:
        case = case_files(tmp_path, provider)
        rc, _out, err, _args = invoke(case, "run-offline")
        assert rc == 0, err
        assert provider.calls
    return case


def test_sealed_typed_503_retry_and_response_metadata_are_projected_not_health(tmp_path):
    case = _failed_builder_case(tmp_path)

    def server_failure(record, _receipt):
        record.update(
            kind="server_error", http_status=503, retry_after_seconds=10.0,
            usage_uncertain=True, response_field_observed=True,
            retry_eligibility="owner_reconcile_and_new_ack_required", retry_after_hint_only=True,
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
