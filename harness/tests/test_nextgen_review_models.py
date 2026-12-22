"""Local contract tests for typed outcomes; no providers or external state."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from sqwidix.nextgen_review_models import (
    SCHEMA,
    Budget,
    BudgetObservation,
    CheckObservation,
    Finding,
    PipelineResult,
    ReviewAttempt,
    ReviewDecision,
    ReviewError,
    ReviewerProfile,
    RouteIdentity,
    mapping,
    new_session_id,
    persist_result,
    read_result,
    safe_id,
)


def test_budget_has_time_steps_and_cycles_only():
    budget = Budget(seconds=3.5, steps=7, cycles=2)
    assert budget.seconds == 3.5
    assert "tokens" not in budget.__dataclass_fields__
    for value in ({"seconds": 0, "steps": 1, "cycles": 1}, {"seconds": 3, "steps": True, "cycles": 1},
                  {"seconds": 3, "steps": 1, "cycles": 0}, {"seconds": float("inf"), "steps": 1, "cycles": 1}):
        with pytest.raises(ValueError):
            Budget(**value)
    with pytest.raises(ValueError):
        BudgetObservation(allocated_seconds=1, remaining_seconds=-1, allocated_cycles=1, remaining_cycles=0)


def test_configured_profile_is_not_provider_independence_claim():
    profile = ReviewerProfile("tech", "technical", "configured.provider", "configured-model", "local-config-ref")
    assert profile.view == "technical"
    assert profile.credential_config_ref == "local-config-ref"
    with pytest.raises(ValueError):
        ReviewerProfile("../not-an-id", "technical", "configured.provider", "model")


def test_finding_and_observed_check_round_trip_without_claim_coercion():
    finding = Finding("correctness", "repair", "fixture-defect", ("fixture.py:write",), "fix the fixture")
    assert Finding.parse(json.loads(json.dumps(finding.as_dict()))) == finding
    check = CheckObservation("hidden", 0, True, "done", 0.01, False, "verification-receipt")
    assert CheckObservation.parse(check.as_dict()) == check
    with pytest.raises(ReviewError):
        CheckObservation("hidden", True, True, "done", 0)
    with pytest.raises(ReviewError):
        Finding.parse({"kind": "general", "severity": "pass", "code": "not-a-verdict"})
    with pytest.raises(ReviewError):
        mapping({"known": 1, "extra": 2}, {"known"}, "fixture")


def decision(view: str = "technical", *, verdict: str = "pass", session_id: str = "fresh-session", read=None) -> ReviewDecision:
    check = CheckObservation("hidden", 0, True, "done", 0.01)
    body = read.body_sha256 if read is not None else "c" * 64
    tail = read.tail_sha256 if read is not None else hashlib.sha256(b"").hexdigest()
    candidate = read.candidate.candidate_sha if read is not None else "a" * 40
    input_sha = read.input_sha256 if read is not None else hashlib.sha256((body + ":" + tail).encode()).hexdigest()
    return ReviewDecision(
        schema=SCHEMA, review_id=session_id + "-decision", session_id=session_id,
        parent_correlation_id="parent-review", candidate_sha=candidate,
        input_sha256=input_sha, body_sha256=body, tail_sha256=tail,
        view=view, provider_identity="observed-" + view, model_identity="configured-model-" + view,
        fallback_identities=(RouteIdentity("observed-backup", "fallback-model"),) if view == "client" else (),
 verdict=verdict,
        whole_body_read=True, tail_read=read is not None and read.tail is not None, checks_run=("hidden",), checks=(check,), findings=(), observed_at=100.0,
    )


def attempt(artifact=None, *, receipt: bool = False) -> ReviewAttempt:
    read = artifact.validated_read() if artifact is not None else None
    if read is None:
        body = "c" * 64
        tail = hashlib.sha256(b"").hexdigest()
        input_sha = hashlib.sha256((body + ":" + tail).encode()).hexdigest()
        candidate_sha = "a" * 40
    else:
        body, tail, input_sha, candidate_sha = read.body_sha256, read.tail_sha256, read.input_sha256, read.candidate.candidate_sha
    return ReviewAttempt(
        candidate_sha=candidate_sha, input_sha256=input_sha,
        technical=decision(read=read), client=decision("client", session_id="other-fresh-session", read=read),
        body_sha256=body, tail_sha256=tail,
        observed_checks=(CheckObservation("hidden", 0, True, "done", 0.01),),
        required_checks=("hidden",),
        verification_receipt="model-fixture-receipt.json" if receipt else "",
        verification_receipt_sha256=hashlib.sha256(b"model-fixture-receipt").hexdigest() if receipt else "",
    )


def test_fresh_decisions_have_explicit_hashes_views_and_observed_routes():
    current = decision("client", session_id="unique-local-session")
    restored = ReviewDecision.parse(json.loads(json.dumps(current.as_dict())))
    assert restored == current
    assert restored.fallback_identities == (RouteIdentity("observed-backup", "fallback-model"),)

    assert not restored.rejected
    assert not restored.owner_required
    for stamp in (0, -1, float("nan"), float("inf"), float("-inf"), "100"):
        row = current.as_dict()
        row["observed_at"] = stamp
        with pytest.raises(ReviewError, match="^decision_timestamp_missing$"):
            ReviewDecision.parse(row)
    for key, value in (("whole_body_read", "true"), ("checks_run", "hidden"),
                       ("input_sha256", "stale"), ("session_id", "wrong/session")):
        row = current.as_dict()
        row[key] = value
        with pytest.raises((ReviewError, ValueError)):
            ReviewDecision.parse(row)


def test_accepted_result_requires_two_pass_opinions_and_successful_checks(tmp_path: Path):
    from test_nextgen_review_pipeline import candidate, repository
    repo, _base = repository(tmp_path)
    artifact = candidate(repo, tmp_path, "contract-candidate")
    result_view = artifact.validated_read()
    evidence = attempt(artifact, receipt=True)
    result = PipelineResult("request", "accepted", result_view.candidate.candidate_sha, result_view.input_sha256,
                            ("two_fresh_reviews_and_trusted_verification",), (evidence,),
                            str(artifact.path),
                            BudgetObservation(5, 4, 1, 0, steps_reported=2, remaining_steps=8, stop_reason="accepted"),
                            evidence=artifact)
    assert result.mountable
    destination = tmp_path / "results"
    destination.mkdir(mode=0o700)
    path = persist_result(destination, result)
    assert read_result(path, artifact).as_dict() == result.as_dict()
    row = result.as_dict()
    row["attempts"][0]["observed_checks"][0]["exit_code"] = 1
    row["attempts"][0]["observed_checks"][0]["ok"] = False
    for verdict in ("technical", "client"):
        row["attempts"][0][verdict]["checks"][0]["exit_code"] = 1
        row["attempts"][0][verdict]["checks"][0]["ok"] = False
    with pytest.raises(ReviewError, match="accepted_verification_missing"):
        PipelineResult.parse(row, artifact=artifact)
    for invalid in (decision("technical", verdict="fail"), decision("technical", verdict="needs-info")):
        row = result.as_dict()
        row["attempts"][0]["technical"] = invalid.as_dict()
        with pytest.raises(ReviewError):
            PipelineResult.parse(row, artifact=artifact)
    row = result.as_dict()
    row["attempts"] = []
    with pytest.raises(ReviewError, match="accepted_evidence_missing"):
        PipelineResult.parse(row, artifact=artifact)


def pipeline_result():
    return PipelineResult("bounded-result", "inconclusive", "a" * 40, "b" * 64,
                          ("review_result_unreadable",))


@pytest.mark.parametrize("attack", ["valid", "over_limit", "undecodable", "malformed", "schema", "symlink", "hardlink"])
def test_persisted_result_reader_is_bounded_strict_and_nofollow(tmp_path, monkeypatch, attack):
    import sqwidix.nextgen_review_models as module
    from sqwidix.atomic_write import safe_open_read_bytes as real_safe_open

    path = persist_result(tmp_path, pipeline_result())
    backup = tmp_path / "saved.json"
    backup.write_bytes(path.read_bytes())
    if attack == "over_limit":
        with path.open("wb") as stream:
            stream.truncate(module.RESULT_MAX_BYTES + 1)  # sparse, not a large physical fixture
    elif attack == "undecodable":
        path.write_bytes(b"\xff\xd8")
    elif attack == "malformed":
        path.write_bytes(b'{"format":')
    elif attack == "schema":
        document = json.loads(backup.read_text(encoding="utf-8"))
        document["tampered"] = True
        path.write_text(json.dumps(document), encoding="utf-8")
    elif attack == "symlink":
        path.unlink()
        path.symlink_to(backup)
    elif attack == "hardlink":
        path.unlink()
        os.link(backup, path)

    reads = []

    def bounded_reader(root, rel_path, *, max_bytes):
        assert root == tmp_path and rel_path == path.name
        reads.append(max_bytes)
        return real_safe_open(root, rel_path, max_bytes=max_bytes)

    def reject_unbounded_path_read(*_args, **_kwargs):
        raise AssertionError("unbounded Path text/byte reader escaped the result boundary")

    monkeypatch.setattr(module, "safe_open_read_bytes", bounded_reader)
    monkeypatch.setattr(Path, "read_text", reject_unbounded_path_read)
    monkeypatch.setattr(Path, "read_bytes", reject_unbounded_path_read)
    if attack == "valid":
        assert read_result(path) == pipeline_result()
    elif attack == "schema":
        with pytest.raises(ReviewError, match="^pipeline_result_schema$"):
            read_result(path)
    else:
        with pytest.raises(ReviewError, match="^result_unreadable$"):
            read_result(path)
    assert reads == [module.RESULT_MAX_BYTES]


def test_persisted_result_reader_rejects_growth_with_a_bounded_read(tmp_path, monkeypatch):
    import sqwidix.atomic_write as atomic_io
    from sqwidix.nextgen_review_models import RESULT_MAX_BYTES

    path = persist_result(tmp_path, pipeline_result())
    with path.open("wb") as stream:
        stream.truncate(RESULT_MAX_BYTES)  # sparse, not a large physical fixture
    real_open, real_read = atomic_io.os.open, atomic_io.os.read
    opened, grown = [], []

    def open_target(name, flags, **kwargs):
        descriptor = real_open(name, flags, **kwargs)
        if name == path.name and "dir_fd" in kwargs:
            opened.append(descriptor)
        return descriptor

    def grow_during_read(descriptor, count):
        raw = real_read(descriptor, count)
        if descriptor in opened and not grown:
            with path.open("ab") as stream:
                stream.write(b" bounded-growth")
            grown.append(True)
        return raw

    monkeypatch.setattr(atomic_io.os, "open", open_target)
    monkeypatch.setattr(atomic_io.os, "read", grow_during_read)
    with pytest.raises(ReviewError, match="^result_unreadable$"):
        read_result(path)
    assert len(opened) == 1 and grown


def test_safe_ids_and_unreadable_results_fail_closed(tmp_path: Path):
    assert new_session_id() != new_session_id()
    assert safe_id("review.session-1") == "review.session-1"
    for value in ("", "../session", "group/session", "a b", None):
        with pytest.raises(ValueError):
            safe_id(value)
    path = tmp_path / "truncated.json"
    path.write_text('{"format":', encoding="utf-8")
    with pytest.raises(ReviewError, match="result_unreadable"):
        read_result(path)
    from test_nextgen_review_pipeline import candidate, repository
    repo, _base = repository(tmp_path)
    artifact = candidate(repo, tmp_path, "malformed-evidence-candidate")
    view = artifact.validated_read()
    valid = PipelineResult("malformed-evidence", "accepted", view.candidate.candidate_sha, view.input_sha256,
                           ("fixture",), (attempt(artifact, receipt=True),), str(artifact.path), evidence=artifact)
    row = valid.as_dict()
    row["attempts"][0]["technical"]["provider_identity"] = 7
    path.write_text(json.dumps(row), encoding="utf-8")
    with pytest.raises(ReviewError, match="result_unreadable"):
        read_result(path)
