"""Focused persistence/fencing tests for the NextGen state machine."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import unittest

from sqwidix.nextgen_policy import NextGenPolicy, PolicyError, bind_fixture_root
from sqwidix.nextgen_store import NextGenStore, StoreError
from sqwidix.nextgen_supervisor import ProcessIdentityPort
from sqwidix.nextgen_work import (
    AttemptBudget, ExecutionResult, FileEffect, OwnerGrant, ProcessEvidence, ProcessIdentity,
    ReviewVerdict, RetryPolicy, RunStatus, StopSemantics, TaskStatus, WorkIntent, canonical_json, digest_json,
)


def fixture_repository(parent: Path) -> Path:
    root = (parent / "root").resolve()
    root.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=10).stdout.strip()
    git("init", "-q")
    git("checkout", "-q", "-b", "impl/nextgen-fixture-test")
    git("config", "user.name", "NextGen Fixture")
    git("config", "user.email", "fixture.invalid@localhost")
    git("commit", "--allow-empty", "-qm", "Fixture base")
    (root / ".nextgen-fixture-root.json").write_text(canonical_json({
        "schema_version": 1, "program_id": "fixture-program", "root": str(root), "fixture": True,
    }), encoding="utf-8")
    return root


def intent(binding, path="fixtures/one.txt", text="changed", *, number=1, owner="human:one", outcomes=None,
           priority=100):
    grant_id = "grant-" + owner
    grant = type("Grant", (), {})()
    # Owner acceptance in this unit fixture is represented explicitly by the adapter,
    # not inferred from text or a model response.
    selected = {"target": path, "content": text, "outcomes": ["candidate_ready"] if outcomes is None else outcomes}
    grant = OwnerGrant(binding.program_id, "grant-fixture", 1,
        "fixture:out-of-band-owner-approval", ("fixture.process",),
        ("deterministic-fixture",), ("fixtures/one.txt", "fixtures/two.txt"))
    return WorkIntent(program_id=binding.program_id, task_id=f"task-{number}",
        stable_task_key=f"stable-{number}", title="Deterministic fixture", source_ref="fixture:owner-task",
        parent_id=None, parent_attempt_id=None, branch=binding.branch, worktree=".",
        session_id="session-fixture", grant=grant, owner_id=owner,
        selected_action="fixture.process", selected_input_json=canonical_json(selected),
        owned_paths=(path,), tools=("deterministic-fixture",), parent_base_sha=binding.base_sha,
        evidence_paths=(path,), budget=AttemptBudget(3, 4, 4), retry=RetryPolicy(3, 0.01),
        stop=StopSemantics(), accepted_intent=True, fixture=True, priority=priority)


class Clock:
    def __init__(self): self.now = 1000.0


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.base = Path(self.tempdir.name).resolve()
        self.root = fixture_repository(self.base)
        self.binding = bind_fixture_root(self.root)
        self.grant = OwnerGrant(
            self.binding.program_id, "grant-fixture", 1,
            "fixture:out-of-band-owner-approval", ("fixture.process",),
            ("deterministic-fixture",), ("fixtures/one.txt", "fixtures/two.txt"))
        self.intents = (intent(self.binding), intent(self.binding, "fixtures/two.txt", number=2, owner="human:two"))
        self.clock = Clock()
        self.store = NextGenStore(self.base / "state", clock=lambda: self.clock.now,
                                  monotonic=lambda: 0.0, pid_alive=lambda identity: True)
        self.policy = NextGenPolicy(self.grant)

    def tearDown(self):
        self.tempdir.cleanup()

    def initialize(self):
        self.store.initialize(self.binding, self.policy, self.intents, digest_json({"fixture": "unit"}))

    def claim(self, run_id="run-one", *, resume=False, seconds=30):
        if resume:
            self.store.recover()
        return self.store.acquire_run(run_id, ProcessIdentityPort().current(),
                                      resume=resume, lease_seconds=seconds, command_id="recover-" + run_id if resume else None)

    def execution(self, claim, status="verification_required", *, fingerprint=None):
        return ExecutionResult(status, claim.lease.attempt_id, claim.lease.run_id, claim.lease.epoch,
                               1, 1, evidence=None, reason="unit.verification", failure_fingerprint=fingerprint or "sha256:" + "a" * 64)

    def candidate(self, claim):
        task = claim.task
        path = task.intent.evidence_paths[0]
        target = self.root / path
        target.parent.mkdir(exist_ok=True)
        target.write_text("unit effect", encoding="utf-8")
        before_hash = None
        after_hash = hashlib.sha256(b"unit effect").hexdigest()
        # Durable transaction fixture: the injected executor/review proof is exercised
        # by the real subprocess test separately.
        evidence = ProcessEvidence(ProcessIdentity(987654, "unit-start"), "b" * 64,
            self.clock.now, self.clock.now + 0.1, 0.0, 0.1, 0, True,
            (FileEffect(path, before_hash, after_hash, len(b"unit effect")),))
        return ExecutionResult("candidate_ready", claim.lease.attempt_id, claim.lease.run_id,
            claim.lease.epoch, 1, 1, evidence=evidence)

    def record_candidate(self, claim):
        result = self.candidate(claim)
        path = claim.task.intent.evidence_paths[0]
        before = {path: result.evidence.edits[0].before_sha256}
        self.store.prepare_execution(claim.lease, before)
        self.store.observe_execution(claim.lease, result, before=before,
            current={path: (result.evidence.edits[0].after_sha256, len(b"unit effect"), 0o100600, 1)})

    def review_candidate(self, claim):
        task = self.store.task(claim.task.task_id)
        path = task.intent.evidence_paths[0]
        body = digest_json({path: b"unit effect".hex()}).removeprefix("sha256:")
        tail = self.store.observe_tail(claim.lease, {path: (
            hashlib.sha256(b"unit effect").hexdigest(), len(b"unit effect"), 0o100600, 1)})
        self.store.record_review(claim.lease, ReviewVerdict("accepted", task.candidate_digest,
            "separate-review-plugin", "deterministic-fixture", body, tail),
            tail_sha256=tail, whole_body_sha256=body)

    def accepted_delivery(self):
        run = self.claim()
        claim = self.store.claim(run)
        self.record_candidate(claim)
        self.review_candidate(claim)
        return self.store.outbox()[0], run

    def test_accept_intent_before_claim_and_duplicate(self):
        self.initialize()
        self.assertEqual(len(self.store.tasks()), 2)
        self.assertEqual(self.store.event_position(), 1)
        with self.assertRaisesRegex(StoreError, "immutable_binding"):
            self.store.initialize(self.binding, self.policy, self.intents[:1], digest_json({"fixture": "unit"}))

    def test_canonical_replay_is_order_independent_but_conflicts_fail(self):
        reversed_intents = tuple(reversed(self.intents))
        self.assertTrue(self.store.initialize(self.binding, self.policy, reversed_intents,
                                              digest_json({"fixture": "unit"})))
        for entries in (reversed_intents, self.intents):
            self.assertFalse(self.store.initialize(self.binding, self.policy, entries,
                                                   digest_json({"fixture": "unit"})))
        conflict = intent(self.binding, text="conflicting change")
        with self.assertRaisesRegex(StoreError, "intake:immutable_binding_mismatch"):
            self.store.initialize(self.binding, self.policy, (conflict, self.intents[1]),
                                  digest_json({"fixture": "unit"}))
        self.store.close()
        with NextGenStore(self.base / "state", clock=lambda: self.clock.now,
                          monotonic=lambda: 0.0, pid_alive=lambda identity: True) as reopened:
            self.assertFalse(reopened.initialize(self.binding, self.policy, self.intents,
                                                 digest_json({"fixture": "unit"})))

    def test_recovery_rejects_different_generation_without_mutation(self):
        self.initialize()
        run = self.claim()
        before = self.store.introspect()["run"]
        with self.assertRaisesRegex(StoreError, "run:stale_or_not_owned"):
            self.store.recover(expected=(run.run_id, run.epoch + 1))
        self.assertEqual(self.store.introspect()["run"], before)
        self.assertFalse(any(event["kind"] == "recovery.completed" for event in self.store.events()))

    def test_denial_preserves_monotonic_ordinal_without_consuming_budget(self):
        self.initialize()
        self.store.pause_owner("human:two", command_id="denial-pause-two")
        run = self.claim()
        denied = self.store.claim(run)
        self.assertEqual(denied.attempt.number, 1)
        self.store.fail_before_tool(denied.lease, "intent:fixture_denied")
        self.assertEqual(self.store.task("task-1").attempts, 0)
        actual = self.store.claim(run)
        self.assertEqual(actual.attempt.number, 2)
        self.store.observe_execution(actual.lease, self.execution(
            actual, fingerprint="sha256:" + "2" * 64), before={}, current={})
        self.clock.now += 0.1
        denied = self.store.claim(run)
        self.assertEqual(denied.attempt.number, 3)
        self.store.fail_before_tool(denied.lease, "intent:fixture_denied")
        self.assertEqual(self.store.task("task-1").attempts, 1)
        self.clock.now += 0.1
        actual = self.store.claim(run)
        self.assertEqual(actual.attempt.number, 4)
        self.store.observe_execution(actual.lease, self.execution(
            actual, fingerprint="sha256:" + "4" * 64), before={}, current={})
        self.clock.now += 0.1
        final = self.store.claim(run)
        self.assertEqual(final.attempt.number, 5)
        self.assertEqual(final.task.attempts, 3)
        self.store.observe_execution(final.lease, self.execution(
            final, fingerprint="sha256:" + "5" * 64), before={}, current={})
        self.assertEqual(self.store.task("task-1").status, TaskStatus.BLOCKED)
        self.assertIn(self.store.task("task-1").reason, ("attempt-limit", "unit.verification"))
        self.assertIsNone(self.store.claim(run))

    def _assert_expiry_boundary(self, boundary):
        self.initialize()
        run = self.claim(seconds=1)
        claim = self.store.claim(run)
        result = self.candidate(claim)
        path = claim.task.intent.evidence_paths[0]
        before = {path: result.evidence.edits[0].before_sha256}
        current = {path: (result.evidence.edits[0].after_sha256, len(b"unit effect"), 0o100600, 1)}
        body = digest_json({path: b"unit effect".hex()}).removeprefix("sha256:")
        tail = None
        if boundary == "dispatch":
            operation = lambda: self.store.checkpoint(claim.lease)
        else:
            self.store.prepare_execution(claim.lease, before)
            if boundary == "candidate":
                operation = lambda: self.store.observe_execution(claim.lease, result, before=before, current=current)
            else:
                self.store.observe_execution(claim.lease, result, before=before, current=current)
                if boundary == "review":
                    operation = lambda: self.store.review_pending(claim.lease)
                else:
                    self.store.review_pending(claim.lease)
                    if boundary == "tail":
                        operation = lambda: self.store.observe_tail(claim.lease, current)
                    else:
                        tail = self.store.observe_tail(claim.lease, current)
                        verdict = ReviewVerdict("accepted", self.store.task("task-1").candidate_digest,
                            "separate-fixture-reviewer", "deterministic-fixture", body, tail)
                        operation = lambda: self.store.record_review(claim.lease, verdict,
                                                                      tail_sha256=tail, whole_body_sha256=body)
        # Move the wall clock after the staged mutation, at the common final
        # fence, rather than only testing the earlier attempt/run check.
        commit_fence = self.store._commit_fence
        def expire_at_commit(conn):
            self.clock.now = run.expires_wall_seconds
            return commit_fence(conn)
        self.store._commit_fence = expire_at_commit
        try:
            with self.assertRaisesRegex(StoreError, "run:lease_expired"):
                operation()
        finally:
            self.store._commit_fence = commit_fence
        self.assertEqual(self.store.introspect()["run"]["status"], "fenced")
        self.assertNotEqual(self.store.task("task-1").status, TaskStatus.REVIEWED)
        self.assertEqual(self.store.outbox(), [])

    def test_expiry_rejects_the_attempt_fence_before_dispatch(self):
        self.initialize()
        run = self.claim(seconds=1)
        claim = self.store.claim(run)
        self.clock.now = run.expires_wall_seconds
        with self.assertRaisesRegex(StoreError, "run:lease_expired"):
            self.store.checkpoint(claim.lease)
        self.assertIsNone(self.store.attempts("task-1")[-1].worker)
        self.assertEqual(self.store.introspect()["run"]["status"], "fenced")

    def test_cleanup_unknown_is_sticky_per_durable_run_generation(self):
        self.initialize()
        run = self.claim()
        self.assertEqual(self.store.record_cleanup(run.run_id, run.epoch, confirmed=False), "unknown")
        self.assertEqual(self.store.record_cleanup(run.run_id, run.epoch, confirmed=True), "unknown")
        self.store.control(self.binding.program_id, "stop", command_id="stop-for-generation-check")
        following = self.claim("run-two", resume=True)
        self.assertNotEqual(following.epoch, run.epoch)
        self.assertEqual(following.epoch, self.store.introspect()["run"]["epoch"])
        self.assertEqual(self.store.record_cleanup(following.run_id, following.epoch, confirmed=True), "confirmed")

    def test_expiry_fences_before_dispatch(self):
        self._assert_expiry_boundary("dispatch")

    def test_expiry_fences_candidate_commit(self):
        self._assert_expiry_boundary("candidate")

    def test_expiry_fences_review_transmission_commit(self):
        self._assert_expiry_boundary("review")

    def test_expiry_fences_tail_commit(self):
        self._assert_expiry_boundary("tail")

    def test_expiry_fences_terminal_acceptance_commit(self):
        self._assert_expiry_boundary("accept")

    def test_state_symlink_hardlink_and_replacement_attacks_fail_closed(self):
        outside = self.base / "outside"
        outside.mkdir(mode=0o700)
        linked = self.base / "linked-state"
        linked.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(StoreError, "store:private_path_required"):
            NextGenStore(linked)
        self.assertFalse((outside / "state.sqlite3").exists())

        database_symlink = self.base / "database-symlink"
        database_symlink.mkdir(mode=0o700)
        (database_symlink / "state.sqlite3").symlink_to(self.base / "database-outside")
        with self.assertRaisesRegex(StoreError, "store:private_path_required"):
            NextGenStore(database_symlink)
        self.assertFalse((self.base / "database-outside").exists())

        journal_attack = self.base / "journal-state"
        journal_attack.mkdir(mode=0o700)
        (journal_attack / "state.sqlite3-journal").symlink_to(self.base / "journal-outside")
        with self.assertRaisesRegex(StoreError, "store:private_path_required"):
            NextGenStore(journal_attack)

        attacked = self.base / "attacked-state"
        attacked.mkdir(mode=0o700)
        victim = self.base / "victim"
        victim.write_bytes(b"private fixture bytes")
        victim.chmod(0o600)
        os.link(victim, attacked / "state.sqlite3")
        with self.assertRaisesRegex(StoreError, "store:private_path_required"):
            NextGenStore(attacked)
        self.assertEqual(victim.read_bytes(), b"private fixture bytes")

        wal_attack = self.base / "wal-state"
        wal_attack.mkdir(mode=0o700)
        os.link(victim, wal_attack / "state.sqlite3-wal")
        with self.assertRaisesRegex(StoreError, "store:private_path_required"):
            NextGenStore(wal_attack)

        self.initialize()
        original = self.store.directory
        moved = self.base / "replaced-state"
        original.rename(moved)
        original.mkdir(mode=0o700)
        with self.assertRaisesRegex(StoreError, "store:private_path_required"):
            self.store.tasks()
        self.assertFalse((original / "state.sqlite3").exists())

    def test_claim_revision_fences_stale_attempt_and_owner(self):
        self.initialize()
        run = self.claim()
        claim = self.store.claim(run)
        self.assertIsNotNone(claim)
        self.store.pause_owner("human:one", command_id="pause-owner-1")
        with self.assertRaisesRegex(StoreError, "stale"):
            self.store.observe_execution(claim.lease, self.execution(claim), before={}, current={})
        self.store.pause_owner("human:one", command_id="another-pause")
        self.store.resume_owner("human:one", command_id="resume-owner-1")
        self.store.registry(run, RunStatus.RELEASED)
        self.assertIsNotNone(self.store.claim(self.claim("run-two", resume=True)))

    def test_budget_moves_to_next_task_then_retry_bounded(self):
        self.initialize()
        run = self.claim()
        first = self.store.claim(run)
        self.assertEqual(first.task.task_id, "task-1")
        self.store.prepare_execution(first.lease, {"fixtures/one.txt": None})
        self.store.observe_execution(first.lease, self.execution(first), before={"fixtures/one.txt": None}, current={})
        self.assertEqual(self.store.task("task-1").status.value, "retry_wait")
        second = self.store.claim(run)
        self.assertEqual(second.task.task_id, "task-2")
        self.store.prepare_execution(second.lease, {"fixtures/two.txt": None})
        self.store.observe_execution(second.lease, self.execution(second), before={"fixtures/two.txt": None}, current={})
        self.clock.now += 0.1
        retry = self.store.claim(run)
        self.assertEqual(retry.task.task_id, "task-1")
        self.assertEqual(retry.attempt.number, 2)
        self.assertEqual(retry.attempt.parent_attempt_id, first.attempt.attempt_id)

    def test_repeated_fingerprint_blocks_instead_of_hot_retry(self):
        self.initialize()
        self.store.pause_owner("human:two", command_id="pause-two")
        run = self.claim()
        for _ in range(3):
            self.clock.now += 1
            claim = self.store.claim(run)
            self.assertEqual(claim.task.task_id, "task-1")
            self.store.observe_execution(claim.lease, self.execution(claim), before={}, current={})
        self.assertEqual(self.store.task("task-1").status.value, "blocked")
        self.assertEqual(self.store.task("task-1").reason, "repeated-fingerprint")

    def test_crash_restart_unknown_is_not_success_and_stop_requires_recovery(self):
        self.initialize()
        run = self.claim()
        claim = self.store.claim(run)
        self.store.prepare_execution(claim.lease, {"fixtures/one.txt": None})
        # A non-graceful closing of a Store intentionally loses no unobserved success.
        restarted = NextGenStore(self.base / "state", clock=lambda: self.clock.now,
                                 monotonic=lambda: 0.0, pid_alive=lambda identity: False)
        self.assertEqual(restarted.recover(), ["task-1"])
        new_run = restarted.acquire_run("run-after-restart", ProcessIdentityPort().current(), resume=True)
        with self.assertRaisesRegex(StoreError, "stale"):
            restarted.observe_execution(claim.lease, self.execution(claim), before={}, current={})
        restarted.control(self.binding.program_id, "stop", command_id="stop-1")
        with self.assertRaisesRegex(StoreError, "stop_not_ordinary_resume"):
            restarted.control(self.binding.program_id, "resume", command_id="resume-after-stop")
        restarted.control(self.binding.program_id, "recover", command_id="explicit-recovery")
        restarted.acquire_run("run-last", ProcessIdentityPort().current(), resume=True)
        self.assertNotEqual(new_run.epoch, restarted.introspect()["run"]["epoch"])

    def test_review_does_not_integrate_and_stale_claim_cannot_review(self):
        self.initialize()
        run = self.claim()
        claim = self.store.claim(run)
        self.record_candidate(claim)
        task = self.store.task("task-1")
        candidate = task.candidate_digest
        body = digest_json({claim.task.intent.evidence_paths[0]: b"unit effect".hex()}).removeprefix("sha256:")
        tail = digest_json({"candidate": candidate}).removeprefix("sha256:")
        stale = claim.lease
        # A new run owns no success authored by its predecessor.
        self.store.registry(run, RunStatus.RELEASED)
        other = self.claim("run-2", resume=True)
        with self.assertRaisesRegex(StoreError, "stale"):
            self.store.record_review(stale, ReviewVerdict("accepted", candidate, "reviewer", "plugin",
                "sha256:" + body, "sha256:" + tail), tail_sha256=tail, whole_body_sha256=body)
        self.store.registry(other, RunStatus.RELEASED)

    def test_malformed_and_tampered_storage_fail_closed(self):
        self.initialize()
        with sqlite3.connect(self.base / "state/state.sqlite3") as conn:
            conn.execute("UPDATE tasks SET payload_hash=?, wait_kind='backoff',status='retry_wait',not_before_wall_seconds=-1 WHERE task_id='task-1'", ("tampered",))
        with self.assertRaises(StoreError):
            self.store.tasks()
        with self.assertRaises(StoreError):
            self.store.claim(self.claim())
        bad = NextGenStore(self.base / "empty-state", clock=lambda: 1000.0, monotonic=lambda: 0.0,
                           pid_alive=lambda _: False)
        with self.assertRaises(StoreError):
            bad.introspect()

    def test_priority_claim_order_and_claim_event_priority(self):
        low = intent(self.binding, "fixtures/one.txt", number=1, owner="human:one", priority=10)
        high = intent(self.binding, "fixtures/two.txt", number=2, owner="human:two", priority=9000)
        self.store.initialize(self.binding, self.policy, (low, high), digest_json({"fixture": "priority"}))
        run = self.claim()
        first = self.store.claim(run)
        self.assertEqual(first.task.task_id, "task-2")
        self.assertEqual(first.task.priority, 9000)
        claimed_events = [event for event in self.store.events() if event["kind"] == "attempt.claimed"]
        self.assertEqual(claimed_events[-1]["payload"], {
            "attempt": first.attempt.number, "budget": first.task.intent.budget.to_dict(), "priority": 9000})
        self.record_candidate(first)
        self.review_candidate(first)
        second = self.store.claim(run)
        self.assertEqual(second.task.task_id, "task-1")
        claimed_events = [event for event in self.store.events() if event["kind"] == "attempt.claimed"]
        self.assertEqual(claimed_events[-1]["payload"], {
            "attempt": second.attempt.number, "budget": second.task.intent.budget.to_dict(), "priority": 10})

    def test_equal_priority_claim_keeps_fifo_rowid_order(self):
        tied_one = intent(self.binding, "fixtures/one.txt", number=1, owner="human:one", priority=500)
        tied_two = intent(self.binding, "fixtures/two.txt", number=2, owner="human:two", priority=500)
        self.store.initialize(self.binding, self.policy, (tied_two, tied_one), digest_json({"fixture": "fifo"}))
        run = self.claim()
        first = self.store.claim(run)
        self.assertEqual(first.task.task_id, "task-1")
        self.assertEqual(first.task.priority, 500)
        self.record_candidate(first)
        self.review_candidate(first)
        second = self.store.claim(run)
        self.assertEqual(second.task.task_id, "task-2")

    def test_status_capacity_is_read_only_and_tracks_queue_and_review(self):
        self.assertEqual(self.store.status(), {"initialized": False, "status": "uninitialized"})
        self.initialize()
        database = self.base / "state" / "state.sqlite3"
        before_bytes = database.read_bytes()
        before_position = self.store.event_position()
        before_tasks = [task.to_dict() for task in self.store.tasks()]
        before_outbox = [item.to_dict() for item in self.store.outbox()]
        expected = {"max_pending_candidates": 2, "pending_review_candidates": 0,
                    "new_candidate_admitted": True, "queued": 2,
                    "retry_wait": 0, "backoff_waiting": 0}
        for _ in range(3):
            self.assertEqual(self.store.status()["capacity"], expected)
        self.assertEqual(self.store.event_position(), before_position)
        self.assertEqual([task.to_dict() for task in self.store.tasks()], before_tasks)
        self.assertEqual([item.to_dict() for item in self.store.outbox()], before_outbox)
        self.assertEqual(database.read_bytes(), before_bytes)
        run = self.claim()
        claimed = self.store.claim(run)
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 2, "pending_review_candidates": 0,
            "new_candidate_admitted": True, "queued": 1,
            "retry_wait": 0, "backoff_waiting": 0})
        self.record_candidate(claimed)
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 2, "pending_review_candidates": 1,
            "new_candidate_admitted": True, "queued": 1,
            "retry_wait": 0, "backoff_waiting": 0})
        self.review_candidate(claimed)
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 2, "pending_review_candidates": 0,
            "new_candidate_admitted": True, "queued": 1,
            "retry_wait": 0, "backoff_waiting": 0})

    def test_status_capacity_reports_policy_review_backpressure(self):
        self.policy = NextGenPolicy(self.grant, max_pending_candidates=1)
        self.initialize()
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 1, "pending_review_candidates": 0,
            "new_candidate_admitted": True, "queued": 2,
            "retry_wait": 0, "backoff_waiting": 0})
        run = self.claim()
        claimed = self.store.claim(run)
        self.record_candidate(claimed)
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 1, "pending_review_candidates": 1,
            "new_candidate_admitted": False, "queued": 1,
            "retry_wait": 0, "backoff_waiting": 0})
        self.review_candidate(claimed)
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 1, "pending_review_candidates": 0,
            "new_candidate_admitted": True, "queued": 1,
            "retry_wait": 0, "backoff_waiting": 0})
        next_claim = self.store.claim(run)
        self.assertEqual(next_claim.task.task_id, "task-2")

    def test_status_capacity_tracks_pause_and_backoff(self):
        self.initialize()
        self.store.pause_owner("human:two", command_id="pause-two-capacity")
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 2, "pending_review_candidates": 0,
            "new_candidate_admitted": True, "queued": 1,
            "retry_wait": 0, "backoff_waiting": 0})
        run = self.claim()
        claimed = self.store.claim(run)
        self.store.prepare_execution(claimed.lease, {"fixtures/one.txt": None})
        self.store.observe_execution(claimed.lease, self.execution(claimed),
            before={"fixtures/one.txt": None}, current={})
        self.assertEqual(self.store.task("task-1").status, TaskStatus.RETRY_WAIT)
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 2, "pending_review_candidates": 0,
            "new_candidate_admitted": True, "queued": 0,
            "retry_wait": 1, "backoff_waiting": 1})
        self.clock.now += 1.0
        self.assertEqual(self.store.status()["capacity"], {
            "max_pending_candidates": 2, "pending_review_candidates": 0,
            "new_candidate_admitted": True, "queued": 0,
            "retry_wait": 1, "backoff_waiting": 0})

    def test_outbox_threshold_one_dead_letter_event_records_attempts(self):
        self.initialize()
        delivery, _run = self.accepted_delivery()
        first = self.store.begin_delivery(delivery.delivery_id, threshold=1)
        self.assertEqual((first.status, first.send_attempts), ("sending", 1))
        dead = self.store.observe_delivery(delivery.delivery_id, "unknown", threshold=1, backoff_seconds=0.0)
        self.assertEqual((dead.status, dead.send_attempts), ("dead_letter", 1))
        task = self.store.task("task-1")
        self.assertEqual((task.status, task.reason), (TaskStatus.BLOCKED, "outbox.unknown_threshold"))
        events = [event for event in self.store.events() if event["kind"] == "outbox.dead_letter"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {"id": delivery.delivery_id, "reconciled": False,
            "send_attempts": 1, "threshold": 1})

    def test_outbox_threshold_two_dead_letter_event_records_attempts(self):
        self.initialize()
        delivery, _run = self.accepted_delivery()
        first = self.store.begin_delivery(delivery.delivery_id, threshold=2)
        self.assertEqual((first.status, first.send_attempts), ("sending", 1))
        unknown = self.store.observe_delivery(delivery.delivery_id, "unknown", threshold=2, backoff_seconds=0.0)
        self.assertEqual((unknown.status, unknown.send_attempts), ("unknown", 1))
        self.assertEqual(self.store.task("task-1").status, TaskStatus.REVIEWED)
        second = self.store.begin_delivery(delivery.delivery_id, threshold=2)
        self.assertEqual((second.status, second.send_attempts), ("sending", 2))
        dead = self.store.observe_delivery(delivery.delivery_id, "unknown", threshold=2, backoff_seconds=0.0)
        self.assertEqual((dead.status, dead.send_attempts), ("dead_letter", 2))
        task = self.store.task("task-1")
        self.assertEqual((task.status, task.reason), (TaskStatus.BLOCKED, "outbox.unknown_threshold"))
        events = [event for event in self.store.events() if event["kind"] == "outbox.dead_letter"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {"id": delivery.delivery_id, "reconciled": False,
            "send_attempts": 2, "threshold": 2})

    def test_outbox_backpressure_event_is_durable_and_reconcilable(self):
        self.initialize()
        delivery, _run = self.accepted_delivery()
        self.store.begin_delivery(delivery.delivery_id, threshold=2)
        unknown = self.store.observe_delivery(delivery.delivery_id, "unknown", threshold=2, backoff_seconds=0.0)
        self.assertEqual(unknown.status, "unknown")
        before = self.store.outbox(pending_only=False)[0]
        position = self.store.event_position()
        sending_events = [event for event in self.store.events() if event["kind"] == "outbox.sending"]
        with self.assertRaisesRegex(StoreError, "outbox:backpressure"):
            self.store.begin_delivery(delivery.delivery_id, threshold=1)
        after = self.store.outbox(pending_only=False)[0]
        self.assertEqual(after, before)
        self.assertEqual((after.status, after.send_attempts), ("unknown", 1))
        self.assertEqual(self.store.event_position(), position + 1)
        events = self.store.events(after=position)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "outbox.backpressure")
        self.assertEqual(events[0]["payload"], {"id": delivery.delivery_id,
            "send_attempts": 1, "threshold": 1})
        self.assertEqual([event for event in self.store.events() if event["kind"] == "outbox.sending"],
                         sending_events)
        self.store.close()
        self.store = NextGenStore(self.base / "state", clock=lambda: self.clock.now,
                                  monotonic=lambda: 0.0, pid_alive=lambda identity: True)
        self.assertEqual([event["kind"] for event in self.store.events(after=position)],
                         ["outbox.backpressure"])
        reconciled = self.store.observe_delivery(delivery.delivery_id, "acknowledged")
        self.assertEqual((reconciled.status, reconciled.send_attempts), ("sent", 1))
        self.assertEqual([event for event in self.store.events() if event["kind"] == "outbox.sending"],
                         sending_events)
        sent = [event for event in self.store.events() if event["kind"] == "outbox.sent"]
        self.assertEqual(sent[-1]["payload"], {"id": delivery.delivery_id, "reconciled": True})
        self.assertEqual(self.store.task("task-1").status, TaskStatus.REVIEWED)

    def test_outbox_duplicate_unknown_ack_and_bounded_threshold(self):
        self.initialize()
        run = self.claim()
        claim = self.store.claim(run)
        self.record_candidate(claim)
        task = self.store.task("task-1")
        body = digest_json({claim.task.intent.evidence_paths[0]: b"unit effect".hex()}).removeprefix("sha256:")
        tail = self.store.observe_tail(claim.lease, {claim.task.intent.evidence_paths[0]: (
            hashlib.sha256(b"unit effect").hexdigest(), len(b"unit effect"), 0o100600, 1)})
        self.store.record_review(claim.lease, ReviewVerdict("accepted", task.candidate_digest,
            "separate-review-plugin", "deterministic-fixture", body, tail),
            tail_sha256=tail, whole_body_sha256=body)
        self.assertEqual(self.store.task("task-1").status, TaskStatus.REVIEWED)
        delivery = self.store.outbox()[0]
        with self.assertRaisesRegex(StoreError, "not_sending"):
            self.store.observe_delivery(delivery.delivery_id, "unknown")
        self.store.begin_delivery(delivery.delivery_id)
        self.assertEqual(self.store.observe_delivery(delivery.delivery_id, "unknown").status, "unknown")
        with self.assertRaisesRegex(StoreError, "unknown_not_success"):
            self.store.observe_delivery(delivery.delivery_id, "duplicate")
        # A correlated recipient ACK reconciles UNKNOWN without resending.
        pending = self.store.observe_delivery(delivery.delivery_id, "acknowledged")
        self.assertEqual(pending.status, "sent")
        # A correlated ACK closes delivery without another send.
        self.assertEqual(pending.send_attempts, 1)
        self.assertEqual(self.store.observe_delivery(delivery.delivery_id, "duplicate_skip").send_attempts, 1)
        self.store.close()
        with self.assertRaises(StoreError):
            self.store.outbox()
    def test_concurrent_duplicate_claim_and_owner_pause_fencing(self):
        self.initialize()
        run = self.claim()
        import threading
        barrier = threading.Barrier(3)
        other = NextGenStore(self.base / "state", clock=lambda: self.clock.now,
                             monotonic=lambda: 0.0, pid_alive=lambda identity: True)
        results = [None, None]
        errors = []
        def select(index, store):
            try:
                barrier.wait(timeout=5)
                results[index] = store.claim(run)
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=select, args=(index, store))
                   for index, store in enumerate((self.store, other))]
        try:
            for thread in threads: thread.start()
            barrier.wait(timeout=5)
            for thread in threads: thread.join(timeout=5)
            self.assertFalse(errors, errors)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            claimed = [claim for claim in results if claim is not None]
            self.assertGreaterEqual(len(claimed), 1)
            self.assertEqual({claim.lease.task_id for claim in claimed},
                             {"task-1"} | ({"task-2"} if len(claimed) == 2 else set()))
            selected = next(claim for claim in claimed if claim.lease.task_id == "task-1")
            other_task = self.store.task("task-2")
            self.assertIsNone(self.store.claim(run))
            for task_id in ("task-1", "task-2"):
                self.assertEqual(len(self.store.attempts(task_id)), 1)
            self.store.pause_owner("human:one", command_id="pause-one")
            self.assertEqual(self.store.task("task-1").status, TaskStatus.PAUSED)
            self.assertIsNotNone(self.store.task("task-2").intent)
            self.assertEqual(self.store.task("task-2"), other_task)
            new_identity = ProcessIdentityPort().current()
            with self.assertRaisesRegex(StoreError, "run:"):
                self.store.record_worker(selected.lease, new_identity)
            with self.assertRaisesRegex(StoreError, "owner:not_paused"):
                self.store.resume_owner("human:two", command_id="resume-two")
            second = other.acquire_run("run-other", new_identity)
            self.assertIsNone(other.claim(second))  # first owner is still paused
            self.store.resume_owner("human:one", command_id="resume-one")
            self.assertEqual(self.store.task("task-1").status, TaskStatus.QUEUED)
        finally:
            other.close()

    def test_malformed_stored_attempt_is_not_anonymous_failure(self):
        self.initialize()
        run = self.claim()
        claimed = self.store.claim(run)
        connection = sqlite3.connect(self.base / "state" / "state.sqlite3")
        try:
            connection.execute("UPDATE attempts SET claim_json=json_set(claim_json,'$.owner_json','{}') WHERE attempt_id=?", (claimed.lease.attempt_id,))
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(StoreError, "store:untrusted_data"):
            self.store.claim(run)
        self.assertEqual(self.store.task("task-1").status, TaskStatus.RUNNING)
        with self.assertRaisesRegex(StoreError, "store:untrusted_data"):
            self.store.attempts("task-1")
        connection = sqlite3.connect(self.base / "state" / "state.sqlite3")
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM attempts WHERE task_id='task-1'").fetchone()[0], 1)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
