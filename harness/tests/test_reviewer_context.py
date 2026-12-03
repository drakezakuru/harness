"""Tests for isolated clean-context `ReviewerSession` & `VerificationRunner` integration (`REV-01`, `REV-04`)."""

from __future__ import annotations

import json
import sys

from harness.reviewer import ReviewerSession
from harness.safety import READ_ONLY_TOOLS
from harness.verification import VerificationPolicy, VerificationRunner, compute_allowlist_sha256


def test_reviewer_runs_in_isolated_read_only_context(tmp_path):
    captured = {}

    def fake_model(*, messages, allowed_tools, read_only):
        captured["messages"] = messages
        captured["allowed_tools"] = allowed_tools
        captured["read_only"] = read_only
        return json.dumps({
            "verdict": "pass",
            "summary": "Looks clean",
            "findings": [],
        })

    session = ReviewerSession(workspace=tmp_path, model=fake_model)
    res = session.run(
        goal="Review helper module",
        changed_files=["src/helper.py", ".env", "../secret.txt"],
        diff_summary="Updated calculate()",
    )

    assert res.read_only is True
    assert res.allowed_tools == READ_ONLY_TOOLS
    assert "write" not in res.allowed_tools and "spawn" not in res.allowed_tools
    assert res.verdict == "pass"
    # Only system prompt + user brief in clean isolated messages
    assert res.isolated_messages_count == 2
    assert ".env" not in captured["messages"][1]["content"]
    assert "../secret.txt" not in captured["messages"][1]["content"]
    assert "src/helper.py" in captured["messages"][1]["content"]


def test_reviewer_downgrades_pass_when_verification_fails(tmp_path):
    allowlist = {"unit": (sys.executable, "-c", "import sys; sys.exit(1)")}
    sha = compute_allowlist_sha256(allowlist)
    policy = VerificationPolicy(allowlist=allowlist, allowlist_sha256=sha)
    runner = VerificationRunner(
        tmp_path,
        policy,
        artifacts_dir=tmp_path / "artifacts",
        trusted_sha256=sha,
    )

    def optimistic_model(*, messages, allowed_tools, read_only):
        return {"verdict": "pass", "summary": "LGTM", "findings": []}

    session = ReviewerSession(
        workspace=tmp_path,
        model=optimistic_model,
        verification_runner=runner,
        verification_check_ids=["unit"],
    )
    res = session.run(goal="Check fix", changed_files=["app.py"])
    assert len(res.verifications) == 1 and res.verifications[0].status == "real_fail"
    assert res.verdict == "fail"
    assert res.envelope.verdict == "fail"
