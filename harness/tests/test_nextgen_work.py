"""Typed NextGen contract tests: no providers, credentials, or outside HOME."""
import dataclasses
import unittest

from sqwidix.nextgen_work import (
    AttemptBudget, ExecutionResult, FileEffect, OwnerGrant, ProcessEvidence,
    ProcessIdentity, RetryPolicy, ReviewVerdict, StopSemantics, TaskRecord,
    TaskStatus, WaitKind, WorkError, WorkIntent, canonical_json, load_json_object,
    reject_budget_aliases,
)
BASE_SHA = "a" * 40


def intent(task_id="task-a", owner="owner-a", **changes):
    grant = OwnerGrant("fixture-program", "fixture-grant", 1,
        "fixture:out-of-band-owner-approval", ("fixture.process",),
        ("deterministic-fixture",), ("docs/**",))
    values = dict(program_id="fixture-program", task_id=task_id, stable_task_key="stable-" + task_id,
        title="Allowed fixture documentation", source_ref="fixture:accepted-intake", parent_id=None,
        parent_attempt_id=None, branch="impl/nextgen-fixture-test", worktree=".",
        session_id="fixture-session", grant=grant, owner_id=owner, selected_action="fixture.process",
        selected_input_json=canonical_json({"target": "docs/" + task_id + ".md",
            "content": "deterministic documentation\n", "outcomes": []}),
        owned_paths=("docs/**",), tools=("deterministic-fixture",), parent_base_sha=BASE_SHA,
        evidence_paths=("docs/" + task_id + ".md",), budget=AttemptBudget(5, 2, 2),
        retry=RetryPolicy(3, 0.01), stop=StopSemantics(), accepted_intent=True, fixture=True, priority=10)
    values.update(changes)
    return WorkIntent(**values)


def evidence():
    return ProcessEvidence(ProcessIdentity(999999, "fixture-only"), "c" * 64,
        1, 2, 1, 2, 0, True, (FileEffect("docs/task-a.md", None, "b" * 64, 14),))


class WorkContracts(unittest.TestCase):
    def test_seconds_steps_cycles_and_legacy_rejection(self):
        for budget in (AttemptBudget(5, 2, 3), AttemptBudget(0.1, 1, 1)):
            self.assertEqual(AttemptBudget.from_dict(budget.to_dict()), budget)
        self.assertEqual(set(AttemptBudget(1, 1, 1).to_dict()), {"seconds", "steps", "cycles"})
        for key in ("max_tokens", "token-budget", "usd", "budget_usd", "max-cost"):
            with self.subTest(key=key), self.assertRaises(WorkError):
                AttemptBudget.from_dict({**AttemptBudget(1, 1, 1).to_dict(), key: 1})
        for seconds in (float("nan"), float("inf"), -1, 0, True):
            with self.assertRaises(WorkError):
                AttemptBudget(seconds, 1, 1)
        self.assertEqual(RetryPolicy(3, 1).delay(1), 1)
        self.assertEqual(RetryPolicy(3, 1).delay(2), 2)

    def test_intent_is_hashed_not_self_authorized(self):
        item = intent()
        self.assertEqual(WorkIntent.from_dict(item.to_dict()), item)
        self.assertTrue(item.input_digest.startswith("sha256:"))
        with self.assertRaises(WorkError):
            dataclasses.replace(item, accepted_intent="true")
        with self.assertRaises(WorkError):
            dataclasses.replace(intent(), parent_base_sha="HEAD")
        with self.assertRaises(WorkError):
            dataclasses.replace(item, priority="10")
        bad_input = canonical_json({"target": "docs/task-a.md", "max_output_tokens": 10})
        with self.assertRaises(WorkError):
            dataclasses.replace(item, selected_input_json=bad_input)

    def test_strict_json_and_paths(self):
        for malformed in ('{"a":1,"a":2}', '{"a":NaN}', "[]"):
            with self.assertRaises(WorkError):
                load_json_object(malformed)
        for bad in ("/etc/passwd", "../x", "a/../b", r"a\.git\config", ".git/config", "", "a//b"):
            with self.subTest(path=bad), self.assertRaises(WorkError):
                dataclasses.replace(intent(), evidence_paths=(bad,))
        reject_budget_aliases({"nested": {"steps": 1, "cycles": 1, "seconds": 2}})
        with self.assertRaises(WorkError):
            reject_budget_aliases({"nested": {"max_tokens": 1}})

    def test_candidate_and_review_have_evidence(self):
        result = ExecutionResult("candidate_ready", "attempt-1", "run-1", 2, 1, 1, evidence())
        self.assertEqual(ExecutionResult.from_dict(result.to_dict()).evidence.exit_code, 0)
        with self.assertRaises(WorkError):
            ExecutionResult("candidate_ready", "attempt-1", "run-1", 2, 1, 1, None)
        with self.assertRaises(WorkError):
            FileEffect("docs/task-a.md", None, None, 7)
        with self.assertRaises(WorkError):
            dataclasses.replace(result, status="accepted")
        verdict = ReviewVerdict("accepted", "d" * 64, "reviewer", "provider", "e" * 64, "f" * 64)
        self.assertEqual(ReviewVerdict.from_dict(verdict.to_dict()), verdict)

    def test_task_rows_reject_unbound_attempts(self):
        values = dict(intent_json=canonical_json(intent().to_dict()), revision=1, status="queued", priority=10, attempts=0,
            active_attempt_id=None, lease_epoch=0, run_id=None, run_epoch=None, wait_kind="none",
            not_before_wall_seconds=0, updated_wall_seconds=1, reason=None,
            repeated_fingerprint=None, repeated_count=0, candidate_digest=None)
        self.assertEqual(TaskRecord.from_row(values).status, TaskStatus.QUEUED)
        with self.assertRaises(WorkError):
            TaskRecord.from_row({**values, "active_attempt_id": "ghost"})
        with self.assertRaises(WorkError):
            TaskRecord.from_row({**values, "not_before_wall_seconds": "0"})
        with self.assertRaises(WorkError):
            TaskRecord.from_row({**values, "candidate_digest": "bogus"})


if __name__ == "__main__":
    unittest.main()
