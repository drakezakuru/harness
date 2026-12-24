"""Offline read-only inspection tests; all providers are loopback fixtures."""
from __future__ import annotations

import base64
import hashlib
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import io as string_io

from sqwidix.model import ModelUnavailable
from sqwidix.nextgen_policy import NextGenPolicy
from sqwidix.nextgen_provider_adapter import provider_grant, provider_intent
from sqwidix.nextgen_provider_cli import _composition, main
from sqwidix.nextgen_provider_inspection import INSPECTION_FORMAT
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
    # Generic failed-executor evidence cannot recover this synthetic exception.
    text = json.dumps(report, sort_keys=True)
    assert "Retry-After" not in text and "17.0" not in text and "503" not in text
    _assert_public_json(case, out)
    assert "invalid_api_key" not in out and str(synthetic) not in out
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
