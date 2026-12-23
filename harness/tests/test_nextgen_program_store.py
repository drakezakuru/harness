"""Fencing and immutable-evidence tests recommendations for detached composition."""
import json
import os
import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path

from sqwidix.nextgen_program_adapter import FixtureReviewerGateway
from sqwidix.nextgen_program_store import (
    COMPOSITION_VERSION, CandidateRef, ComponentObservation, GenerationReview,
    ProgramStoreError, ReviewStepReservation,
)
from sqwidix.nextgen_store import StoreError
from sqwidix.nextgen_supervisor import ProgramRunner
from sqwidix.nextgen_work import AttemptLease, ProcessIdentity, TaskStatus, canonical_json
from test_nextgen_program_adapter import IsolatedProgram


class _NeedsInfoGateway(FixtureReviewerGateway):
    """A structured reviewer opinion that yields an inconclusive pipeline."""

    def complete(self, profile, messages, *, remaining_seconds):
        from sqwidix.model import ModelReply

        observed = super().complete(profile, messages, remaining_seconds=remaining_seconds)
        decision = json.loads(observed.reply.text)
        decision["verdict"] = "needs-info"
        return replace(observed, reply=ModelReply(json.dumps(decision)))


class ProgramStoreTest(IsolatedProgram):
    def generated(self):
        self.prepare()
        return self.adapter.generate(self.runner, self.claim)

    def reviewed(self):
        execution = self.generated()
        transmission = self.store.review_pending(self.claim.lease)
        observed = self.adapter.review(self.runner, self.claim, execution.candidate,
                                       correlation_id=transmission.correlation_id)
        self.assertEqual(observed.review.verdict, "accepted", observed.review.reason)
        return observed

    def test_one_step_is_not_inflated_and_insufficient_pairs_never_spawn(self):
        for allowed in (1, 2, 3):
            with self.subTest(allowed_steps=allowed):
                self.tearDown()
                self.setUp()
                self.intent = replace(self.intent, budget=replace(self.intent.budget, steps=allowed))
                self.runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
                    "sha256:" + "a" * 64, store=self.store)
                # Run the original reproducer through supervisor retries; its
                # loop count is not a request for extra execution work cycles.
                self.runner.run_bounds(6)
                self.assertNotEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
                self.assertFalse(self.store.outbox())
                self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
                for attempt in self.store.attempts(self.intent.task_id):
                    self.assertEqual(len(self.store.component_processes(attempt.attempt_id)), 0)
                    lease = AttemptLease(attempt.task_id, attempt.attempt_id, attempt.lease_epoch,
                        attempt.run_id, attempt.run_epoch, attempt.task_revision)
                    self.assertFalse(any(item["kind"] in {"candidate", "review_reserved"}
                                         for item in self.store.program().records(lease)))

    def test_interrupted_review_reservation_is_not_refilled(self):
        self.intent = replace(self.intent, budget=replace(self.intent.budget, steps=6))
        self.runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
            "sha256:" + "a" * 64, store=self.store)
        execution = self.generated()
        first = self.store.review_pending(self.claim.lease)
        # Same fenced pair retries are idempotent; an owner loss before either
        # child starts does not discard that debit during fresh recovery.
        self.assertEqual(self.store.review_pending(self.claim.lease), first)
        interrupted = [item for item in self.store.program().records(self.claim.lease)
                       if item["kind"] == "review_reserved"]
        self.assertEqual(len(interrupted), 1)
        self.assertEqual(interrupted[0]["record"]["correlation_id"], first.correlation_id)
        with self.assertRaisesRegex(ProgramStoreError, "reservation_duplicate"):
            self.store.program().reserve_generation_review(self.claim.lease,
                replace(ReviewStepReservation.from_dict(interrupted[0]["record"]), correlation_id="0" * 64),
                execution, self.store._reopen_generation(execution)[1], self.intent.budget.steps)
        self.assertEqual(len([item for item in self.store.program().records(self.claim.lease)
                              if item["kind"] == "review_reserved"]), 1)
        self.runner.close()
        self.runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
            "sha256:" + "a" * 64, store=self.store)
        self.assertTrue(self.runner.execute_once(self.runner._run))
        task = self.store.task(self.intent.task_id)
        self.assertEqual(task.status, TaskStatus.REVIEWED)
        reservations = [item for item in self.store.program().records(self.claim.lease)
                        if item["kind"] == "review_reserved"]
        self.assertEqual(len(reservations), 2)
        self.assertEqual(len({item["record"]["request_id"] for item in reservations}), 2)
        self.assertNotEqual(reservations[0]["lease"], reservations[1]["lease"])
        self.assertEqual(len([item for item in self.store.program().records(self.claim.lease)
                              if item["kind"] == "candidate"]), 1)
        self.assertEqual(self.store._composition_step_usage(self.claim.lease, execution,
            self.store._reopen_generation(execution)[1]), 6)
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")
        self.assertEqual(self.store.outbox()[0].payload["candidate_ref"]["candidate_sha"],
                         execution.candidate.candidate_sha)

    def test_interrupted_review_leaves_no_capacity_at_four_steps(self):
        self.intent = replace(self.intent, budget=replace(self.intent.budget, steps=4))
        self.runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
            "sha256:" + "a" * 64, store=self.store)
        self.generated()
        self.store.review_pending(self.claim.lease)
        self.runner.close()
        self.runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
            "sha256:" + "a" * 64, store=self.store)
        with self.assertRaisesRegex(StoreError, "program:step_budget_exhausted"):
            self.runner.execute_once(self.runner._run)
        task = self.store.task(self.intent.task_id)
        self.assertFalse(self.store.outbox())
        self.assertEqual(len([item for item in self.store.program().records(self.claim.lease)
                              if item["kind"] == "review_reserved"]), 1)
        self.assertEqual(len(self.store.component_processes(self.claim.lease.attempt_id)), 1)

    def test_closing_admission_rejects_an_over_allocated_ledger(self):
        observed = self.reviewed()
        candidate = observed.review.candidate
        # The low-level evidence writer cannot erase a debit from aggregate
        # admission accounting, even with a valid live review capability.
        self.store.program().append(self.claim.lease, "review_reserved",
            ReviewStepReservation("review:" + self.claim.lease.attempt_id + ":forged-extra",
                candidate.generation_id, "0" * 64))
        with self.assertRaisesRegex(StoreError, "step_budget_exhausted"):
            self.store.record_generation_review(self.claim.lease, observed)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEW_WAIT)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")

    def test_zero_step_allocation_is_rejected_before_reserve(self):
        from sqwidix.nextgen_program_store import _step_bound
        from sqwidix.nextgen_work import WorkError
        execution = self.generated()
        result = self.store._reopen_generation(execution)[1]
        with self.assertRaisesRegex(WorkError, r"^program\.budget\.steps:invalid$"):
            _step_bound(execution, result, self.store.program().records(self.claim.lease), 0)
        self.assertFalse(any(item["kind"] in {"review_reserved", "reviewed"}
                             for item in self.store.program().records(self.claim.lease)))
        self.assertFalse(self.store.outbox())

    def test_generation_reconciles_sealed_steps_and_original_allocation(self):
        from sqwidix.nextgen_executor import NextGenExecutor
        from sqwidix.nextgen_review_artifact import ReviewArtifact
        original_run = NextGenExecutor.run

        for label, reported in (("underreported_actual_steps", 1), ("inflated_original_allocation", 2)):
            with self.subTest(case=label):
                self.fresh_attempt()

                def contradict_sealed_builder(executor, spec):
                    built = original_run(executor, spec)
                    if built.status == "candidate_ready":
                        artifact = ReviewArtifact(Path(built.artifact_path)).validated_read()
                        body = json.loads(artifact.candidate.builder_body)
                        self.assertEqual(body["delegate"]["steps"], 2)
                        self.assertEqual(sum(item["steps"] for item in body["cycle_reports"]), 2)
                        path = Path(built.execution_result_path)
                        saved = json.loads(path.read_bytes())
                        self.assertEqual(saved["budget"]["steps_reported"], 2)
                        # Change only the outer result after its sealed builder capture.
                        # Its immutable body and real write/finish pair still cost two.
                        path.parent.chmod(0o700)
                        path.chmod(0o600)
                        remaining = spec.budget.steps - 1 if reported == 1 else spec.budget.steps
                        saved["budget"].update(steps_reported=reported, remaining_steps=remaining)
                        path.write_bytes(canonical_json(saved).encode() + b"\n")
                        built = replace(built, budget=replace(built.budget,
                            steps_reported=reported, remaining_steps=remaining))
                    return built

                NextGenExecutor.run = contradict_sealed_builder
                try:
                    with self.assertRaisesRegex(StoreError, "^program:step_budget_exhausted$"):
                        self.adapter.generate(self.runner, self.claim)
                finally:
                    NextGenExecutor.run = original_run
                self.assertFalse(any(item["kind"] in {"candidate", "review_reserved", "reviewed"}
                                     for item in self.store.program().records(self.claim.lease)))
                self.assertNotEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
                self.assertFalse(self.store.outbox())
                self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
                self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")

    def test_closing_rereads_reservations_after_review_reopen(self):
        observed = self.reviewed()
        candidate = observed.review.candidate
        original_execute = self.store._execute
        original_reopen = self.store._reopen_generation
        injected = []
        closing_generation_reopen = []

        def inject_at_closing(func, *, write=False):
            if write and getattr(func, "__qualname__", "").endswith(
                    "record_generation_review.<locals>.finish") and not injected:
                reservation = ReviewStepReservation(
                    "review:" + self.claim.lease.attempt_id + ":late-after-snapshot",
                    candidate.generation_id, "f" * 64)
                # Inject through the same fenced low-level writer, immediately
                # before the parent closing transaction. No SQL is rewritten.
                self.store.program().append(self.claim.lease, "review_reserved", reservation)
                injected.append(reservation)
            return original_execute(func, write=write)

        self.store._reopen_generation = lambda execution: (
            closing_generation_reopen.append(execution) if injected else None,
            original_reopen(execution))[1]
        self.store._execute = inject_at_closing
        try:
            with self.assertRaisesRegex(StoreError, "step_budget_exhausted"):
                self.store.record_generation_review(self.claim.lease, observed)
        finally:
            self.store._execute = original_execute
            self.store._reopen_generation = original_reopen
        self.assertEqual(len(injected), 1, "fault injection missed the closing boundary")
        self.assertEqual(len(closing_generation_reopen), 1,
                         "closing did not re-read the original generation evidence")
        self.assertEqual(closing_generation_reopen[0].candidate, candidate)
        self.assertNotEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")

    def test_closing_shared_admission_fence_covers_parent_commit(self):
        # Import separately: this is intentionally another NextGenStore with
        # distinct thread locks and SQLite connections to one private state.
        from sqwidix.nextgen_store import NextGenStore
        import sqwidix.nextgen_program_store as program_store
        observed = self.reviewed()
        candidate = observed.review.candidate
        external = NextGenStore(self.store.directory)
        original_execute = self.store._execute
        original_bound = program_store._step_bound
        closing = False
        bound_results = []
        injected = []
        fenced = []

        def execute_probe(func, *, write=False):
            nonlocal closing
            selected = write and getattr(func, "__qualname__", "").endswith(
                "record_generation_review.<locals>.finish")
            previous = closing
            closing = closing or selected
            try:
                return original_execute(func, write=write)
            finally:
                closing = previous

        def inject_after_real_bound(*args, **kwargs):
            # The genuine final validator runs unchanged before this probe.
            value = original_bound(*args, **kwargs)
            if closing and not bound_results:
                bound_results.append(value)
                reservation = ReviewStepReservation(
                    "review:" + self.claim.lease.attempt_id + ":after-final-bound",
                    candidate.generation_id, "f" * 64)
                try:
                    # Replace the old lock pathname while the genuine final
                    # bound has returned. The fence is the pinned directory,
                    # not this disposable inode or any new filename state.
                    program_directory = Path(self.store.program().directory)
                    old_lock = program_directory / "review-admission.lock"
                    replacement = program_directory / "review-admission.replacement"
                    original_lock = old_lock.with_suffix(".previous")
                    if old_lock.exists():
                        old_lock.rename(original_lock)
                    replacement.write_bytes(b"independent replacement inode")
                    replacement.replace(old_lock)
                    # Use only the normal fenced low-level public writer. No
                    # direct SQL, mocked admission authority or chain change.
                    external.program().append(self.claim.lease,
                                              "review_reserved", reservation)
                    injected.append(reservation)
                except Exception as exc:
                    fenced.append(type(exc).__name__ + ":" + str(exc))
            return value

        self.store._execute = execute_probe
        program_store._step_bound = inject_after_real_bound
        try:
            # The lawful parent owns this admission and must retain legal 4/4
            # closure; only the concurrent writer receives the typed refusal.
            self.store.record_generation_review(self.claim.lease, observed)
            self.assertEqual(self.store.task(self.intent.task_id).status,
                             TaskStatus.REVIEWED)
            self.assertEqual(len(self.store.outbox()), 1)
        finally:
            self.store._execute = original_execute
            program_store._step_bound = original_bound
        # A lawful retry/replay is still fenced at the attempt and review
        # identity; it cannot append a duplicate or commit the candidate twice.
        with self.assertRaisesRegex(StoreError, "program:no_detached_candidate"):
            self.store.record_generation_review(self.claim.lease, observed)
        try:
            with self.assertRaisesRegex(Exception, "attempt:stale_or_wrong_task"):
                external.program().append(self.claim.lease, "review_reserved",
                    ReviewStepReservation("review:" + self.claim.lease.attempt_id + ":post-commit",
                                          candidate.generation_id, "e" * 64))
        finally:
            self.store._execute = original_execute
            program_store._step_bound = original_bound
            external.close()
        self.assertEqual(bound_results, [self.intent.budget.steps],
                         "the real final bound must run before the second-store writer")
        self.assertEqual(fenced, ["ProgramStoreError:program:review_admission_fenced"])
        self.assertFalse(injected, "competing reservation crossed the shared admission fence")
        execution = self.store._generation_execution(self.claim.lease)
        result = self.store._reopen_generation(execution)[1]
        self.assertEqual(self.store._composition_step_usage(
            self.claim.lease, execution, result), self.intent.budget.steps)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertEqual(len(self.store.outbox()), 1)
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")

    def test_admission_close_does_not_invert_parent_and_sidecar_locks(self):
        import threading
        from sqwidix.nextgen_store import NextGenStore

        # Built but not opened: do not hold a second admission over this setup.
        self.store.program()
        external = NextGenStore(self.store.directory)
        program = self.store.program()
        admitted = threading.Event()
        start_close = threading.Event()
        critical_done = threading.Event()
        close_done = threading.Event()
        exceptions = []

        def admission():
            try:
                with program.review_admission():
                    admitted.set()
                    self.assertTrue(start_close.wait(5))
                    # Let the closer take its pre-admission path before the
                    # main transaction; old parent-then-sidecar code deadlocks.
                    self.store._execute(lambda conn: None, write=True)
                    critical_done.set()
            except Exception as exc:
                exceptions.append(exc)

        def closing():
            try:
                start_close.set()
                with self.assertRaisesRegex(StoreError, "^program:review_admission_fenced$"):
                    self.store.close()
                # Failed close must leave the descriptor alive for admission.
                os.fstat(self.store._root._fd)
                close_done.set()
            except Exception as exc:
                exceptions.append(exc)

        active = threading.Thread(target=admission, daemon=True)
        active.start()
        self.assertTrue(admitted.wait(5))
        closer = threading.Thread(target=closing, daemon=True)
        closer.start()
        self.assertTrue(critical_done.wait(5), "parent acquisition waited on sidecar bookkeeping")
        active.join(timeout=5)
        closer.join(timeout=5)
        self.assertTrue(close_done.is_set(), "close invoked a cycle or closed the active root descriptor")
        self.assertFalse(active.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertFalse(exceptions)
        # Genuine mutual exclusion is shared across parent stores.
        with external.program().review_admission():
            with self.assertRaisesRegex(Exception, "^program:review_admission_fenced$"):
                with program.review_admission():
                    pass
        with program.review_admission():
            with self.assertRaisesRegex(Exception, "^program:review_admission_fenced$"):
                with external.program().review_admission():
                    pass
        external.close()
        self.store.close()
        self.assertTrue(program._root._closed)
        self.assertTrue(external._root._closed)

    def test_real_process_admission_exclusion_and_release(self):
        import select
        import subprocess
        import sys
        from sqwidix.nextgen_store import NextGenStore
        self.generated()
        other = NextGenStore(self.store.directory)

        # Flock follows open file descriptions, not filenames or PID alone.
        with self.store.program().review_admission():
            with self.assertRaisesRegex(Exception, "^program:review_admission_fenced$"):
                with other.program().review_admission():
                    pass
        with other.program().review_admission():
            with self.assertRaisesRegex(Exception, "^program:review_admission_fenced$"):
                with self.store.program().review_admission():
                    pass

        child_code = '''
import sys
from sqwidix.nextgen_store import StoreError
from sqwidix.nextgen_program_store import ProgramStoreError
from sqwidix.nextgen_store import NextGenStore
store = NextGenStore(sys.argv[1])
try:
    try:
        with store.program().review_admission():
            print("entered", flush=True)
            if sys.argv[2] == "hold":
                assert sys.stdin.readline() == "release\\n"
    except (StoreError, ProgramStoreError) as error:
        assert str(error) == "program:review_admission_fenced", str(error)
        assert sys.argv[2] == "deny", str(error)
        print("fenced", flush=True)
finally:
    try:
        store.close()
    except StoreError as error:
        # Failed admission must not force a blocking close while the other
        # process still owns this root; it is a typed retryable outcome.
        assert str(error) == "program:review_admission_fenced", str(error)
        assert sys.argv[2] == "deny", str(error)
'''
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": os.pathsep.join(sys.path),
               "HOME": os.environ["HOME"]}
        processes = []

        def child(mode):
            proc = subprocess.Popen([sys.executable, "-c", child_code, str(self.store.directory), mode],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=env, start_new_session=True)
            processes.append(proc)
            return proc

        def finish(proc, *, timeout=20):
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate(timeout=5)
                raise
            self.assertEqual(proc.returncode, 0, (stdout, stderr))
            self.assertFalse(Path(f"/proc/{proc.pid}").exists())
            return stdout, stderr

        try:
            with self.store.program().review_admission():
                stdout, stderr = finish(child("deny"))
                self.assertEqual(stdout.splitlines(), ["fenced"])
            entered = child("hold")
            readable, _, _ = select.select([entered.stdout], [], [], 20)
            self.assertTrue(readable, "child did not acquire the released fence")
            self.assertEqual(entered.stdout.readline().strip(), "entered")
            # It is still the same child, with its live root descriptor held.
            stdout, stderr = finish(child("deny"))
            self.assertEqual(stdout.splitlines(), ["fenced"])
            entered.stdin.write("release\n")
            entered.stdin.flush()
            stdout, stderr = finish(entered)
            self.assertEqual(stdout, "")
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=5)
            other.close()

    def test_lazy_program_publication_has_one_admission_owner(self):
        import threading
        from sqwidix.nextgen_program_store import ProgramGenerationStore

        self.prepare()  # The real current parent checkpoint authorizes both writes.
        original_init = ProgramGenerationStore.__init__
        constructed = []
        results = []
        errors = []
        start = threading.Barrier(3)

        # Count the real initial constructors; do not require them to overlap.
        # In the broken implementation the two calls publish distinct objects.
        def observed_init(store, *args, **kwargs):
            constructed.append(store)
            original_init(store, *args, **kwargs)

        def first_call():
            try:
                start.wait(5)
                results.append(self.store.program())
            except BaseException as exc:
                errors.append(exc)

        ProgramGenerationStore.__init__ = observed_init
        threads = [threading.Thread(target=first_call, name="lazy-first"),
                   threading.Thread(target=first_call, name="lazy-second")]
        try:
            for thread in threads:
                thread.start()
            start.wait(5)
            for thread in threads:
                thread.join(10)
        finally:
            ProgramGenerationStore.__init__ = original_init
        self.assertFalse([thread for thread in threads if thread.is_alive()])
        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(constructed), 1, "fresh schema/sidecar initialization must be single-adoption")
        self.assertIs(results[0], results[1])
        self.assertIs(self.store.program(), results[0])
        self.assertIs(results[0]._admission_root, self.store._root)

        program = results[0]
        inside = threading.Event()
        competitor_done = threading.Event()
        release = threading.Event()
        contender_errors = []
        owner_errors = []
        first = ReviewStepReservation("review:attempt:first",
            "sha256:" + "a" * 64, "b" * 64)
        second = ReviewStepReservation("review:attempt:second",
            "sha256:" + "a" * 64, "c" * 64)

        def owner():
            try:
                with program.review_admission():
                    # This is an ordinary public writer, not a SQL fixture.
                    program.append(self.claim.lease, "review_reserved", first)
                    inside.set()
                    self.assertTrue(competitor_done.wait(5))
                    self.assertTrue(release.wait(5), "main did not release the live admission")
            except BaseException as exc:
                owner_errors.append(exc)

        def contender():
            try:
                self.assertTrue(inside.wait(5))
                with self.assertRaisesRegex(ProgramStoreError, "^program:review_admission_fenced$"):
                    with program.review_admission():
                        program.append(self.claim.lease, "review_reserved", second)
            except BaseException as exc:
                contender_errors.append(exc)
            finally:
                competitor_done.set()

        writers = [threading.Thread(target=owner), threading.Thread(target=contender)]
        for thread in writers:
            thread.start()
        self.assertTrue(inside.wait(5))
        self.assertTrue(competitor_done.wait(5))
        self.assertEqual([item["record"]["request_id"] for item in program.records(self.claim.lease)
                          if item["kind"] == "review_reserved"], [first.request_id],
                         "a second durable record is forbidden while the first context is live")
        release.set()
        for thread in writers:
            thread.join(10)
        self.assertFalse(owner_errors)
        self.assertFalse(contender_errors)
        self.assertFalse(any(thread.is_alive() for thread in writers))
        # The fence is still a durable lease fence, not an arbitrary permanent deny.
        self.store.checkpoint(self.claim.lease)
        with program.review_admission():
            program.append(self.claim.lease, "review_reserved", second)
        self.assertEqual([item["record"]["request_id"] for item in program.records(self.claim.lease)
                          if item["kind"] == "review_reserved"], [first.request_id, second.request_id])

        # Reentrant construction is safe and a closed parent cannot mint another borrower.
        def nested(conn):
            return self.store.program()
        self.assertIs(self.store._execute(nested, write=True), program)
        self.runner.close()
        self.store.close()
        with self.assertRaisesRegex(StoreError, "^store:closed$"):
            self.store.program()

    def test_close_excludes_late_publication_before_sidecar_admission(self):
        import threading

        program = self.store.program()
        original_close = program.close
        child_close_started = threading.Event()
        allow_child_close = threading.Event()
        caller_done = threading.Event()
        close_errors = []
        publication_results = []

        def delayed_close():
            child_close_started.set()
            if not allow_child_close.wait(5):
                raise TimeoutError("test did not release close")
            original_close()

        def close_parent():
            try:
                self.store.close()
            except BaseException as exc:
                close_errors.append(exc)

        def late_publication():
            try:
                # The closer has committed to no new borrowers but is outside
                # the parent mutex. This caller must not wait for that mutex.
                self.store.program()
                publication_results.append("published")
            except StoreError as exc:
                publication_results.append(str(exc))
            except BaseException as exc:
                publication_results.append(type(exc).__name__ + ":" + str(exc))
            finally:
                caller_done.set()

        program.close = delayed_close
        closer = threading.Thread(target=close_parent, name="parent-close")
        closer.start()
        caller = threading.Thread(target=late_publication, name="late-publication")
        try:
            self.assertTrue(child_close_started.wait(5))
            self.assertTrue(self.store._closing)
            caller.start()
            self.assertTrue(caller_done.wait(5), "parent mutex was held across child close")
            caller.join(timeout=5)
            self.assertEqual(publication_results, ["store:closing"])
            self.assertIs(self.store._program_store, program)
            self.assertFalse(close_errors)
        finally:
            allow_child_close.set()
            closer.join(timeout=5)
            caller.join(timeout=5)
        self.assertFalse(closer.is_alive())
        self.assertFalse(caller.is_alive())
        self.assertFalse(close_errors)
        self.assertTrue(program._closed)
        self.assertTrue(program._root._closed)
        self.assertTrue(self.store._root._closed)
        self.assertIsNone(getattr(self.store, "_program_store", None))
        self.assertFalse(self.store._closing)
        with self.assertRaisesRegex(StoreError, "^store:closed$"):
            self.store.program()

    def test_contended_close_is_retryable_without_taking_the_root(self):
        self.prepare()  # Valid current parent checkpoint; no forged capability.
        program = self.store.program()
        parent_root = self.store._root
        with program.review_admission():
            with self.assertRaisesRegex(StoreError, "^program:review_admission_fenced$"):
                self.store.close()
            self.assertFalse(self.store._closing)
            self.assertFalse(self.store._closed)
            self.assertFalse(parent_root._closed)
            os.fstat(parent_root._fd)
            self.assertIs(self.store.program(), program)
            self.assertFalse(program._closed)
            reservation = ReviewStepReservation(
                "review:" + self.claim.lease.attempt_id + ":after-refused-close",
                "sha256:" + "a" * 64, "b" * 64)
            program.append(self.claim.lease, "review_reserved", reservation)
            self.assertEqual([row["record"]["request_id"] for row in program.records(self.claim.lease)
                              if row["kind"] == "review_reserved"],
                             ["review:" + self.claim.lease.attempt_id + ":after-refused-close"])
            # Appends remain fenced while the closing marker is set. The call
            # that needs the parent must complete without lock inversion;
            # close then remains retryable after this admission exits.
            self.store._execute(lambda conn: None, write=True)
        self.runner.close()
        self.store.close()
        self.assertTrue(program._closed)
        self.assertTrue(program._root._closed)
        self.assertTrue(parent_root._closed)
        self.assertFalse(self.store._closing)

    def test_same_description_admission_owner_is_reserved_before_flock(self):
        import threading
        import time
        from sqwidix.nextgen_program_store import ProgramGenerationStore

        store = ProgramGenerationStore(Path(self.store.program().directory),
            clock=time.time, fence=lambda lease: None)
        lease = AttemptLease("owner-publication", "attempt", 1, "run", 1, 1)
        reservations = {
            name: ReviewStepReservation("review:attempt:" + name,
                "sha256:" + "a" * 64, suffix * 64)
            for name, suffix in (("first", "b"), ("second", "c"))
        }
        first_id = []
        first_calls = []
        first_locked = threading.Event()
        permit_first = threading.Event()
        second_done = threading.Event()
        first_errors = []
        second_errors = []
        original_admission_fd = store._admission_fd

        def admission_fd_probe():
            descriptor = original_admission_fd()
            if first_id and threading.get_ident() == first_id[0]:
                first_calls.append(descriptor)
                if len(first_calls) == 2:
                    # The first OS lock is held. Its sole user and owner must
                    # already be visible before it is suspended here.
                    self.assertEqual(store._admission_users, 1)
                    self.assertEqual(store._admission_owner, first_id[0])
                    first_locked.set()
                    if not permit_first.wait(5):
                        raise TimeoutError("first admission was not released")
            return descriptor

        def first():
            first_id.append(threading.get_ident())
            try:
                with store.review_admission():
                    store.append(lease, "review_reserved", reservations["first"])
            except Exception as exc:
                first_errors.append(type(exc).__name__ + ":" + str(exc))

        def second():
            try:
                with store.review_admission():
                    store.append(lease, "review_reserved", reservations["second"])
            except ProgramStoreError as exc:
                second_errors.append(str(exc))
            except Exception as exc:
                second_errors.append(type(exc).__name__ + ":" + str(exc))
            finally:
                second_done.set()

        one = threading.Thread(target=first, name="original-owner")
        two = threading.Thread(target=second, name="pre-lock-contender")
        store._admission_fd = admission_fd_probe
        one.start()
        try:
            self.assertTrue(first_locked.wait(5), "first OS-lock window was not reached")
            two.start()
            self.assertTrue(second_done.wait(5), "contender blocked instead of typed refusal")
            self.assertEqual(second_errors, ["program:review_admission_fenced"])
        finally:
            permit_first.set()
            for thread in (one, two):
                if thread.ident is not None:
                    thread.join(timeout=5)
            store._admission_fd = original_admission_fd
        self.assertFalse(one.is_alive())
        self.assertFalse(two.is_alive())
        self.assertFalse(first_errors)
        self.assertEqual([row["record"]["request_id"] for row in store.records(lease)
                          if row["kind"] == "review_reserved"],
                         ["review:attempt:first"])
        self.assertEqual(store._admission_users, 0)
        self.assertIsNone(store._admission_owner)
        # A refused acquisition releases no durable debit and is retryable after
        # the original owner releases its shared file description.
        store.append(lease, "review_reserved", reservations["second"])
        self.assertEqual(len([row for row in store.records(lease)
                              if row["kind"] == "review_reserved"]), 2)
        store.close()

    def test_admission_acquisition_failure_releases_reserved_owner(self):
        import threading
        import time
        from sqwidix.nextgen_program_store import ProgramGenerationStore

        store = ProgramGenerationStore(Path(self.store.program().directory), clock=time.time)
        original_admission_fd = store._admission_fd
        inspected = threading.Event()
        permit_failure = threading.Event()
        errors = []

        def fail_acquisition():
            inspected.set()
            if not permit_failure.wait(5):
                raise TimeoutError("acquisition failure was not released")
            raise ProgramStoreError("program_store:private_path")

        def acquire():
            try:
                with store.review_admission():
                    pass
            except ProgramStoreError as exc:
                errors.append(str(exc))

        store._admission_fd = fail_acquisition
        thread = threading.Thread(target=acquire, name="failed-admission-owner")
        thread.start()
        try:
            self.assertTrue(inspected.wait(5))
            with self.assertRaisesRegex(ProgramStoreError,
                                        "^program:review_admission_fenced$"):
                with store.review_admission():
                    pass
            with self.assertRaisesRegex(ProgramStoreError,
                                        "^program:review_admission_fenced$"):
                store.close()
        finally:
            permit_failure.set()
            thread.join(timeout=5)
            store._admission_fd = original_admission_fd
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, ["program_store:private_path"])
        self.assertEqual(store._admission_users, 0)
        self.assertIsNone(store._admission_owner)
        store.append(self.prepare().lease, "claimed", {"source": "test"},
                     fence=lambda lease: None)
        store.close()
        self.assertTrue(store._root._closed)

    def test_close_defers_standalone_descriptor_until_last_admission(self):
        import threading
        from sqwidix.nextgen_program_store import ProgramGenerationStore
        program_dir = Path(self.store.program().directory)
        standalone = ProgramGenerationStore(program_dir, clock=self.store.clock)
        admitted = threading.Event()
        start_close = threading.Event()
        errors = []

        def hold():
            with standalone.review_admission():
                with standalone.review_admission():
                    admitted.set()
                    self.assertTrue(start_close.wait(5))

        def closing():
            try:
                standalone.close()
            except ProgramStoreError as exc:
                self.assertEqual(str(exc), "program:review_admission_fenced")
                return
            errors.append(AssertionError("a foreign active admission should refuse close"))

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.assertTrue(admitted.wait(5))
        closer = threading.Thread(target=closing, daemon=True)
        closer.start()
        closer.join(timeout=5)
        self.assertFalse(closer.is_alive(), "close blocked while still needing admission release")
        self.assertFalse(standalone._closed)
        self.assertFalse(standalone._root._closed, "active admission descriptor was closed early")
        os.fstat(standalone._root._fd)
        start_close.set()
        holder.join(timeout=5)
        self.assertFalse(holder.is_alive())
        self.assertFalse(errors)
        standalone.close()
        self.assertTrue(standalone._root._closed)
        # Same-thread close may mark this sidecar logically closed while an
        # outer owner keeps every descriptor alive until its final release.
        nested = ProgramGenerationStore(program_dir, clock=self.store.clock)
        with nested.review_admission():
            nested.close()
            self.assertTrue(nested._closed)
            self.assertEqual(nested._admission_users, 1)
            self.assertFalse(nested._root._closed)
            os.fstat(nested._root._fd)
        self.assertTrue(nested._root._closed)
        with self.assertRaisesRegex(Exception, "program_store:closed"):
            with nested.review_admission():
                pass

    def test_failure_review_uses_typed_fenced_contention_and_no_append(self):
        import threading
        from sqwidix.nextgen_store import NextGenStore
        self.generated()
        external = NextGenStore(self.store.directory)
        admitted = threading.Event()
        release = threading.Event()

        def hold():
            with external.program().review_admission():
                admitted.set()
                self.assertTrue(release.wait(5))

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.assertTrue(admitted.wait(5))
        try:
            with self.assertRaisesRegex(StoreError, "^program:review_admission_fenced$"):
                self.store.fail_generation_review(self.claim.lease, "adapter.unavailable")
            self.assertFalse(self.store.outbox())
            self.assertFalse(any(row["kind"] == "nonpass"
                                 for row in self.store.program().records(self.claim.lease)))
        finally:
            release.set()
            holder.join(timeout=5)
            external.close()
        self.assertFalse(holder.is_alive())
        self.store.fail_generation_review(self.claim.lease, "adapter.unavailable")
        self.assertEqual(len([row for row in self.store.program().records(self.claim.lease)
                              if row["kind"] == "nonpass"]), 1)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.RETRY_WAIT)
        self.assertFalse(self.store.outbox())

    def test_old_metadata_and_additive_process_table_coexist(self):
        def inspect(conn):
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("metadata", names)
            self.assertIn("component_processes", names)
            conn.execute("INSERT INTO metadata VALUES('existing-owner-state','{}')")
        self.store._execute(inspect, write=True)
        self.assertEqual(self.store.cleanup_targets()["workspace"] if "workspace" in self.store.cleanup_targets()
                         else self.store.cleanup_targets()["workers"], [])
        self.assertEqual(self.store._execute(lambda conn: conn.execute(
            "SELECT value FROM metadata WHERE key='existing-owner-state'").fetchone()[0]), '{}')

    def test_sidecar_chain_detects_modification_and_rejects_duplicate(self):
        execution = self.generated()
        sidecar = self.store.program()
        saved = sidecar.records(self.claim.lease)
        self.assertEqual(saved[-1]["kind"], "candidate")
        self.assertEqual(saved[-1]["record"]["candidate"], execution.candidate.to_dict())
        with self.assertRaises(ProgramStoreError):
            sidecar.append(self.claim.lease, "candidate", execution)
        conn = sidecar._connect()
        try:
            conn.execute("UPDATE records SET record_json=replace(record_json,'candidate','tampered') WHERE sequence>=2")
            conn.commit()
        finally:
            sidecar._root.close_connection(conn)
        with self.assertRaisesRegex(ProgramStoreError, "chain|lineage"):
            sidecar.records(self.claim.lease)

    def test_generation_rejects_different_sha_and_symlink_artifact(self):
        execution = self.generated()
        forged = replace(execution, candidate=replace(execution.candidate, artifact_sha256="0" * 64))
        with self.assertRaises(StoreError):
            self.store.observe_generation(self.claim.lease, forged)
        artifact = Path(execution.candidate.artifact_path)
        original = artifact.with_name("original-artifact.json")
        artifact.rename(original)
        artifact.symlink_to(original)
        with self.assertRaises(StoreError):
            self.store.observe_generation(self.claim.lease, execution)
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertFalse(self.store.outbox())

    def test_stale_lease_cannot_append_or_accept_candidate(self):
        execution = self.generated()
        stale = replace(self.claim.lease, epoch=self.claim.lease.epoch + 1)
        with self.assertRaises(Exception) as captured:
            self.store.program().append(stale, "candidate", execution)
        self.assertTrue(str(captured.exception).startswith(("attempt:", "run:")))
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def test_fresh_review_refuses_existing_result_replay(self):
        execution = self.generated()
        transmission = self.store.review_pending(self.claim.lease)
        first = self.adapter.review(self.runner, self.claim, execution.candidate,
                                    correlation_id=transmission.correlation_id)
        self.assertEqual(first.review.verdict, "accepted")
        with self.assertRaisesRegex(Exception, "review_replay|stale|fence"):
            self.adapter.review(self.runner, self.claim, execution.candidate,
                                correlation_id=transmission.correlation_id)
        self.assertFalse(self.store.outbox())

    def test_receipt_tampering_does_not_publish_reviewed_handoff(self):
        observed = self.reviewed()
        result = json.loads(Path(observed.review.result_path).read_text())
        receipt = Path(result["attempts"][0]["verification_receipt"])
        # A verifier seals these directories read-only. The focused tamper test
        # first reopens only its local fixture directories, just as its owner can.
        receipt.parent.parent.chmod(0o700)
        receipt.parent.chmod(0o700)
        proof = json.loads(receipt.read_text())
        proof["outcomes"][0]["status"] = "infra"
        receipt.write_text(json.dumps(proof, sort_keys=True))
        with self.assertRaises(StoreError):
            self.store.record_generation_review(self.claim.lease, observed)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEW_WAIT)
        self.assertFalse(self.store.outbox())

    def test_body_tail_and_session_claims_refer_to_one_attempt(self):
        observed = self.reviewed()
        forged = replace(observed, review=replace(observed.review,
                                                 technical_session_id=observed.review.client_session_id))
        with self.assertRaises(StoreError):
            self.store.record_generation_review(self.claim.lease, forged)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEW_WAIT)

    def test_dead_parent_restart_reviews_same_candidate(self):
        execution = self.generated()
        candidate_sha = execution.candidate.candidate_sha
        # Release this owner without altering liveness checks. Recovery owns a
        # same-pinned binding rather than deriving authority from an old result.
        self.runner.close()
        from sqwidix.nextgen_supervisor import ProgramRunner
        self.runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
            "sha256:" + "a" * 64, store=self.store)
        self.assertTrue(self.runner.execute_once(self.runner._run))
        reviewed = GenerationReview.from_dict(next(item["record"] for item in reversed(
            self.store.program().records(self.claim.lease)) if item["kind"] == "reviewed"))
        self.assertEqual(reviewed.candidate.candidate_sha, candidate_sha)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        builders = [item for item in self.store.program().records(self.claim.lease)
                    if item["kind"] == "candidate"]
        self.assertEqual(len(builders), 1)

    def test_stale_review_lease_cannot_publish_saved_result(self):
        observed = self.reviewed()
        stale = replace(self.claim.lease, epoch=self.claim.lease.epoch + 1)
        with self.assertRaises(StoreError):
            self.store.record_generation_review(stale, observed)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEW_WAIT)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")

    def test_body_tail_mismatch_cannot_publish_review(self):
        for name in ("whole_body_sha256", "tail_sha256"):
            with self.subTest(field=name):
                self.fresh_attempt()
                observed = self.reviewed()
                forged = replace(observed, verdict=replace(observed.verdict, **{name: "sha256:" + "0" * 64}))
                with self.assertRaisesRegex(StoreError, "body_tail"):
                    self.store.record_generation_review(self.claim.lease, forged)
                self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEW_WAIT)
                self.assertFalse(self.store.outbox())

    def test_component_requires_real_dedicated_group_identity(self):
        identity = ProcessIdentity(999999, "1")
        with self.assertRaises(ProgramStoreError):
            ComponentObservation(COMPOSITION_VERSION, "generation", "builder", "gen-test", "test",
                                 identity, identity.pid + 1, "a" * 64, 1.0, 1.0)

    def assert_rejected(self, observed, pattern=None):
        context = self.assertRaisesRegex(StoreError, pattern) if pattern else self.assertRaises(StoreError)
        with context:
            self.store.record_generation_review(self.claim.lease, observed)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEW_WAIT)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")

    def test_accepted_receipt_without_live_parent_capability_cannot_publish(self):
        observed = self.reviewed()
        restored = replace(observed, admission=None)
        self.assertIsNone(restored.admission)
        self.assert_rejected(restored, "parent_admission_required")

    def test_nonpass_review_cannot_retain_positive_admission(self):
        observed = self.reviewed()
        with self.assertRaisesRegex(ProgramStoreError, "review_contract"):
            forged = replace(observed, review=replace(observed.review, verdict="repair_required"))
            self.store.record_generation_review(self.claim.lease, forged)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEW_WAIT)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def test_forged_verdict_and_body_tail_claims_cannot_publish(self):
        for field_name, value in (
                ("status", "repair_required"),
                ("whole_body_sha256", "sha256:" + "0" * 64),
                ("tail_sha256", "sha256:" + "0" * 64)):
            with self.subTest(field=field_name):
                self.fresh_attempt()
                observed = self.reviewed()
                forged = replace(observed, verdict=replace(observed.verdict, **{field_name: value}))
                self.assert_rejected(forged)

    def test_reused_or_foreign_admission_cannot_publish_twice(self):
        observed = self.reviewed()
        self.store.record_generation_review(self.claim.lease, observed)
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        first_delivery = self.store.outbox()[0]
        with self.assertRaises(StoreError):
            self.store.record_generation_review(self.claim.lease, observed)
        self.assertEqual(self.store.outbox(), [first_delivery])
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def test_pinned_raw_request_and_response_body_mutations_fail_closed(self):
        for role, name in (("technical", "child-result.json"),
                           ("client", "request.json")):
            with self.subTest(role=role, file=name):
                self.fresh_attempt()
                observed = self.reviewed()
                session = getattr(observed.review, role + "_session_id")
                spec = observed.review.pipeline_spec(Path(observed.review.result_path).parent.parent)
                directory = spec.state_root / spec.request_id / "processes" / session
                path = directory / name
                for current in (directory, directory.parent, spec.state_root / spec.request_id):
                    if not current.is_symlink() and current.is_dir():
                        current.chmod(0o700)
                if name == "child-result.json":
                    result = json.loads(path.read_bytes())
                    result["value"]["decision"]["verdict"] = "fail"
                else:
                    result = json.loads(path.read_bytes())
                    whole = result["whole_input"]
                    review_input = json.loads(whole["input"])
                    review_input["body_sha256"] = "0" * 64
                    whole["input"] = json.dumps(review_input, sort_keys=True, separators=(",", ":"))
                path.write_bytes(canonical_json(result).encode())
                self.assert_rejected(observed)

    def test_self_consistent_acceptance_derived_from_negative_raw_decisions_fails_closed(self):
        from sqwidix.review_pipeline import ReviewProcess

        for mode, gateway, original_verdict in (
                ("rejected", FixtureReviewerGateway({"technical": "reject", "client": "reject"}), "fail"),
                ("inconclusive", _NeedsInfoGateway(), "needs-info")):
            with self.subTest(rejected_raw=mode):
                self.fresh_attempt()
                self.prepare()
                execution = self.adapter.generate(self.runner, self.claim)
                self.adapter.gateway_factory = lambda _modes, gateway=gateway: gateway
                original_call = ReviewProcess.call

                def synthesize_acceptance(process, request, directory, deadline, cancel):
                    # Only the in-memory child return changes. The actual raw
                    # negative child decision remains sealed below the review
                    # root; no accepted ParentReviewAdmission is hand-built.
                    output = original_call(process, request, directory, deadline, cancel)
                    self.assertEqual(output["decision"]["verdict"], original_verdict)
                    claim = json.loads(json.dumps(output))
                    claim["decision"]["verdict"] = "pass"
                    claim["decision"]["findings"] = []
                    return claim

                ReviewProcess.call = synthesize_acceptance
                try:
                    transmission = self.store.review_pending(self.claim.lease)
                    with self.assertRaisesRegex(Exception, "parent_response_(verdict|mismatch)"):
                        self.adapter.review(self.runner, self.claim, execution.candidate,
                                            correlation_id=transmission.correlation_id)
                finally:
                    ReviewProcess.call = original_call
                self.assertFalse(self.store.outbox())
                self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEW_WAIT)
                review_roots = list((Path(self.temp.name) / "state" / "composition" / "review").glob("*/processes/*/child-result.json"))
                self.assertEqual(len(review_roots), 2)
                for path in review_roots:
                    raw = json.loads(path.read_bytes())
                    self.assertEqual(raw["value"]["decision"]["verdict"], original_verdict)
                self.assertFalse(any(item["kind"] == "reviewed" and item["record"].get("verdict") == "accepted"
                                     for item in self.store.program().records(self.claim.lease)))
                self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def test_literal_technical_client_raw_result_substitution_fails_closed(self):
        for recipient in ("technical", "client"):
            with self.subTest(recipient=recipient):
                self.fresh_attempt()
                observed = self.reviewed()
                spec = observed.review.pipeline_spec(Path(observed.review.result_path).parent.parent)
                sessions = {role: getattr(observed.review, role + "_session_id")
                            for role in ("technical", "client")}
                processes = spec.state_root / spec.request_id / "processes"
                paths = {role: processes / session / "child-result.json"
                         for role, session in sessions.items()}
                self.assertEqual(len({path.parent for path in paths.values()}), 2)
                originals = {role: path.read_bytes() for role, path in paths.items()}
                self.assertNotEqual(originals["technical"], originals["client"])
                for directory in paths.values():
                    directory.parent.chmod(0o700)
                (spec.state_root / spec.request_id).chmod(0o700)
                processes.chmod(0o700)
                donor = "client" if recipient == "technical" else "technical"
                # Transfer the literal valid raw response bytes, rather than
                # editing their view/session fields to make a plausible forgery.
                paths[recipient].write_bytes(originals[donor])
                self.assert_rejected(observed)

    def test_review_evidence_replacement_spec_variants_fuse_closed(self):
        for variant in ("symlink", "oversized", "world-readable", "absolute-foreign-path"):
            with self.subTest(variant=variant):
                self.fresh_attempt()
                observed = self.reviewed()
                spec = observed.review.pipeline_spec(Path(observed.review.result_path).parent.parent)
                saved = json.loads(Path(observed.review.result_path).read_bytes())
                receipt = Path(saved["attempts"][0]["verification_receipt"])
                for current in (receipt.parent, receipt.parent.parent):
                    current.chmod(0o700)
                if variant == "symlink":
                    replacement = receipt.with_name("replacement.json")
                    receipt.rename(replacement)
                    receipt.symlink_to(replacement)
                elif variant == "oversized":
                    receipt.write_bytes(b" " * (1024 * 1024 + 1))
                elif variant == "world-readable":
                    receipt.chmod(0o644)
                else:
                    foreign = Path(self.temp.name) / "foreign.json"
                    foreign.write_bytes(receipt.read_bytes())
                    foreign.chmod(0o600)
                    saved["attempts"][0]["verification_receipt"] = str(foreign)
                    Path(observed.review.result_path).write_bytes(canonical_json(saved).encode())
                self.assert_rejected(observed)

    def test_stop_after_review_reaped_before_final_acceptance_blocks_handoff_and_outbox(self):
        observed = self.reviewed()
        reviewer_components = [item for item in observed.execution.processes
                               if item.observation.component in {"technical", "client"}]
        self.assertEqual(len(reviewer_components), 2)
        self.assertTrue(all(item.evidence.waiter_observed_exit and item.evidence.group_reaped
                            for item in reviewer_components))
        self.assertFalse(any(self.runner.processes.alive(identity)
                             for identity in self.store.component_processes(self.claim.lease.attempt_id)))
        original_execute = self.store._execute
        stopped = []
        def stop_at_closing_transaction(func, *, write=False):
            if write and getattr(func, "__qualname__", "").endswith(
                    "record_generation_review.<locals>.finish"):
                self.store.control(self.binding.program_id, "stop", command_id="test-stop-after-review")
                stopped.append(self.store.introspect())
            return original_execute(func, write=write)
        self.store._execute = stop_at_closing_transaction
        with self.assertRaises(StoreError):
            self.store.record_generation_review(self.claim.lease, observed)
        self.store._execute = original_execute
        self.assertEqual(len(stopped), 1)
        self.assertEqual(stopped[0]["control_action"], "stop")
        self.assertNotEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
