"""Real private-Git owner integration regressions; no external provider access."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

import sqwidix.nextgen_owner_integration as owner
import sqwidix.nextgen_provider_cli as provider_cli
from sqwidix.nextgen_program_store import CandidateRef
from sqwidix.nextgen_review_artifact import ReviewArtifact, ReviewError
from sqwidix.nextgen_review_models import canonical
from sqwidix.nextgen_store import NextGenStore
from sqwidix.nextgen_work import TaskStatus
from test_nextgen_provider_composition import LoopbackProvider, case_files, git, invoke


TARGET = "harness/tests/nextgen_provider_live_example.txt"
ARTIFICIAL_CONTENT = "accepted30byte artificial target\n"


def _run_offline(case):
    rc, out, err, _args = invoke(case, "run-offline")
    assert rc == 0, err
    result = json.loads(out)
    assert result["receipt"]["final_disposition"] == "detached-reviewed-not-integrated"
    assert result["receipt"]["candidate_sha"] != case["head"]
    with NextGenStore(case["state"], readonly=True) as store:
        deliveries = store.outbox(pending_only=False)
        assert len(deliveries) == 1
        assert store.task("provider-task").status is TaskStatus.REVIEWED
        delivery = deliveries[0]
    candidate = CandidateRef.from_dict(delivery.payload["candidate_ref"])
    artifact = ReviewArtifact(Path(candidate.artifact_path)).validated_read()
    assert artifact.candidate.candidate_sha == candidate.candidate_sha
    case.update(candidate=candidate, artifact=artifact, delivery=delivery,
                run_receipt=result["receipt"], provider_receipt_path=Path(result["receipt_path"]),
                loopback_calls=len(case["provider"].calls))
    return case


@pytest.fixture
def accepted(tmp_path):
    previous_umask = os.umask(0o022)
    try:
        with LoopbackProvider() as provider:
            case = case_files(tmp_path, provider, seconds=30.0, content=ARTIFICIAL_CONTENT)
            case["provider"] = provider
            # Owner application also rejects a checked-out group-writable target.
            case["source"].chmod(0o700)
            home = tmp_path / "fresh-home"
            home.mkdir(mode=0o700)
            case["home"] = home
            yield _run_offline(case)
    finally:
        os.umask(previous_umask)


def _argv(case, *, destination=None, branch=None, apply=False):
    args = ["integrate-once", "--composition", str(case["composition"]),
            "--harness-config", str(case["harness"]), "--state-dir", str(case["state"]),
            "--destination", str(case["source"] if destination is None else destination),
            "--branch", case["body"]["branch"] if branch is None else branch]
    if apply:
        args.append("--apply")
    return args


def _env(case):
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(case["home"]),
        "XDG_CACHE_HOME": str(case["home"] / "cache"),
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }


def _public(case, args, *, timeout=30):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "sqwidix.nextgen_provider_cli", *args],
        cwd=Path(__file__).parents[1], env=_env(case), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    assert "offline-test-value" not in result.stdout + result.stderr
    return result


def _local(case, args):
    stdout, stderr = io.StringIO(), io.StringIO()
    rc = provider_cli.main(args, stdout=stdout, stderr=stderr)
    assert "offline-test-value" not in stdout.getvalue() + stderr.getvalue()
    return rc, stdout.getvalue(), stderr.getvalue()


def _typed_error(result):
    assert result.returncode == 2, result.stdout + result.stderr
    assert not result.stdout
    value = json.loads(result.stderr)
    assert set(value) == {"error"} and value["error"]
    assert "offline-test-value" not in value["error"]
    return value["error"]


def _state_fingerprint(case):
    root = case["state"]
    result = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "owner-integration" in path.relative_to(root).parts:
            continue
        result[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _artifact_fingerprint(case):
    envelope = Path(case["candidate"].artifact_path)
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(envelope.parent.iterdir()) if path.is_file()}


def _assert_unapplied(case, state_before):
    assert _state_fingerprint(case) == state_before
    assert git(case["source"], "rev-parse", "HEAD") == case["head"]
    assert git(case["source"], "rev-parse", "HEAD^{tree}") == case["tree"]
    assert not (case["source"] / TARGET).exists()
    assert not (case["state"] / "owner-integration").exists()
    assert len(case["provider"].calls) == case["loopback_calls"]


def _outbox_snapshot(case):
    with NextGenStore(case["state"], readonly=True) as store:
        rows = store.outbox(pending_only=False)
        return [asdict(item) for item in rows], store.task("provider-task").to_dict()


def test_public_help_and_no_apply_are_strictly_read_only(accepted):
    case = accepted
    help_result = _public(case, ["--help"])
    assert help_result.returncode == 0
    assert "integrate-once" in help_result.stdout
    assert help_result.stdout.count("integrate-once") >= 2
    state_before = _state_fingerprint(case)
    outbox_before = _outbox_snapshot(case)

    result = _public(case, _argv(case))
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["decision"] == "requires_owner_apply"
    assert report["requires_owner_apply"] is True
    assert report["integrated"] is False
    assert report["provider_calls"] == 0
    assert report["model_verified"] is False
    assert report["owner_identity_cryptographically_verified"] is False
    assert report["receipt"] is None and report["receipt_path"] is None
    assert report.keys() >= {
        "candidate_ref", "candidate_diff_sha256", "config_digest", "source", "destination",
        "fast_forward", "review", "target",
    }
    candidate = case["candidate"]
    composition = provider_cli._composition(case["composition"], case["harness"])
    current = owner._read_main_state(case["state"], composition, case["binding"])
    records = owner._read_records(case["state"], current["attempt"])
    _execution, review, _nonpass, _reservations, _observations, _processes = owner._typed_records(
        records, current["task"])
    assert report["candidate_ref"] == candidate.to_dict()
    assert report["candidate_diff_sha256"] == hashlib.sha256(case["artifact"].candidate.diff).hexdigest()
    assert report["config_digest"] == composition.config_digest
    assert report["source"] == {
        "head_sha": case["head"], "tree_sha": case["tree"],
        "branch": case["body"]["branch"], "status_clean": True,
    }
    assert report["destination"] == {
        "repository": str(case["source"]), "branch": case["body"]["branch"],
    }
    assert report["fast_forward"] == {
        "eligible": True,
        "evaluated_at": "admission",
        "basis": "source-head-matches-reviewed-parent",
        "direct_parent_verified": True,
        "single_commit_verified": True,
        "base_tree_verified": True,
        "candidate_tree_verified": True,
        "changed_paths": [TARGET],
    }
    assert report["review"] == {
        "verdict": "accepted",
        "result_sha256": review.result_sha256,
        "artifact_sha256": review.artifact_sha256,
        "input_sha256": candidate.input_sha256,
        "body_sha256": candidate.body_sha256,
        "tail_sha256": candidate.tail_sha256,
        "roles": [
            {"role": "technical", "session_id": review.technical_session_id},
            {"role": "client", "session_id": review.client_session_id},
        ],
    }
    target_entry = next(item for item in case["artifact"].candidate.files if item["path"] == TARGET)
    target_bytes = ARTIFICIAL_CONTENT.encode()
    assert report["target"] == {
        "path": TARGET,
        "git_mode": target_entry["git_mode"],
        "blob_oid": target_entry["blob_oid"],
        "sha256": hashlib.sha256(target_bytes).hexdigest(),
        "bytes": len(target_bytes),
    }
    assert report["outbox"] == {
        "delivery_id": case["delivery"].delivery_id,
        "payload_digest": case["delivery"].payload_digest,
        "status": "pending",
        "historical_integration": "pending-separate-integrator",
        "historical_disposition": "detached-reviewed-not-integrated",
        "mutated_by_owner_integration": False,
    }
    _assert_unapplied(case, state_before)
    assert _outbox_snapshot(case) == outbox_before

    ack = _public(case, _argv(case, apply=True) + ["--live-ack", str(case["composition"])])
    assert _typed_error(ack) == "owner:live_ack_forbidden"
    resume = _public(case, _argv(case, apply=True) + ["--resume"])
    assert _typed_error(resume) == "owner:resume_forbidden"
    _assert_unapplied(case, state_before)
    assert _outbox_snapshot(case) == outbox_before


def test_apply_is_exact_fast_forward_with_immutable_history_and_safe_replay(accepted):
    case = accepted
    state_before = _state_fingerprint(case)
    artifact_before = _artifact_fingerprint(case)
    outbox_before = _outbox_snapshot(case)
    commits_before = int(git(case["source"], "rev-list", "--count", "HEAD"))

    result = _public(case, _argv(case, apply=True))
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["decision"] == "owner-applied"
    assert report["integrated"] is True and report["requires_owner_apply"] is False
    assert report["model_verified"] is False and report["provider_calls"] == 0
    candidate = case["candidate"]
    expected_tree = case["artifact"].candidate.tree_sha
    assert git(case["source"], "rev-parse", "HEAD") == candidate.candidate_sha
    assert git(case["source"], "rev-parse", "HEAD^{tree}") == expected_tree
    assert git(case["source"], "symbolic-ref", "--quiet", "--short", "HEAD") == case["body"]["branch"]
    assert int(git(case["source"], "rev-list", "--count", "HEAD")) == commits_before + 1
    assert git(case["source"], "rev-list", "--parents", "-n", "1", "HEAD").split()[1:] == [case["head"]]
    assert git(case["source"], "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching") == ""
    target = case["source"] / TARGET
    assert target.read_bytes() == ARTIFICIAL_CONTENT.encode()
    target_entry = next(item for item in case["artifact"].candidate.files if item["path"] == TARGET)
    assert git(case["source"], "rev-parse", "HEAD:" + TARGET) == target_entry["blob_oid"]
    assert hashlib.sha256(target.read_bytes()).hexdigest() == report["receipt"]["target"]["sha256"]
    assert report["receipt"]["target"]["blob_oid"] == target_entry["blob_oid"]
    assert report["receipt"]["commit_delta"] == 1
    assert report["receipt"]["changed_paths"] == [TARGET]

    receipt_path = Path(report["receipt_path"])
    assert receipt_path == case["state"] / "owner-integration" / (candidate.candidate_sha + ".json")
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(receipt_path.parent.stat().st_mode) == 0o700
    saved_raw = receipt_path.read_bytes()
    saved = json.loads(saved_raw)
    assert saved_raw == canonical(saved)
    assert saved == report["receipt"]
    assert hashlib.sha256(saved_raw).hexdigest() == report["receipt_sha256"]
    assert saved["format"] == "nextgen.owner-integration-outcome.v1"
    assert saved["status"] == "owner-applied"
    assert saved["operator_gesture"] == "integrate-once --apply"
    assert saved["provider_live_ack"] == "not-read-not-used"
    assert saved["model_verified"] is False
    assert saved["before"]["head_sha"] == case["head"]
    assert saved["after"]["head_sha"] == candidate.candidate_sha
    assert saved["after"]["tree_sha"] == expected_tree
    assert saved["candidate_ref"] == candidate.to_dict()
    assert saved["review"]["result_sha256"] == case["run_receipt"]["review_result_sha256"]
    assert saved["review"]["input_sha256"] == candidate.input_sha256
    assert _state_fingerprint(case) == state_before
    assert _artifact_fingerprint(case) == artifact_before
    assert _outbox_snapshot(case) == outbox_before
    assert len(case["provider"].calls) == case["loopback_calls"]

    # Exact replay is evidence-only and cannot duplicate the Git or SQL effect.
    replay = _public(case, _argv(case, apply=True))
    assert replay.returncode == 0, replay.stderr
    repeated = json.loads(replay.stdout)
    assert repeated["decision"] == "already-owner-applied"
    assert repeated["receipt_sha256"] == report["receipt_sha256"]
    assert repeated["receipt"] == saved
    assert receipt_path.read_bytes() == saved_raw
    assert _outbox_snapshot(case) == outbox_before
    assert _state_fingerprint(case) == state_before
    assert int(git(case["source"], "rev-list", "--count", "HEAD")) == commits_before + 1

    read_only_replay = _public(case, _argv(case))
    assert read_only_replay.returncode == 0
    assert json.loads(read_only_replay.stdout)["decision"] == "already-owner-applied"


def test_owner_destination_dirty_and_ack_rejections_have_no_effects(accepted):
    case = accepted
    state_before = _state_fingerprint(case)
    outbox_before = _outbox_snapshot(case)
    scenarios = [
        ("main", case["body"]["branch"]),
        (str(case["source"].parent), case["body"]["branch"]),
        (str(case["source"]), "main"),
        (str(case["source"]), "impl/nextgen-other-owner-branch"),
    ]
    for destination, branch in scenarios:
        for apply in (False, True):
            result = _public(case, _argv(case, destination=destination, branch=branch, apply=apply))
            assert result.returncode == 2
            assert json.loads(result.stderr)["error"].startswith("owner:")
            _assert_unapplied(case, state_before)

    symlink = case["source"].parent / "borrowed-destination"
    symlink.symlink_to(case["source"], target_is_directory=True)
    for apply in (False, True):
        result = _public(case, _argv(case, destination=str(symlink), apply=apply))
        assert _typed_error(result) == "owner:destination_mismatch"
        _assert_unapplied(case, state_before)

    untracked = case["source"] / "owner-integration-untracked.tmp"
    for apply in (False, True):
        untracked.write_text("owned private dirty fixture\n")
        result = _public(case, _argv(case, apply=apply))
        assert _typed_error(result) == "owner:source_branch_or_dirty"
        untracked.unlink()
        _assert_unapplied(case, state_before)

    outside = case["source"].parent / "outside-owner-target"
    outside.write_text("must remain unchanged\n")
    target = case["source"] / TARGET
    for apply in (False, True):
        target.symlink_to(outside)
        result = _public(case, _argv(case, apply=apply))
        assert result.returncode == 2
        target.unlink()
        assert outside.read_text() == "must remain unchanged\n"
        _assert_unapplied(case, state_before)
    assert _outbox_snapshot(case) == outbox_before

    case["source"].chmod(0o775)
    for apply in (False, True):
        result = _public(case, _argv(case, apply=apply))
        assert _typed_error(result) == "owner:destination_shared_directory"
        _assert_unapplied(case, state_before)
    case["source"].chmod(0o700)
    _assert_unapplied(case, state_before)

    for apply in (False, True):
        unknown = _public(case, _argv(case, apply=apply) + ["--unexpected-owner-field"])
        assert unknown.returncode == 2
        assert "unrecognized arguments" in unknown.stderr
        _assert_unapplied(case, state_before)


def test_wrong_source_head_and_tampered_outbox_fail_closed(accepted):
    case = accepted
    other = case["source"] / "owner-source-moved.txt"
    other.write_text("owner fixture moved independently\n")
    git(case["source"], "add", other.name)
    from test_nextgen_provider_composition import commit
    commit(case["source"], "independent source movement")
    moved_head = git(case["source"], "rev-parse", "HEAD")
    assert moved_head != case["head"]
    state_before = _state_fingerprint(case)
    for apply in (False, True):
        result = _public(case, _argv(case, apply=apply))
        assert _typed_error(result) == "owner:source_base_mismatch"
        assert git(case["source"], "rev-parse", "HEAD") == moved_head
        assert _state_fingerprint(case) == state_before
        assert not (case["state"] / "owner-integration").exists()

    database = case["state"] / "state.sqlite3"
    connection = sqlite3.connect(database)
    try:
        row = connection.execute("SELECT payload_json FROM outbox").fetchone()
        payload = json.loads(row[0])
        payload["integration"] = "not-a-reviewed-handoff"
        connection.execute("UPDATE outbox SET payload_json=? WHERE delivery_id=?",
                           (canonical(payload).decode(), case["delivery"].delivery_id))
        connection.commit()
    finally:
        connection.close()
    tampered_state = _state_fingerprint(case)
    for apply in (False, True):
        rejected = _public(case, _argv(case, apply=apply))
        assert _typed_error(rejected) == "provider:state_lineage"
        assert git(case["source"], "rev-parse", "HEAD") == moved_head
        assert _state_fingerprint(case) == tampered_state
        assert not (case["state"] / "owner-integration").exists()


def test_tampered_artifact_and_candidate_graph_fail_before_git(accepted, monkeypatch):
    case = accepted
    state_before = _state_fingerprint(case)
    original_direct_parent = owner._direct_parent
    calls = 0

    def multiple_parents(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise ReviewError("candidate_must_have_exactly_one_parent")

    monkeypatch.setattr(owner, "_direct_parent", multiple_parents)
    for apply in (False, True):
        rc, out, err = _local(case, _argv(case, apply=apply))
        assert rc == 2 and not out
        assert json.loads(err)["error"] == "candidate_must_have_exactly_one_parent"
        _assert_unapplied(case, state_before)
    assert calls == 2
    monkeypatch.setattr(owner, "_direct_parent", original_direct_parent)

    body = Path(case["candidate"].artifact_path).parent / "body.json"
    original = body.read_bytes()
    body.chmod(0o600)
    body.write_bytes(original + b" ")
    body.chmod(0o400)
    tampered_state = _state_fingerprint(case)
    for apply in (False, True):
        result = _public(case, _argv(case, apply=apply))
        assert result.returncode == 2
        assert body.read_bytes() == original + b" "
        assert _state_fingerprint(case) == tampered_state
        assert git(case["source"], "rev-parse", "HEAD") == case["head"]
        assert not (case["source"] / TARGET).exists()


def test_merge_refusal_without_mutation_has_no_receipt(accepted, monkeypatch):
    case = accepted
    state_before = _state_fingerprint(case)
    real_git = owner._git

    def fail_merge(root, *args, **kwargs):
        if args and args[0] == "merge":
            raise ReviewError("git_validation_failed")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(owner, "_git", fail_merge)
    rc, out, err = _local(case, _argv(case, apply=True))
    assert rc == 2 and not out
    assert json.loads(err)["error"] == "owner:git_merge_failed"
    _assert_unapplied(case, state_before)


def test_merge_error_after_real_fast_forward_is_unconfirmed_not_rolled_back(accepted, monkeypatch):
    case = accepted
    state_before = _state_fingerprint(case)
    outbox_before = _outbox_snapshot(case)
    real_git = owner._git

    def fail_after_merge(root, *args, **kwargs):
        if args and args[0] == "merge":
            real_git(root, *args, **kwargs)
            raise ReviewError("forced_merge_exit")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(owner, "_git", fail_after_merge)
    rc, out, err = _local(case, _argv(case, apply=True))
    assert rc == 2 and not err
    report = json.loads(out)
    assert report["decision"] == "applied_receipt_unconfirmed"
    assert report["integrated"] is False
    assert report["receipt"]["status"] == "applied_receipt_unconfirmed"
    assert report["receipt"]["verification_error"] == "forced_merge_exit"
    assert report["receipt"]["after"]["head_sha"] == case["candidate"].candidate_sha
    assert Path(report["receipt_path"]).is_file()
    assert git(case["source"], "rev-parse", "HEAD") == case["candidate"].candidate_sha
    assert (case["source"] / TARGET).read_bytes() == ARTIFICIAL_CONTENT.encode()
    assert _outbox_snapshot(case) == outbox_before
    assert _state_fingerprint(case) == state_before

    # An UNKNOWN receipt never upgrades itself to clean success on replay.
    state_with_unknown = _state_fingerprint(case)
    receipt_bytes = Path(report["receipt_path"]).read_bytes()
    replay = _public(case, _argv(case, apply=True))
    assert _typed_error(replay) == "owner:receipt_mismatch"
    assert Path(report["receipt_path"]).read_bytes() == receipt_bytes
    assert _state_fingerprint(case) == state_with_unknown
    assert git(case["source"], "rev-parse", "HEAD") == case["candidate"].candidate_sha
    assert _outbox_snapshot(case) == outbox_before


def test_receipt_write_failure_is_unconfirmed_and_never_imputed(accepted, monkeypatch):
    case = accepted
    outbox_before = _outbox_snapshot(case)

    def fail_writer(*args, **kwargs):
        raise OSError("private synthetic writer failure must not escape")

    monkeypatch.setattr(owner, "atomic_write_bytes", fail_writer)
    rc, out, err = _local(case, _argv(case, apply=True))
    assert rc == 2 and not err
    assert "private synthetic writer failure" not in out + err
    report = json.loads(out)
    assert report["decision"] == "applied_receipt_unconfirmed"
    assert report["receipt_path"] is None
    assert report["receipt_error"] == "owner:receipt_write_failed"
    assert report["receipt"]["after"]["head_sha"] == case["candidate"].candidate_sha
    assert git(case["source"], "rev-parse", "HEAD") == case["candidate"].candidate_sha
    assert (case["source"] / TARGET).read_bytes() == ARTIFICIAL_CONTENT.encode()
    assert not (case["state"] / "owner-integration" / (case["candidate"].candidate_sha + ".json")).exists()
    assert stat.S_IMODE((case["state"] / "owner-integration").stat().st_mode) == 0o700
    assert _outbox_snapshot(case) == outbox_before

    replay = _public(case, _argv(case, apply=True))
    assert _typed_error(replay) == "owner:integration_unconfirmed_receipt_missing"
    assert git(case["source"], "rev-parse", "HEAD") == case["candidate"].candidate_sha
    assert _outbox_snapshot(case) == outbox_before


def test_postverification_failure_and_receipt_tampering_fail_closed(accepted, monkeypatch):
    case = accepted
    outbox_before = _outbox_snapshot(case)

    def fail_verification(_prepared):
        raise ReviewError("forced_postverification_failure")

    monkeypatch.setattr(owner, "_verify_applied", fail_verification)
    rc, out, err = _local(case, _argv(case, apply=True))
    assert rc == 2 and not err
    report = json.loads(out)
    assert report["decision"] == "applied_receipt_unconfirmed"
    assert report["receipt"]["verification_error"] == "forced_postverification_failure"
    assert report["receipt"]["git_and_target_identity_verified"] is False
    assert Path(report["receipt_path"]).is_file()
    assert git(case["source"], "rev-parse", "HEAD") == case["candidate"].candidate_sha
    assert _outbox_snapshot(case) == outbox_before

    path = Path(report["receipt_path"])
    path.write_bytes(canonical({**report["receipt"], "status": "owner-applied"}))
    mismatched = path.read_bytes()
    replay = _public(case, _argv(case, apply=True))
    assert _typed_error(replay) == "owner:receipt_mismatch"
    assert path.read_bytes() == mismatched
    path.write_bytes(b'{"format":')
    truncated = path.read_bytes()
    replay = _public(case, _argv(case, apply=True))
    assert _typed_error(replay) == "owner:receipt_invalid"
    assert path.read_bytes() == truncated
    assert git(case["source"], "rev-parse", "HEAD") == case["candidate"].candidate_sha
    assert _outbox_snapshot(case) == outbox_before


def test_real_nonaccepted_review_cannot_be_owner_applied(tmp_path):
    previous_umask = os.umask(0o022)
    try:
        with LoopbackProvider("review-auth") as provider:
            case = case_files(tmp_path, provider, seconds=30.0, content=ARTIFICIAL_CONTENT)
            case["provider"] = provider
            case["source"].chmod(0o700)
            home = tmp_path / "fresh-home"
            home.mkdir(mode=0o700)
            case["home"] = home
            rc, out, err, _args = invoke(case, "run-offline")
            assert rc == 0, err
            result = json.loads(out)
            assert result["receipt"]["final_disposition"] == "nonpass-not-integrated"
            with NextGenStore(case["state"], readonly=True) as store:
                assert store.outbox(pending_only=False) == []
            case["loopback_calls"] = len(provider.calls)
            state_before = _state_fingerprint(case)
            for apply in (False, True):
                rejected = _public(case, _argv(case, apply=apply))
                assert _typed_error(rejected) == "owner:accepted_review_required"
                _assert_unapplied(case, state_before)
                with NextGenStore(case["state"], readonly=True) as store:
                    assert store.outbox(pending_only=False) == []
    finally:
        os.umask(previous_umask)
