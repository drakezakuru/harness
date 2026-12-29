"""Real fixture process/effect tests and isolated CLI discovery tests."""
import json
import os
import selectors
import subprocess
import sys
import signal
import sqlite3
import time
import unittest
from pathlib import Path

from sqwidix.nextgen_policy import NextGenPolicy, PolicyError
from sqwidix.nextgen_store import NextGenStore, StoreError
from sqwidix.nextgen_supervisor import (BoundedWaitPort, DeterministicFixtureExecutor,
    DeterministicFixtureReviewer, PLUGINS, ProcessIdentityPort, ProgramRunner, SupervisorError, nextgen_cli)
from sqwidix.nextgen_work import ExecutionResult, ProcessIdentity, ReviewVerdict, TaskStatus, WorkError

from test_nextgen_policy import Fixture


def _hold_high_descriptors():
    holders = []
    try:
        while not holders or holders[-1] < 1024:
            holders.append(os.open(os.devnull, os.O_RDONLY))
    except BaseException:
        _close_descriptors(holders)
        raise
    return holders


def _close_descriptors(descriptors):
    for descriptor in reversed(descriptors):
        os.close(descriptor)


class EofWaiter:
    def __init__(self, child):
        self.child = child

    def communicate(self, data, timeout):
        self.child.stdin.write(data)
        self.child.stdin.close()
        deadline = time.monotonic() + timeout
        streams = [self.child.stdout, self.child.stderr]
        output = {self.child.stdout: [], self.child.stderr: []}
        with selectors.DefaultSelector() as selector:
            for stream in streams:
                selector.register(stream, selectors.EVENT_READ)
            while streams:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self.child.args, timeout)
                ready = selector.select(remaining)
                if not ready:
                    raise subprocess.TimeoutExpired(self.child.args, timeout)
                for key, _mask in ready:
                    stream = key.fileobj
                    chunk = os.read(stream.fileno(), 4096)
                    if chunk:
                        output[stream].append(chunk)
                    else:
                        selector.unregister(stream)
                        streams.remove(stream)
        # Deliberately retain both read endpoints after observing EOF.
        # The executor, rather than this waiter, must release them.
        assert not self.child.stdout.closed and not self.child.stderr.closed
        return (b"".join(output[self.child.stdout]), b"".join(output[self.child.stderr]))


class SupervisedFixtureTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(self, prefix="runner")

    def runner(self, store, config, *, executor=None, reviewer=None):
        return ProgramRunner(self.fixture.binding, config.policy, config.tasks, config.config_digest,
            executor=executor, reviewer=reviewer, store=store)

    def assert_child_streams_closed(self, runner, store):
        attempt = store.attempts("task-one")[-1]
        self.assertIsNotNone(attempt.worker)
        child, start_identity = runner.processes.children[attempt.worker.pid]
        self.assertEqual(start_identity, attempt.worker.start_identity)
        self.assertIsNotNone(child.returncode, "the direct child must be reaped before its pipes close")
        for name in ("stdin", "stdout", "stderr"):
            stream = getattr(child, name)
            self.assertIsNotNone(stream)
            self.assertTrue(stream.closed, name + " remained open after executor completion")

    def test_real_child_effect_and_independent_candidate_evidence(self):
        self.fixture.add(content="observable evidence\n")
        _, config = self.fixture.save()
        target = self.fixture.root / "docs" / "one.txt"
        self.assertFalse(target.exists())
        state = Path(self.fixture.temp.name) / "private-state"
        with NextGenStore(state) as store:
            store.initialize(self.fixture.binding, config.policy, config.tasks, config.config_digest)
            self.assertEqual(len([item for item in store.events() if item["kind"] == "intake.accepted"]), 1)
            result = self.runner(store, config, executor=DeterministicFixtureExecutor(),
                                 reviewer=DeterministicFixtureReviewer()).run_bounds(3)
            self.assertEqual(result["cycles"], 1)
            task = store.task("task-one")
            self.assertEqual(task.status, TaskStatus.REVIEWED)
            self.assertEqual(task.attempts, 1)
            self.assertEqual(target.read_text(), "observable evidence\n")
            pending = store.outbox()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0].payload["integration"], "pending-separate-integrator")
            self.assertFalse(result["integrated"])

    def test_normal_waiter_closes_real_child_streams_after_eof(self):
        self.fixture.add(content="observable evidence\n")
        _, config = self.fixture.save()
        with NextGenStore(Path(self.fixture.temp.name) / "stream-eof") as store:
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(
                waiter_factory=EofWaiter), reviewer=DeterministicFixtureReviewer())
            self.assertEqual(runner.run_bounds(3)["cycles"], 1)
            self.assertEqual(store.task("task-one").status, TaskStatus.REVIEWED)
            self.assert_child_streams_closed(runner, store)

    def test_waiter_handles_high_descriptors_and_closes_real_child_streams_after_eof(self):
        fds = []

        class RecordingEofWaiter(EofWaiter):
            def communicate(self, data, timeout):
                fds.append((self.child.stdout.fileno(), self.child.stderr.fileno()))
                return super().communicate(data, timeout)

        self.fixture.add(content="observable evidence\n")
        _, config = self.fixture.save()
        holders = []
        try:
            with NextGenStore(Path(self.fixture.temp.name) / "stream-high-fd") as store:
                holders = _hold_high_descriptors()
                self.assertGreaterEqual(holders[-1], 1024)
                runner = self.runner(store, config, executor=DeterministicFixtureExecutor(
                    waiter_factory=RecordingEofWaiter), reviewer=DeterministicFixtureReviewer())
                self.assertEqual(runner.run_bounds(3)["cycles"], 1)
                self.assertEqual(store.task("task-one").status, TaskStatus.REVIEWED)
                self.assertEqual(len(fds), 1)
                self.assertGreater(min(fds[0]), 1023)
                self.assert_child_streams_closed(runner, store)
        finally:
            _close_descriptors(holders)

    def test_failed_verification_then_new_attempt_with_real_effect(self):
        self.fixture.add(content="repaired and verified\n", outcomes=("verification_required", "candidate_ready"))
        _, config = self.fixture.save()
        self.assertFalse((self.fixture.root / "docs" / "one.txt").exists())
        with NextGenStore(Path(self.fixture.temp.name) / "state2") as store:
            store.initialize(self.fixture.binding, config.policy, config.tasks, config.config_digest)
            result = self.runner(store, config, executor=DeterministicFixtureExecutor(),
                                 reviewer=DeterministicFixtureReviewer()).run_bounds(6)
            self.assertEqual(result["cycles"], 2)
            task = store.task("task-one")
            self.assertEqual(task.attempts, 2)
            self.assertEqual(task.status, TaskStatus.REVIEWED)
            self.assertEqual((self.fixture.root / "docs" / "one.txt").read_text(), "repaired and verified\n")

    def test_stop_precedes_selection_and_missing_dependencies_are_bounded(self):
        self.fixture.add()
        _, config = self.fixture.save()
        with NextGenStore(Path(self.fixture.temp.name) / "state3") as store:
            store.initialize(self.fixture.binding, config.policy, config.tasks, config.config_digest)
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(),
                                 reviewer=DeterministicFixtureReviewer())
            runner.start()
            stopped = runner.stop()
            self.assertIs(stopped["stopped"], False)
            self.assertEqual(stopped["cleanup"], "unknown")
            self.assertFalse(runner.execute_once())
            self.assertEqual(store.task("task-one").attempts, 0)
            self.assertFalse((self.fixture.root / "docs" / "one.txt").exists())
        with NextGenStore(Path(self.fixture.temp.name) / "missing") as store:
            store.initialize(self.fixture.binding, config.policy, config.tasks, config.config_digest)
            result = self.runner(store, config, reviewer=DeterministicFixtureReviewer()).run_bounds(4)
            self.assertEqual(result["cycles"], 2)
            self.assertEqual(store.task("task-one").status, TaskStatus.BLOCKED)
            self.assertIn("executor.not_configured", store.task("task-one").reason)
            self.assertFalse((self.fixture.root / "docs" / "one.txt").exists())

    def test_reviewer_must_receive_actual_effect_and_fingerprint(self):
        self.fixture.add()
        _, config = self.fixture.save()
        class WrongReview:
            def review(self, request):
                return ReviewVerdict("accepted", request.candidate_digest, "fixture-verifier", "other",
                                     _wrong(), "sha256:" + "0" * 64)
        def _wrong():
            return "sha256:" + "0" * 64
        with NextGenStore(Path(self.fixture.temp.name) / "review") as store:
            store.initialize(self.fixture.binding, config.policy, config.tasks, config.config_digest)
            result = self.runner(store, config, executor=DeterministicFixtureExecutor(),
                                 reviewer=WrongReview()).execute_once()
            self.assertTrue(result)
            self.assertNotEqual(store.task("task-one").status, TaskStatus.REVIEWED)
            self.assertIn("review:body_tail_mismatch", store.task("task-one").reason)

    def test_bounded_event_wait_and_invalid_raw_dispatch(self):
        with NextGenStore(Path(self.fixture.temp.name) / "wait") as store:
            wait = BoundedWaitPort(store)
            self.assertEqual(wait.wait(wait.store.event_position(), 0), 0)
    def test_setup_denial_preserves_ordinal_but_not_execution_count(self):
        class DenyOnce(NextGenPolicy):
            deny = False
            def validate_intent(self, intent):
                if self.deny:
                    self.deny = False
                    raise PolicyError("fixture:transient_setup_denial")
                return super().validate_intent(intent)
        self.fixture.add()
        _, config = self.fixture.save()
        with NextGenStore(Path(self.fixture.temp.name) / "setup-denial") as store:
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(),
                                 reviewer=DeterministicFixtureReviewer())
            runner.policy = DenyOnce(config.policy.grant,
                max_pending_candidates=config.policy.max_pending_candidates)
            runner.start()
            runner.policy.deny = True
            self.assertTrue(runner.execute_once())
            self.assertEqual(store.task("task-one").attempts, 0)
            self.assertEqual(store.attempts("task-one")[-1].number, 1)
            self.assertTrue(runner.execute_once())
            self.assertEqual(store.task("task-one").status, TaskStatus.REVIEWED)
            self.assertEqual(store.task("task-one").attempts, 1)
            self.assertEqual([attempt.number for attempt in store.attempts("task-one")], [1, 2])
        with self.assertRaises(SupervisorError):
            BoundedWaitPort().wait(0, 3600)
    def test_pipe_error_closes_real_child_streams_before_result(self):
        class ClosedWaiter:
            def __init__(self, child):
                self.child = child

            def communicate(self, _data, timeout):
                raise BrokenPipeError("fixture pipe failure")

        self.fixture.add()
        _, config = self.fixture.save()
        with NextGenStore(Path(self.fixture.temp.name) / "stream-pipe-error") as store:
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(
                waiter_factory=ClosedWaiter), reviewer=DeterministicFixtureReviewer())
            self.assertTrue(runner.execute_once())
            self.assertIn("process.closed_or_unavailable", store.task("task-one").reason)
            self.assert_child_streams_closed(runner, store)

    def test_unexpected_waiter_error_closes_streams_before_propagation(self):
        class BrokenWaiter:
            def __init__(self, child):
                self.child = child

            def communicate(self, _data, timeout):
                raise RuntimeError("fixture unexpected waiter failure")

        self.fixture.add()
        _, config = self.fixture.save()
        with NextGenStore(Path(self.fixture.temp.name) / "stream-unexpected-error") as store:
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(
                waiter_factory=BrokenWaiter), reviewer=DeterministicFixtureReviewer())
            with self.assertRaisesRegex(RuntimeError, "fixture unexpected waiter failure"):
                runner.execute_once()
            self.assert_child_streams_closed(runner, store)

    def test_timeout_terminates_the_real_worker_and_stays_unknown(self):
        class TimeoutWaiter:
            def __init__(self, child): self.child = child
            def communicate(self, _data, timeout):
                raise subprocess.TimeoutExpired(self.child.args, timeout)
        self.fixture.add(path="docs/timeout.txt")
        _, config = self.fixture.save()
        from sqwidix.nextgen_supervisor import ProcessIdentityPort
        with NextGenStore(Path(self.fixture.temp.name) / "real-timeout") as store:
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(
                waiter_factory=TimeoutWaiter), reviewer=DeterministicFixtureReviewer())
            result = runner.execute_once()
            self.assertTrue(result)
            attempt = store.attempts("task-one")[-1]
            self.assertIsNotNone(attempt.worker)
            self.assertNotEqual(attempt.worker.pid, os.getpid())
            self.assertFalse(ProcessIdentityPort().alive(attempt.worker))
            child, start_identity = runner.processes.children[attempt.worker.pid]
            self.assertEqual(start_identity, attempt.worker.start_identity)
            self.assertIn(child.returncode, {-signal.SIGTERM, -signal.SIGKILL})
            with self.assertRaises(ChildProcessError):
                os.waitpid(attempt.worker.pid, os.WNOHANG)
            self.assert_child_streams_closed(runner, store)
            self.assertIn("process.seconds_exceeded", store.task("task-one").reason)
            self.assertNotEqual(store.task("task-one").status, TaskStatus.REVIEWED)

    def test_missing_reviewer_does_not_accept_observed_candidate(self):
        self.fixture.add()
        _, config = self.fixture.save()
        correlations = []
        class RecordingReviewer:
            def review(self, request):
                correlations.append(request.correlation_id)
                self.assertEqual(len(request.correlation_id), 64)
                return DeterministicFixtureReviewer().review(request)
        with NextGenStore(Path(self.fixture.temp.name) / "review-missing") as store:
            self.runner(store, config, executor=DeterministicFixtureExecutor(), reviewer=None).execute_once()
            self.assertNotEqual(store.task("task-one").status, TaskStatus.REVIEWED)
            self.assertEqual(store.task("task-one").attempts, 1)
            self.assertTrue((self.fixture.root / "docs" / "one.txt").exists())
        fresh = Fixture(self, prefix="correlation")
        fresh.add()
        _, fresh_config = fresh.save()
        with NextGenStore(Path(self.fixture.temp.name) / "review-correlation") as store:
            ProgramRunner(fresh.binding, fresh_config.policy, fresh_config.tasks, fresh_config.config_digest,
                executor=DeterministicFixtureExecutor(), reviewer=RecordingReviewer(), store=store).run_bounds(3)
            self.assertEqual(len(correlations), 1, store.task("task-one").reason)
    def test_held_review_recovers_same_real_candidate_without_second_tool(self):
        from sqwidix.nextgen_store import StoreError
        self.fixture.add()
        _, config = self.fixture.save()
        correlations = []
        with NextGenStore(Path(self.fixture.temp.name) / "held-review") as store:
            class HoldReview:
                def review(self, request):
                    correlations.append(request.correlation_id)
                    store.control(config.binding.program_id, "pause", command_id="fixture-hold-review")
                    raise StoreError("run:held-review-fixture")
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(), reviewer=HoldReview())
            with self.assertRaisesRegex(StoreError, "run:held-review-fixture"):
                runner.execute_once()
            runner.close()
            task = store.task("task-one")
            self.assertIs(task.status, TaskStatus.REVIEW_WAIT)
            self.assertEqual(store.introspect()["status"], "paused")
            class CannotExecuteAgain:
                def execute(self, _request, *, port):
                    raise AssertionError("a saved candidate was executed a second time")
            class ResumingReview:
                def review(self, request):
                    correlations.append(request.correlation_id)
                    return DeterministicFixtureReviewer().review(request)
            resumed = self.runner(store, config, executor=CannotExecuteAgain(),
                reviewer=ResumingReview())
            outcome = resumed.run_bounds(2, resume=True)
            state = store.task("task-one")
            self.assertEqual(outcome["cycles"], 1,
                ((state.status.value, state.active_attempt_id, state.run_id, state.reason),
                 [(a.number, a.status.value, a.result_json is not None) for a in store.attempts("task-one")]))
            self.assertEqual(store.task("task-one").status, TaskStatus.REVIEWED)
            attempts = store.attempts("task-one")
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0].status.value, "reviewed")
            self.assertEqual(len(store.outbox()), 1)
            self.assertEqual(len(correlations), 2)
            self.assertEqual(len(set(correlations)), 1)


    def _resume_ready(self, fixture, seconds=10):
        clock = [1000.0]
        state = NextGenStore(Path(fixture.temp.name) / "recovery", clock=lambda: clock[0],
                             pid_alive=lambda _identity: False)
        config_path, config = fixture.save()
        state.initialize(fixture.binding, config.policy, config.tasks, config.config_digest)
        run = state.acquire_run("recovery-before-expiry", ProcessIdentityPort().current(), lease_seconds=seconds)
        claim = state.claim(run)
        self.assertIsNotNone(claim)
        worker = ProcessIdentity(987654322, "expired-worker-start")
        state.record_worker(claim.lease, worker)
        state.record_cleanup(run.run_id, run.epoch, confirmed=False)
        registry = state.introspect()["run"]
        state.close()
        clock[0] = 1000.0 + seconds
        return config_path, state, registry, clock

    def test_expired_resume_recovers_exact_generation_and_cleans_before_new_run(self):
        self.fixture.add(seconds=200)
        _, config = self.fixture.save()
        clock = [1000.0]

        class RecordingProcesses:
            def __init__(self):
                self.calls = []

            def cleanup(self, targets, **_kwargs):
                self.calls.append(targets)
                return False

        with NextGenStore(Path(self.fixture.temp.name) / "expired-resume",
                          clock=lambda: clock[0], pid_alive=lambda _identity: True) as store:
            store.initialize(self.fixture.binding, config.policy, config.tasks, config.config_digest)
            previous = store.acquire_run("run-before-expiry", ProcessIdentityPort().current(), lease_seconds=60)
            claim = store.claim(previous)
            self.assertIsNotNone(claim)
            worker = ProcessIdentity(987654321, "expired-worker-start")
            store.record_worker(claim.lease, worker)
            self.assertEqual(store.record_cleanup(previous.run_id, previous.epoch, confirmed=False), "unknown")
            clock[0] = 1060.0
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(),
                                 reviewer=DeterministicFixtureReviewer())
            runner.processes = RecordingProcesses()
            recover_calls = []
            recover = store.recover

            def recording_recover(**kwargs):
                recover_calls.append(kwargs)
                return recover(**kwargs)

            store.recover = recording_recover
            resumed = runner.start(resume=True)
            self.assertEqual(recover_calls, [{"expected": (previous.run_id, previous.epoch)}])
            self.assertEqual(runner.processes.calls[0]["owner"].pid, previous.owner.pid)
            self.assertIn(worker, runner.processes.calls[0]["workers"])
            self.assertEqual(runner._cleanup_state, "unknown")
            self.assertNotEqual(resumed.run_id, previous.run_id)
            self.assertGreater(resumed.epoch, previous.epoch)
            events = store.events()
            self.assertTrue(any(event["kind"] == "recovery.completed" for event in events))
            cleanup = store._execute(lambda conn: conn.execute(
                "SELECT key,value FROM metadata WHERE key LIKE ? ORDER BY key",
                ("cleanup:" + previous.run_id + ":%",)).fetchall())
            self.assertEqual([(row["key"], json.loads(row["value"])["disposition"]) for row in cleanup], [
                ("cleanup:" + previous.run_id + ":" + str(previous.epoch), "unknown"),
                ("cleanup:" + previous.run_id + ":" + str(previous.epoch + 1), "unknown"),
            ])
            runner.close()

    def test_explicit_resume_can_initialize_a_fresh_program(self):
        self.fixture.add()
        _, config = self.fixture.save()
        with NextGenStore(Path(self.fixture.temp.name) / "fresh-resume") as store:
            runner = self.runner(store, config, executor=DeterministicFixtureExecutor(),
                                 reviewer=DeterministicFixtureReviewer())
            run = runner.start(resume=True)
            self.assertEqual(store.introspect()["run"]["run_id"], run.run_id)
            self.assertEqual(store.introspect()["run"]["status"], "active")
            runner.close()

    def test_expired_intake_does_not_mask_conflict_non_resume_or_missing_fence(self):
        self.fixture.add(seconds=200)
        _, config = self.fixture.save()
        for mode, expected in (("conflict", "intake:immutable_binding_mismatch"),
                               ("non_resume", "run:lease_expired"),
                               ("missing_fence", "run:lease_expired")):
            with self.subTest(mode=mode):
                clock = [1000.0]
                with NextGenStore(Path(self.fixture.temp.name) / ("expired-" + mode),
                                  clock=lambda: clock[0], pid_alive=lambda _identity: True) as store:
                    store.initialize(self.fixture.binding, config.policy, config.tasks, config.config_digest)
                    run = store.acquire_run("expired-" + mode, ProcessIdentityPort().current(), lease_seconds=60)
                    claim = store.claim(run)
                    store.record_worker(claim.lease, ProcessIdentity(987654320, "expired-worker-start"))
                    runner = self.runner(store, config, executor=DeterministicFixtureExecutor(),
                                         reviewer=DeterministicFixtureReviewer())
                    cleanup_calls = []
                    runner.processes.cleanup = lambda targets, **_kwargs: cleanup_calls.append(targets)
                    clock[0] = 1060.0
                    if mode == "conflict":
                        runner.config_digest = "sha256:" + "0" * 64
                    if mode == "missing_fence":
                        def reject_without_fencing(*_args, **_kwargs):
                            raise StoreError("run:lease_expired")
                        store.initialize = reject_without_fencing
                    with self.assertRaisesRegex(StoreError, expected):
                        runner.start(resume=mode != "non_resume")
                    self.assertEqual(cleanup_calls, [])
                    self.assertFalse(any(event["kind"] == "recovery.completed" for event in store.events()))


class EofWaiterBehaviorTest(unittest.TestCase):
    _OUTPUT_CHILD = (
        "import sys\n"
        "sys.stdin.buffer.read()\n"
        "sys.stdout.buffer.write(b'O' * 9008 + b'out-end\\n')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.write(b'E' * 5008 + b'err-end\\n')\n"
        "sys.stderr.buffer.flush()\n"
    )
    _BLOCKED_CHILD = (
        "import sys, time\n"
        "sys.stdin.buffer.read()\n"
        "time.sleep(5)\n"
    )

    def spawn(self, script):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.devnull,
               "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.Popen([sys.executable, "-I", "-c", script], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, shell=False, start_new_session=True)

    @staticmethod
    def dispose(child):
        if child.poll() is None:
            child.kill()
            try:
                child.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
        for stream in (child.stdin, child.stdout, child.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def test_waiter_preserves_exact_multi_chunk_output_and_retains_streams(self):
        expected_out = b"O" * 9008 + b"out-end\n"
        expected_err = b"E" * 5008 + b"err-end\n"
        for high_fds in (False, True):
            with self.subTest(high_fds=high_fds):
                holders, child = [], None
                try:
                    if high_fds:
                        holders = _hold_high_descriptors()
                        self.assertGreaterEqual(holders[-1], 1024)
                    child = self.spawn(self._OUTPUT_CHILD)
                    read_fds = (child.stdout.fileno(), child.stderr.fileno())
                    if high_fds:
                        self.assertGreater(min(read_fds), 1023)
                    stdout, stderr = EofWaiter(child).communicate(b"fixture input\n", 5)
                    self.assertEqual(stdout, expected_out)
                    self.assertEqual(stderr, expected_err)
                    self.assertEqual((len(stdout), len(stderr)), (9016, 5016))
                    # Closing the selector must not close the child's endpoints.
                    self.assertFalse(child.stdout.closed)
                    self.assertFalse(child.stderr.closed)
                    self.assertIsInstance(os.fstat(read_fds[0]), os.stat_result)
                    self.assertIsInstance(os.fstat(read_fds[1]), os.stat_result)
                    self.assertEqual(child.wait(timeout=2), 0)
                    for stream in (child.stdin, child.stdout, child.stderr):
                        stream.close()
                        self.assertTrue(stream.closed)
                finally:
                    if child is not None:
                        self.dispose(child)
                    _close_descriptors(holders)

    def test_waiter_timeout_is_bounded_and_retains_open_streams(self):
        child = self.spawn(self._BLOCKED_CHILD)
        try:
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                EofWaiter(child).communicate(b"fixture input\n", 0.2)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 3.0)
            self.assertTrue(child.stdin.closed)
            self.assertFalse(child.stdout.closed)
            self.assertFalse(child.stderr.closed)
            os.fstat(child.stdout.fileno())
            os.fstat(child.stderr.fileno())
        finally:
            self.dispose(child)


_HELD_SUPERVISOR = r'''
import os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from sqwidix.nextgen_policy import bind_fixture_root, load_fixture_config
from sqwidix.nextgen_store import NextGenStore
from sqwidix.nextgen_supervisor import DeterministicFixtureExecutor, DeterministicFixtureReviewer, ProgramRunner
class HeldWaiter:
    def __init__(self, child): self.child = child
    def communicate(self, data, timeout):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            time.sleep(0.02)
        raise subprocess.TimeoutExpired(self.child.args, timeout)
config = load_fixture_config(Path(sys.argv[1]), bind_fixture_root(Path(sys.argv[2])))
with NextGenStore(Path(sys.argv[4])) as store:
    runner = ProgramRunner(config.binding, config.policy, config.tasks, config.config_digest,
        executor=DeterministicFixtureExecutor(environ={"PATH": os.environ["PATH"]}, waiter_factory=HeldWaiter),
        reviewer=DeterministicFixtureReviewer(), store=store)
    runner.execute_once()
'''


class ExternalStopTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(self, prefix="stop")
        self.fixture.add()
        self.config_path, _ = self.fixture.save()
        self.state = Path(self.fixture.temp.name) / "external-stop-state"
        self.cli_args = ["nextgen", "--fixture-root", str(self.fixture.root), "--state-dir",
                         str(self.state), "--config", str(self.config_path), "stop"]

    def _stop_live_supervisor(self, *, dedicated, expired=False):
        env = {"PATH": os.environ["PATH"], "HOME": self.fixture.temp.name,
               "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        source = str(Path(__file__).resolve().parents[1] / "src")
        child = subprocess.Popen([sys.executable, "-X", "faulthandler", "-I", "-c", _HELD_SUPERVISOR,
            str(self.config_path), str(self.fixture.root), source, str(self.state)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, start_new_session=dedicated)
        worker = None
        try:
            with NextGenStore(self.state) as store:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    attempts = store.attempts("task-one")
                    if attempts and attempts[-1].worker is not None:
                        worker = attempts[-1].worker
                        owner = ProcessIdentity.from_dict(json.loads(store.introspect()["run"]["owner_json"]))
                        break
                    if child.poll() is not None:
                        self.fail(f"held supervisor exited early with {child.returncode}: " + child.stderr.read().decode())
                    time.sleep(0.02)
                self.assertIsNotNone(worker, "worker identity was not durably recorded")
                self.assertTrue(ProcessIdentityPort().alive(worker))
                self.assertTrue(ProcessIdentityPort().alive(owner))
                if expired:
                    with sqlite3.connect(self.state / "state.sqlite3") as connection:
                        connection.execute("UPDATE runs SET expires=1.0 WHERE singleton=1 AND status='active'")
                from io import StringIO
                output, error = StringIO(), StringIO()
                rc = nextgen_cli(self.cli_args, environ={"PATH": os.environ["PATH"]}, stdout=output, stderr=error)
                self.assertEqual(rc, 0, error.getvalue())
                result = json.loads(output.getvalue())
                self.assertIs(result["stop_requested"], True)
                self.assertIs(result["stopped"], dedicated, result)
                self.assertEqual(result["cleanup"], "confirmed" if dedicated else "unknown")
                if dedicated:
                    child.wait(timeout=5)
                    self.assertFalse(ProcessIdentityPort().alive(owner))
                else:
                    # A shared owner group cannot be signalled safely and must
                    # remain visibly UNKNOWN rather than reporting a stopped run.
                    self.assertIsNone(child.poll())
                    self.assertTrue(ProcessIdentityPort().alive(owner))
                    # Reap this disposable test owner only after proving that
                    # a shared-group stop did not claim false success.
                    child.kill()
                    child.wait(timeout=5)
                repeat_output, repeat_error = StringIO(), StringIO()
                repeat_rc = nextgen_cli(self.cli_args, environ={"PATH": os.environ["PATH"]},
                                        stdout=repeat_output, stderr=repeat_error)
                self.assertEqual(repeat_rc, 0, repeat_error.getvalue())
                repeated = json.loads(repeat_output.getvalue())
                self.assertIs(repeated["stopped"], dedicated, repeated)
                self.assertEqual(repeated["cleanup"], "confirmed" if dedicated else "unknown")
                self.assertFalse(ProcessIdentityPort().alive(worker))
                self.assertFalse((self.fixture.root / "docs" / "one.txt").exists())
                store.close()
        finally:
            processes = ProcessIdentityPort()
            if worker is not None and processes.alive(worker):
                # Test-only last-resort cleanup, still checking pid + start time.
                if hasattr(processes, "cleanup"):
                    processes.cleanup({"owner": None, "workers": [worker]}, timeout_seconds=0.1)
                if processes.alive(worker):
                    os.kill(worker.pid, signal.SIGKILL)
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stdout.close()
            child.stderr.close()

    def test_expired_external_stop_still_cleans_the_real_worker(self):
        self._stop_live_supervisor(dedicated=True, expired=True)

    def test_external_stop_kills_dedicated_owner_and_worker_groups(self):
        self._stop_live_supervisor(dedicated=True)

    def test_shared_owner_group_is_unknown_not_false_success(self):
        self._stop_live_supervisor(dedicated=False)

    def _resume_expired_live_supervisor(self, *, dedicated, public, label):
        fixture = Fixture(self, prefix=label)
        fixture.add()
        config_path, config = fixture.save()
        state = Path(fixture.temp.name) / (label + "-state")
        env = {"PATH": os.environ["PATH"], "HOME": fixture.temp.name,
               "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        source = str(Path(__file__).resolve().parents[1] / "src")
        child = subprocess.Popen([sys.executable, "-X", "faulthandler", "-I", "-c", _HELD_SUPERVISOR,
            str(config_path), str(fixture.root), source, str(state)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, start_new_session=dedicated)
        worker = owner = None
        try:
            with NextGenStore(state) as store:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    attempts = store.attempts("task-one")
                    if attempts and attempts[-1].worker is not None:
                        worker = attempts[-1].worker
                        registry = store.introspect()["run"]
                        owner = ProcessIdentity.from_dict(json.loads(registry["owner_json"]))
                        break
                    if child.poll() is not None:
                        self.fail(f"held supervisor exited early with {child.returncode}: " + child.stderr.read().decode())
                    time.sleep(0.02)
                self.assertIsNotNone(worker, "worker identity was not durably recorded")
                self.assertTrue(ProcessIdentityPort().alive(worker))
                self.assertTrue(ProcessIdentityPort().alive(owner))
                old_run = (registry["run_id"], registry["epoch"])
                with sqlite3.connect(state / "state.sqlite3") as connection:
                    connection.execute("UPDATE runs SET expires=1.0 WHERE singleton=1 AND status='active'")
                if public:
                    root_cli = r'''
import os
import sys
from sqwidix.cli import main
raise SystemExit(main(sys.argv[1:], stdout=sys.stdout, stderr=sys.stderr,
                      environ={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}))
'''
                    done = subprocess.run([sys.executable, "-c", root_cli,
                        "nextgen", "--fixture-root", str(fixture.root), "--state-dir", str(state),
                        "--config", str(config_path), "run-once", "--resume"],
                        env={**env, "PYTHONPATH": source}, cwd=fixture.root,
                        capture_output=True, text=True, timeout=20, check=False)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    result = json.loads(done.stdout)
                else:
                    runner = ProgramRunner(config.binding, config.policy, config.tasks, config.config_digest,
                                           reviewer=DeterministicFixtureReviewer(), store=store)
                    runner.start(resume=True)
                    runner.close()
                    result = {"recovered_cleanup": runner._cleanup_state}
                expected_cleanup = "confirmed" if dedicated else "unknown"
                self.assertEqual(result["recovered_cleanup"], expected_cleanup, result)
                self.assertTrue(any(event["kind"] == "recovery.completed" for event in store.events()))
                cleanup = store._execute(lambda conn: conn.execute(
                    "SELECT value FROM metadata WHERE key LIKE ?", ("cleanup:" + old_run[0] + ":%",)).fetchall())
                self.assertEqual([json.loads(row["value"])["disposition"] for row in cleanup], [expected_cleanup])
                latest = store.introspect()["run"]
                self.assertNotEqual(latest["run_id"], old_run[0])
                self.assertGreater(latest["epoch"], old_run[1])
                if dedicated:
                    child.wait(timeout=5)
                    self.assertFalse(ProcessIdentityPort().alive(owner))
                else:
                    self.assertIsNone(child.poll())
                    self.assertTrue(ProcessIdentityPort().alive(owner))
                    child.kill()
                    child.wait(timeout=5)
                self.assertFalse(ProcessIdentityPort().alive(worker))
                for attempt in store.attempts("task-one"):
                    self.assertFalse(attempt.run_id == old_run[0] and attempt.status.value == "reviewed")
        finally:
            processes = ProcessIdentityPort()
            processes.cleanup({"owner": owner, "workers": [] if worker is None else [worker]}, timeout_seconds=0.1)
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stdout.close()
            child.stderr.close()
            for identity in (owner, worker):
                if identity is None:
                    continue
                deadline = time.monotonic() + 5
                path = Path("/proc") / str(identity.pid)
                while path.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(path.exists(), "test process was not reaped: " + str(identity))

    def test_expired_program_resume_cleans_dedicated_and_shared_live_processes(self):
        for dedicated in (True, False):
            with self.subTest(dedicated=dedicated):
                self._resume_expired_live_supervisor(
                    dedicated=dedicated, public=False, label="expired-program-" + str(dedicated))

    def test_public_run_once_resume_cleans_dedicated_and_shared_live_processes(self):
        for dedicated in (True, False):
            with self.subTest(dedicated=dedicated):
                self._resume_expired_live_supervisor(
                    dedicated=dedicated, public=True, label="expired-cli-" + str(dedicated))


class DirectCliTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(self, prefix="cli")
        self.fixture.add()
        self.config, self.fixture_config = self.fixture.save()
        self.state = (Path(self.fixture.temp.name) / "cli-state").resolve()
        self.home = Path(self.fixture.temp.name) / "home"
        self.home.mkdir()
        self.args = ["nextgen", "--fixture-root", str(self.fixture.root), "--state-dir", str(self.state),
                     "--config", str(self.config)]

    def test_public_run_once_without_resume_preserves_expiry_failure(self):
        with NextGenStore(self.state) as store:
            store.initialize(self.fixture.binding, self.fixture_config.policy,
                             self.fixture_config.tasks, self.fixture_config.config_digest)
            run = store.acquire_run("expired-non-resume", ProcessIdentityPort().current(), lease_seconds=60)
        with sqlite3.connect(self.state / "state.sqlite3") as connection:
            connection.execute("UPDATE runs SET expires=1.0 WHERE run_id=?", (run.run_id,))
        from io import StringIO
        output, error = StringIO(), StringIO()
        rc = nextgen_cli([*self.args, "run-once"], environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                         stdout=output, stderr=error)
        self.assertEqual(rc, 2, output.getvalue())
        self.assertEqual(json.loads(error.getvalue())["error"], "run:lease_expired")
        with NextGenStore(self.state) as store:
            self.assertEqual(store.introspect()["run"]["status"], "fenced")
            self.assertFalse(any(event["kind"] == "recovery.completed" for event in store.events()))

    def test_status_json_reports_capacity_without_writing(self):
        from io import StringIO
        with NextGenStore(self.state) as store:
            store.initialize(self.fixture.binding, self.fixture_config.policy,
                             self.fixture_config.tasks, self.fixture_config.config_digest)
            before = store.status()
            position = store.event_position()
        out, err = StringIO(), StringIO()
        rc = nextgen_cli([*self.args, "status"], environ={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                         stdout=out, stderr=err)
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["command"], "status")
        self.assertEqual(json.dumps(payload["status"], sort_keys=True), json.dumps(before, sort_keys=True))
        self.assertEqual(payload["status"]["capacity"], {
            "max_pending_candidates": 1, "pending_review_candidates": 0,
            "new_candidate_admitted": True, "queued": 1,
            "retry_wait": 0, "backoff_waiting": 0})
        with NextGenStore(self.state) as store:
            self.assertEqual(store.event_position(), position)

    def test_plugin_contract_and_four_direct_commands(self):
        self.assertEqual(tuple(plugin.name for plugin in PLUGINS), ("nextgen",))
        self.assertFalse(PLUGINS[0].needs_config)
        commands = (("status", 0), ("start", 0), ("run-once", 0), ("stop", 0))
        for command, expected in commands:
            from io import StringIO
            out, err = StringIO(), StringIO()
            rc = nextgen_cli([*self.args, command], environ={"PATH": os.environ["PATH"]}, stdout=out, stderr=err)
            self.assertEqual(rc, expected, err.getvalue())
            self.assertEqual(json.loads(out.getvalue())["command"], command)
            self.assertEqual(err.getvalue(), "")
        self.assertEqual((self.fixture.root / "docs" / "one.txt").read_text(), "verified fixture result\n")
        for bad in (["run-once", *self.args[1:]], ["nextgen", "run-once"], ["nextgen", *self.args[1:], "unknown"]):
            out, err = StringIO(), StringIO()
            rc = nextgen_cli(bad, environ={"PATH": os.environ["PATH"]}, stdout=out, stderr=err)
            self.assertEqual(2, rc, err.getvalue())

    def test_optional_module_absence_keeps_core_cli_and_registry_available(self):
        import contextlib
        import importlib.util
        import sys
        from io import StringIO
        from unittest.mock import patch
        from sqwidix import cli_plugins
        from sqwidix.cli import main
        actual_find_spec = importlib.util.find_spec
        def absent(name, package=None):
            if (name, package) == (".nextgen_supervisor", "harness"):
                return None
            return actual_find_spec(name, package)
        with patch.object(cli_plugins, "find_spec", side_effect=absent):
            names = {plugin.name for plugin in cli_plugins.discover_plugins()}
            self.assertNotIn("nextgen", names)
            self.assertTrue(names)
            self.assertEqual(main(["surfaces", "--json"], stdout=StringIO(),
                stderr=StringIO(), environ={"PATH": os.environ["PATH"], "HOME": str(self.home)}), 0)
            with patch.object(sys, "argv", ["sqwidix", "--version"]), contextlib.redirect_stdout(StringIO()):
                with self.assertRaises(SystemExit) as exited:
                    main(["--version"], stdout=StringIO(), stderr=StringIO())
                self.assertEqual(exited.exception.code, 0)

    def test_closed_output_reports_a_failure_without_reopening_execution(self):
        from io import StringIO
        class ClosedOutput(StringIO):
            def write(self, data):
                raise BrokenPipeError("closed fixture stdout")
        error = StringIO()
        self.assertEqual(nextgen_cli([*self.args, "run-once"], stdout=ClosedOutput(),
            stderr=error, environ={"PATH": os.environ["PATH"]}), 2)
        self.assertIn("error", json.loads(error.getvalue()))
        with NextGenStore(self.state) as store:
            self.assertEqual(store.task("task-one").status, TaskStatus.REVIEWED)
            self.assertEqual(len(store.attempts("task-one")), 1)
            self.assertEqual(store.outbox()[0].status, "pending")
        self.assertEqual(nextgen_cli([*self.args, "run-once"], stdout=StringIO(),
            stderr=error, environ={"PATH": os.environ["PATH"]}), 0)
        with NextGenStore(self.state) as store:
            self.assertEqual(len(store.attempts("task-one")), 1)

    def test_root_cli_subprocess_with_unmodified_parent_discovery(self):
        # Uses the actual parent-owned optional discovery seam from this branch.
        code = r'''
import sys
from sqwidix.cli import main
raise SystemExit(main(sys.argv[1:], stdout=sys.stdout, stderr=sys.stderr, environ={"PATH": "/usr/bin:/bin"}))
'''
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home),
               "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
               "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        for command in ("start", "run-once", "status", "stop", "status"):
            done = subprocess.run([sys.executable, "-c", code, "nextgen", "--fixture-root", str(self.fixture.root),
                "--state-dir", str(self.state), "--config", str(self.config), command],
                env=env, cwd=self.fixture.root, capture_output=True, text=True, timeout=20, check=False)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["command"], command)
            self.assertNotIn("api_key", done.stderr)
        self.assertEqual((self.fixture.root / "docs" / "one.txt").read_text(), "verified fixture result\n")
        done = subprocess.run([sys.executable, "-c", code, "nextgen", "--fixture-root", str(self.fixture.root),
            "--state-dir", str(self.state), "--config", str(self.config), "run-once"],
            env=env, cwd=self.fixture.root, capture_output=True, text=True, timeout=20, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("run:", done.stderr)
        self.assertEqual(subprocess.run([sys.executable, "-c", code, "--help"], env=env,
            cwd=self.fixture.root, capture_output=True, text=True, timeout=20, check=False).returncode, 0)


if __name__ == "__main__":
    unittest.main()
