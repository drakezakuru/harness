"""Bounded verification capture, cancellation, failure receipts and private artifacts."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from sqwidix.verification import VerificationPolicy, VerificationRunner, compute_allowlist_sha256


@pytest.mark.parametrize("ending", [b" FINAL-ERROR", b" FINAL-ERROR\n"])
def test_runner_drains_unbroken_output_and_keeps_last_error(tmp_path: Path, ending: bytes) -> None:
    code = ("import os,sys; os.write(1,b'BEGIN ' + b'x'*2_000_000); "
            f"os.write(2,{ending!r}); sys.exit(7)")
    checks = {"large": (sys.executable, "-I", "-c", code)}
    sha = compute_allowlist_sha256(checks)
    arts = tmp_path / "artifacts"
    runner = VerificationRunner(tmp_path, VerificationPolicy(checks, sha), artifacts_dir=arts,
                                trusted_sha256=sha, timeout_s=2)
    result = runner.run("large")
    assert (result.status, result.exit_code) == ("real_fail", 7)
    assert result.output_bytes == 2_000_006 + len(ending) and result.truncated
    artifact = arts / result.artifact_id
    assert artifact.stat().st_mode & 0o777 == 0o600
    assert artifact.stat().st_size < 300_000
    for text in (artifact.read_text(), result.model_observation):
        assert "BEGIN" in text and "FINAL-ERROR" in text and str(result.output_bytes) in text
    assert len(result.model_observation.encode()) < 2600


def test_cancel_during_capture_does_not_retry(tmp_path):
    from sqwidix.stop import CancelToken

    class CancelAfterWrite(CancelToken):
        @property
        def is_set(self):
            return (tmp_path / "ready").exists()

    code = ("import os,time; open('runs','a').write('x'); os.write(1,b'begin '*50000); "
            "open('ready','w').close(); time.sleep(10)")
    checks = {"cancel": (sys.executable, "-I", "-c", code)}
    sha = compute_allowlist_sha256(checks)
    result = VerificationRunner(tmp_path, VerificationPolicy(checks, sha), artifacts_dir=tmp_path / "artifacts",
                                trusted_sha256=sha, cancel=CancelAfterWrite(), timeout_s=3,
                                rerun_flaky=True).run("cancel")
    assert result.status == "real_fail" and result.exit_code is None and result.output_bytes > 0
    assert (tmp_path / "runs").read_text() == "x"


def test_artifact_retains_middle_outside_the_model_preview(tmp_path):
    code = "import sys; sys.stdout.write('start ' + 'ok '*25000 + 'MIDDLE ' + 'ok '*25000 + 'end')"
    checks = {"log": (sys.executable, "-I", "-c", code)}
    sha = compute_allowlist_sha256(checks)
    arts = tmp_path / "artifacts"
    result = VerificationRunner(tmp_path, VerificationPolicy(checks, sha), artifacts_dir=arts,
                                trusted_sha256=sha, timeout_s=3).run("log")
    assert result.status == "pass" and not result.truncated
    log = (arts / result.artifact_id).read_text()
    assert len(log) == result.output_bytes == 150016 and "MIDDLE" in log
    assert "MIDDLE" not in result.model_observation and result.artifact_id in result.model_observation


def test_runner_reports_unavailable_artifact_without_false_pass(tmp_path: Path) -> None:
    checks = {"small": (sys.executable, "-I", "-c", "print('last diagnostic')")}
    sha = compute_allowlist_sha256(checks)
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("keep")
    runner = VerificationRunner(tmp_path, VerificationPolicy(checks, sha), artifacts_dir=blocked,
                                trusted_sha256=sha)
    result = runner.run("small")
    assert result.status == "infra" and result.exit_code is None and not result.artifact_id
    assert "artifact_unavailable" in result.model_observation and "last diagnostic" in result.model_observation
    assert result.to_evidence_dict()["error_code"] == "artifact_unavailable"
    assert blocked.read_text() == "keep"

    from sqwidix.nextgen_review_models import CheckObservation, ReviewError
    from sqwidix.review_pipeline import ReviewPipeline

    proof = {"outcomes": [result.to_evidence_dict()]}
    observed = (CheckObservation("small", -1, False, "error", 0.1),)
    ReviewPipeline._verify_evidence_outcomes(proof, observed)
    with pytest.raises(ReviewError):
        ReviewPipeline._verify_evidence_outcomes(proof, (CheckObservation("small", 0, True, "done", 0.1),))


def test_output_capture_is_bounded_and_masks_secrets_across_chunks():
    from sqwidix.verification import _Capture, _CAPTURE_SIDE

    capture = _Capture()
    capture.feed(b"start\npassword=")
    capture.feed(b"synthetic-marker\n")
    for _ in range(64):
        capture.feed(b"abc " * 2048)
        assert len(capture.head) + len(capture.tail) <= 2 * _CAPTURE_SIDE
    capture.feed(b"\npassword=synthetic-marker\nfinal error")
    text = capture.render()
    assert capture.truncated and "synthetic-marker" not in text
    assert text.startswith("start") and text.endswith("final error")
