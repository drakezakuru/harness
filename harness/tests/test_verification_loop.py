"""Tests for `VerificationRunner` (`SID-10`): trust-gate, read_only deny, classification, pgid cleanup."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from harness.port import ToolError
from harness.verification import (
    RepeatedFailureGuard,
    VerificationPolicy,
    VerificationRunner,
    compute_allowlist_sha256,
    normalize_failure_signature,
)


def test_verify_run_denied_in_read_only_and_pre_plan_and_bad_hash(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    allowlist = {"ok": (sys.executable, "-c", "print('ok')")}
    sha = compute_allowlist_sha256(allowlist)
    policy = VerificationPolicy(allowlist=allowlist, allowlist_sha256=sha)
    arts = tmp_path / "artifacts"

    with pytest.raises(ToolError, match="read_only"):
        VerificationRunner(ws, policy, artifacts_dir=arts, trusted_sha256=sha, permission_mode="read_only").run("ok")

    with pytest.raises(ToolError, match="waiting_plan"):
        VerificationRunner(ws, policy, artifacts_dir=arts, trusted_sha256=sha, waiting_plan=True).run("ok")

    with pytest.raises(ToolError, match="trust-gate"):
        VerificationRunner(ws, policy, artifacts_dir=arts, trusted_sha256="badhash").run("ok")

    with pytest.raises(ToolError, match="check_id"):
        VerificationRunner(ws, policy, artifacts_dir=arts, trusted_sha256=sha).run("rm_rf")


def test_runner_tail_truncation_redaction_and_classifications(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    arts = tmp_path / "artifacts"
    flaky_flag = tmp_path / "flaky.flag"

    allowlist = {
        "secret_fail": (sys.executable, "-c", "import sys; print('sk-12345678901234567890'); print('E'*5000); sys.exit(1)"),
        "infra_missing": ("/nonexistent/binary/xyz-999",),
        "slow_timeout": (sys.executable, "-c", "import time; time.sleep(5)"),
        "flaky_check": (
            sys.executable,
            "-c",
            f"import pathlib, sys; p=pathlib.Path({str(flaky_flag)!r}); "
            "sys.exit(0 if p.exists() else (p.write_text('1'), sys.exit(1)))",
        ),
    }
    sha = compute_allowlist_sha256(allowlist)
    policy = VerificationPolicy(allowlist=allowlist, allowlist_sha256=sha)

    runner = VerificationRunner(ws, policy, artifacts_dir=arts, trusted_sha256=sha, timeout_s=0.3, rerun_flaky=True)

    r_fail = runner.run("secret_fail")
    assert r_fail.status == "real_fail" and r_fail.exit_code == 1
    assert "sk-1234" not in r_fail.model_observation
    assert len(r_fail.model_observation.encode("utf-8")) < 2600
    ev = r_fail.to_evidence_dict()
    assert set(ev) == {"check_id", "status", "exit_code", "error_code", "artifact_id"}
    assert "sk-1234" not in (arts / ev["artifact_id"]).read_text(encoding="utf-8")
    assert ((arts / ev["artifact_id"]).stat().st_mode & 0o777) == 0o600

    assert runner.run("infra_missing").status == "infra"
    assert runner.run("slow_timeout").status == "timeout"
    assert runner.run("flaky_check").status == "flaky"


def test_normalize_signature_and_repeated_failure_guard() -> None:
    s1 = normalize_failure_signature("pytest", "exit_1", "2026-12-01T10:00:00Z pid=123 /tmp/run1/a.py failed")
    s2 = normalize_failure_signature("pytest", "exit_1", "2026-12-01T11:22:33Z pid=999 /tmp/run2/b.py failed")
    assert s1 == s2

    guard = RepeatedFailureGuard(max_identical=2)
    assert guard.record_failure(s1) is False
    assert guard.record_failure(s2) is True  # blocked on 2nd identical failure without edit
    guard.record_edit()
    assert guard.record_failure(s1) is False
