"""Tests for `RepeatedFailureGuard` (`SID-02` / `SID-10`)."""

from __future__ import annotations

from harness.verification import RepeatedFailureGuard, normalize_failure_signature


def test_repeated_failure_guard_blocks_after_two_identical_failures_without_edit() -> None:
    guard = RepeatedFailureGuard(max_identical=2)
    sig_a = normalize_failure_signature("check", "exit_1", "AssertionError on line 10")
    sig_b = normalize_failure_signature("check", "exit_2", "Different error")

    assert guard.record_failure(sig_a) is False
    assert guard.record_failure(sig_b) is False  # streak reset on different failure
    assert guard.record_failure(sig_b) is True
    guard.record_edit()
    assert guard.streak == 0
    assert guard.record_failure(sig_b) is False
