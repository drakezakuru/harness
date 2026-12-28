"""Real-child composition tests; all model routes are local deterministic fixtures."""
import hashlib
import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from sqwidix.model import ModelReply
from sqwidix.nextgen_policy import FIXTURE_MARKER, NextGenPolicy, bind_fixture_root
from sqwidix.nextgen_program_adapter import (
    FixtureReviewerGateway, NextGenProgramAdapter, NextGenProgramError,
)
from sqwidix.nextgen_program_store import GenerationNonpass
from sqwidix.nextgen_review_artifact import ReviewArtifact
from sqwidix.nextgen_review_models import Budget
from sqwidix.nextgen_store import NextGenStore, StoreError
from sqwidix.nextgen_supervisor import ProgramRunner
from sqwidix.nextgen_work import (
    AttemptBudget, AttemptLease, OwnerGrant, RetryPolicy, StopSemantics, TaskStatus, WorkIntent, canonical_json,
)
from sqwidix.review_pipeline import ReviewSpec, RouteReply, TrustedCheck
from sqwidix.nextgen_review_models import ReviewerProfile


class _RejectSecretGateway(FixtureReviewerGateway):
    """A valid review finding whose raw output is unfit for durable evidence."""

    sentinel = "sk-" + "fixtureOnlyDoNotUse0123456789"

    def complete(self, profile, messages, *, remaining_seconds):
        observed = super().complete(profile, messages, remaining_seconds=remaining_seconds)
        raw = json.loads(observed.reply.text)
        raw["verdict"] = "fail"
        raw["findings"] = [{"finding_id": "synthetic-unreviewable", "severity": "high",
            "title": "Synthetic secret fixture", "reason": "test private receipt handling",
            "evidence": self.sentinel, "suggested_fix": "never promote raw reviewer output"}]
        return RouteReply(ModelReply(json.dumps(raw)), observed.provider_identity, observed.model_identity,
                          observed.fallback_identities)


def hanging_program_builder(spec, candidate: Path, state: Path):
    """A local child whose real process group is terminated by its owner."""
    time.sleep(30)
    raise AssertionError("the owned timeout must terminate this fixture child")


class IsolatedProgram(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nextgen-program-")
        root = Path(self.temp.name)
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        self.home = root / "home"
        self.tmp = root / "tmp"
        self.home.mkdir(mode=0o700)
        self.tmp.mkdir(mode=0o700)
        self.old_env = os.environ.copy()
        os.environ.clear()
        os.environ.update(HOME=str(self.home), TMPDIR=str(self.tmp),
            PATH="/usr/local/bin:/usr/bin:/bin", GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        base = root / "base"
        base.mkdir()
        self.git(base, "init", "-q", "-b", "main")
        (base / "README").write_text("local fixture\n")
        self.git(base, "add", ".")
        self.commit_git(base, "base")
        self.rootdir = root / "fixture worktree"
        self.branch = "impl/nextgen-fixture-composition"
        self.git(base, "worktree", "add", "-q", "-b", self.branch, str(self.rootdir))
        (self.rootdir / "docs").mkdir()
        (self.rootdir / FIXTURE_MARKER).write_text(canonical_json({"schema_version": 1,
            "program_id": "fixture-composition", "root": str(self.rootdir), "fixture": True}))
        self.binding = bind_fixture_root(self.rootdir)
        self.git(self.rootdir, "add", ".")
        self.commit_git(self.rootdir, "fixture base")
        self.parent_base_sha = self.git(self.rootdir, "rev-parse", "HEAD")
        self.binding = bind_fixture_root(self.rootdir)
        self.grant = OwnerGrant(self.binding.program_id, "fixture-grant", 1,
            "fixture:out-of-band-owner-approval", ("fixture.process",),
            ("deterministic-fixture",), ("docs/**", "fixtures/**", str(FIXTURE_MARKER)))
        self.intent = WorkIntent(program_id=self.binding.program_id,
            task_id="task-composition", stable_task_key="task-composition",
            title="Deterministic detached fixture", source_ref="fixture:typed-input",
            parent_id=None, parent_attempt_id=None, branch=self.branch, worktree=".",
            session_id="fixture-builder-session", grant=self.grant, owner_id="human:fixture-owner",
            selected_action="fixture.process",
            selected_input_json=canonical_json({"target": "docs/one.txt", "content": "fixture-v2\n"}),
            owned_paths=("docs/one.txt",), tools=("deterministic-fixture",),
            parent_base_sha=self.parent_base_sha, evidence_paths=("docs/one.txt",),
            budget=AttemptBudget(seconds=30.0, steps=4, cycles=3),
            retry=RetryPolicy(max_attempts=2, backoff_seconds=0.0),
            stop=StopSemantics(cancel_grace_seconds=0.1, pause_between_attempts=False),
            accepted_intent=True, fixture=True, priority=0)
        self.policy = NextGenPolicy(self.grant, max_pending_candidates=1)
        self.store = NextGenStore(root / "state")
        self.runner = ProgramRunner(self.binding, self.policy, (self.intent,),
            "sha256:" + "a" * 64, store=self.store)
        self.claim = None
        self.adapter = NextGenProgramAdapter(self.binding,
            state_root=root / "state/composition", seconds=25.0)

    def tearDown(self):
        try:
            self.runner.close()
        finally:
            os.environ.clear()
            os.environ.update(self.old_env)
            # Phase 3 deliberately seals evidence directories read-only. They
            # are all private fixtures owned by this test, not shared state.
            for current, _directories, _files in os.walk(self.temp.name):
                Path(current).chmod(0o700)
            self.temp.cleanup()

    def fresh_attempt(self):
        """Reset the complete private fixture before replaying the same intent."""
        self.tearDown()
        self.setUp()
        return self.prepare()

    def prepare(self):
        if self.claim is None:
            self.runner.start()
            self.claim = self.store.claim(self.runner._run)
            self.store.prepare_execution(self.claim.lease, {"docs/one.txt": None})
        return self.claim

    @staticmethod
    def git(cwd, *args):
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
            text=True, timeout=10, check=False)
        if result.returncode:
            raise AssertionError("isolated fixture git command failed")
        return result.stdout.strip()

    @staticmethod
    def commit_git(cwd, message):
        IsolatedProgram.git(cwd, "-c", "user.name=Local Fixture", "-c",
            "user.email=fixture@localhost", "commit", "-q", "-m", message)


class ProgramAdapterTest(IsolatedProgram):
    def prepare_timeout(self, *, claim=True):
        """Spend the real task wall budget in the registered builder child."""
        self.intent = replace(self.intent, budget=replace(self.intent.budget, seconds=1.0))
        self.runner = ProgramRunner(self.binding, self.policy, (self.intent,),
            "sha256:" + "a" * 64, store=self.store, program_adapter=self.adapter)
        if claim:
            self.prepare()
        else:
            self.runner.start()
        original_spec = self.adapter._spec
        def hanging_spec(request):
            return replace(original_spec(request),
                           runtime_adapter="test_nextgen_program_adapter:hanging_program_builder")
        self.adapter._spec = hanging_spec

    def test_builder_timeout_preserves_process_exit_and_canonical_nonpass(self):
        self.prepare_timeout()
        result_path = (Path(self.temp.name) / "state" / "composition" / "executor" /
            ("gen-" + self.claim.lease.attempt_id) / "results" / ("gen-" + self.claim.lease.attempt_id + ".json"))
        try:
            nonpass = self.adapter.generate(self.runner, self.claim)
        except Exception as exc:
            history = self.store.program().records(self.claim.lease)
            observed = [{"pid": item["record"].identity.pid, "pgid": item["record"].pgid,
                "returncode": item["process"].poll(), "group_reaped": item["evidence"].group_reaped,
                "waiter_observed_exit": item["evidence"].waiter_observed_exit}
                for item in self.adapter.registry if item["evidence"] is not None]
            self.fail("timeout returned " + type(exc).__name__ + ": " + str(exc) +
                "; sidecar kinds=" + repr([item["kind"] for item in history]) +
                "; process exit=" + repr(observed) +
                "; sealed result=" + (result_path.read_text() if result_path.is_file() else "MISSING"))

        self.assertIsInstance(nonpass, GenerationNonpass)
        self.assertEqual(nonpass.status, "unknown")
        self.assertIn(nonpass.reason, {"builder_timeout", "executor_deadline_exceeded"})
        sealed = json.loads(result_path.read_text())
        self.assertEqual(sealed["status"], "inconclusive")
        self.assertEqual(sealed["reason"], nonpass.reason)
        self.assertFalse(sealed["candidate_sha"])
        self.assertFalse(sealed["artifact_path"])
        self.assertEqual(nonpass.result_path, str(result_path.resolve()))
        self.assertEqual(nonpass.result_sha256,
                         hashlib.sha256(result_path.read_bytes().rstrip(b"\n")).hexdigest())
        diagnostic = json.loads(Path(sealed["diagnostic_path"]).read_text())
        self.assertEqual(diagnostic["execution_state"], "terminated")
        self.assertFalse(diagnostic["candidate_retained"])

        history = self.store.program().records(self.claim.lease)
        exits = [item["record"] for item in history
                 if item["kind"] == "process" and "evidence" in item["record"]]
        nonpasses = [item["record"] for item in history if item["kind"] == "nonpass"]
        self.assertEqual(len(exits), 1)
        self.assertEqual(nonpasses, [nonpass.to_dict()])
        self.assertEqual(GenerationNonpass.from_dict(nonpasses[0]), nonpass)
        self.assertFalse(any(item["kind"] == "candidate" for item in history))
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")

        self.assertEqual(len(nonpass.processes), 1)
        component = nonpass.processes[0]
        self.assertEqual(component.to_dict(), exits[0])
        self.assertTrue(component.evidence.waiter_observed_exit)
        self.assertTrue(component.evidence.group_reaped)
        self.assertNotEqual(component.evidence.exit_code, 0)
        self.assertEqual(component.observation.component, "builder")
        self.assertEqual(component.observation.identity, self.store.component_processes(self.claim.lease.attempt_id)[0])
        self.assertEqual(component.observation.pgid, component.observation.identity.pid)
        from sqwidix.nextgen_supervisor import ProcessIdentityPort
        self.assertFalse(ProcessIdentityPort().alive(component.observation.identity))
        with self.assertRaises(ProcessLookupError):
            os.killpg(component.observation.pgid, 0)

        digests = [item["record_digest"] for item in history]
        for _repeat in range(2):
            self.assertTrue(self.adapter.interrupt())
            self.assertEqual([item["record_digest"] for item in self.store.program().records(self.claim.lease)],
                             digests)
        with self.assertRaisesRegex(NextGenProgramError, "program:terminal_record_duplicate"):
            self.adapter._append_terminated("process", component.to_dict(), component)
        for label, stale in (("epoch", replace(self.claim.lease, epoch=self.claim.lease.epoch + 1)),
                             ("attempt", replace(self.claim.lease, attempt_id="attempt-stale")),
                             ("task", replace(self.claim.lease, task_id="task-stale")),
                             ("run", replace(self.claim.lease, run_epoch=self.claim.lease.run_epoch + 1))):
            with self.subTest(stale_lease=label), self.assertRaises(StoreError):
                self.store._checkpoint_terminal_process(stale, component)
        self.assertEqual([item["record_digest"] for item in self.store.program().records(self.claim.lease)],
                         digests)
        # The accepted-candidate path did not acquire any late-write right.
        with self.assertRaises(StoreError):
            self.store.program().append(self.claim.lease, "candidate", {"untrusted": "terminal-noop"})
        with self.assertRaises(StoreError):
            self.adapter.generate(self.runner, self.claim)
        self.assertEqual(len(self.adapter.registry), 1)

        parent_task = self.store.task(self.intent.task_id)
        parent_attempts = self.store.attempts(self.intent.task_id)
        parent_events = self.store.events()
        for _repeat in range(2):
            self.store.record_generation_nonpass(self.claim.lease, nonpass)
            self.assertEqual(self.store.task(self.intent.task_id), parent_task)
            self.assertEqual(self.store.attempts(self.intent.task_id), parent_attempts)
            self.assertEqual(self.store.events(), parent_events)
        self.assertEqual(parent_task.status, TaskStatus.BLOCKED)
        self.assertEqual(parent_task.reason, "attempt.budget_exhausted")
        self.assertEqual(len(parent_attempts), 1)
        self.assertFalse(self.runner.execute_once(self.runner._run))
        self.assertFalse(self.store.outbox())
        self.assertEqual([item["record_digest"] for item in self.store.program().records(self.claim.lease)],
                         digests)

    def test_runner_timeout_closes_with_one_attempt_and_no_retry_or_outbox(self):
        self.prepare_timeout(claim=False)
        self.assertTrue(self.runner.execute_once(self.runner._run))
        task = self.store.task(self.intent.task_id)
        self.assertEqual(task.status, TaskStatus.BLOCKED)
        self.assertEqual(len(self.store.attempts(self.intent.task_id)), 1)
        history = self.store.program().records(self.adapter.lease)
        self.assertEqual(len([item for item in history if item["kind"] == "nonpass"]), 1)
        self.assertEqual(len([item for item in history
                              if item["kind"] == "process" and "evidence" in item["record"]]), 1)
        self.assertFalse(any(item["kind"] == "candidate" for item in history))
        self.assertFalse(self.store.outbox())
        digests = [item["record_digest"] for item in history]
        for _repeat in range(2):
            self.assertTrue(self.adapter.interrupt())
            self.assertFalse(self.runner.execute_once(self.runner._run))
            self.assertEqual([item["record_digest"] for item in self.store.program().records(self.adapter.lease)],
                             digests)
        self.assertEqual(len(self.adapter.registry), 1)

    def test_unknown_timeout_disposition_never_becomes_terminal_proof(self):
        self.prepare_timeout()
        self.runner.processes.cleanup = lambda *_args, **_kwargs: False
        with self.assertRaisesRegex(NextGenProgramError, "program:process_disposition_unknown"):
            self.adapter.generate(self.runner, self.claim)
        history = self.store.program().records(self.claim.lease)
        self.assertEqual([item["kind"] for item in history], ["process"])
        self.assertEqual(len(self.adapter.registry), 1)
        proof = self.adapter.registry[0]["evidence"]
        self.assertTrue(proof.waiter_observed_exit)
        self.assertFalse(proof.group_reaped)
        self.assertFalse(any(item["kind"] in {"candidate", "nonpass"} for item in history))
        self.assertFalse(self.adapter.interrupt())
        self.assertEqual([item["record_digest"] for item in self.store.program().records(self.claim.lease)],
                         [item["record_digest"] for item in history])
        self.assertFalse(self.store.outbox())

    def test_missing_parent_wait_observation_never_becomes_terminal_proof(self):
        self.prepare_timeout()
        real_processes = self.adapter._processes
        def missing_wait_observation():
            for item in self.adapter.registry:
                process = item["process"]
                process.poll = lambda: None
                def no_matching_wait(*_args, **_kwargs):
                    raise subprocess.TimeoutExpired("owned-fixture", 0)
                process.wait = no_matching_wait
            return real_processes()
        self.adapter._processes = missing_wait_observation
        with self.assertRaisesRegex(NextGenProgramError, "program:process_disposition_unknown"):
            self.adapter.generate(self.runner, self.claim)
        history = self.store.program().records(self.claim.lease)
        self.assertEqual([item["kind"] for item in history], ["process"])
        proof = self.adapter.registry[0]["evidence"]
        self.assertFalse(proof.waiter_observed_exit)
        self.assertEqual(proof.exit_code, -1)
        self.assertFalse(any(item["kind"] in {"candidate", "nonpass"} for item in history))
        self.assertFalse(self.store.outbox())

    def test_real_builder_records_detached_candidate(self):
        self.prepare()
        execution = self.adapter.generate(self.runner, self.claim)
        composition = Path(self.temp.name) / "state" / "composition"
        self.assertEqual(stat.S_IMODE((composition / "executor").stat().st_mode), 0o700,
                         "the executor parent must be private before the frozen child producer runs")
        self.assertEqual(execution.candidate.parent_base_sha, self.parent_base_sha)
        self.assertNotEqual(execution.candidate.candidate_sha, self.parent_base_sha)
        view = ReviewArtifact(Path(execution.candidate.artifact_path)).validated_read()
        self.assertEqual(view.candidate.candidate_sha, execution.candidate.candidate_sha)
        self.assertEqual(len(execution.processes), 1)
        process = execution.processes[0]
        self.assertEqual(process.observation.component, "builder")
        self.assertTrue(process.evidence.group_reaped)
        self.assertTrue(process.evidence.waiter_observed_exit)
        self.assertEqual(process.evidence.exit_code, 0)
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")
        self.assertEqual(self.store.task(self.claim.lease.task_id).status.value, "review_wait")

    def test_review_receipt_secret_becomes_nonpass(self):
        self.prepare()
        self.adapter.gateway_factory = lambda _modes: _RejectSecretGateway()
        _execution, observed = self.review_generated()
        self.assertEqual(observed.review.verdict, "inconclusive")
        self.assert_nonpass_review(observed)
        result = Path(observed.review.result_path).read_bytes()
        self.assertNotIn(_RejectSecretGateway.sentinel.encode(), result)
        receipts = list(Path(observed.review.result_path).parent.glob("processes/*/process-receipt.json"))
        self.assertEqual(len(receipts), 2)
        for path in receipts:
            proof = json.loads(path.read_bytes())
            self.assertEqual(proof["evidence_state"], "redacted")
            self.assertIn("secret_content_unreviewable", proof["redactions"].values())
            self.assertNotIn(_RejectSecretGateway.sentinel.encode(), path.read_bytes())
        sidecar = (Path(self.temp.name) / "state" / "composition" / "state.sqlite3").read_bytes()
        self.assertNotIn(_RejectSecretGateway.sentinel.encode(), sidecar)

    def test_truncated_and_unavailable_reviews_have_stable_typed_reasons(self):
        for mode, expected in (("truncate", "review_output_truncated"),
                               ("unavailable", "profile_unavailable")):
            saved_environment = self.old_env
            self.runner.close()
            self.store.close()
            self.temp.cleanup()
            self.setUp()
            self.old_env = saved_environment
            self.prepare()
            self.adapter.gateway_modes = {"technical": mode, "client": mode}
            execution, observed = self.review_generated()
            self.assertEqual(observed.review.verdict, "inconclusive")
            reasons = json.loads(Path(observed.review.result_path).read_text())["reasons"]
            self.assertTrue({"technical:" + expected, "client:" + expected}.issubset(reasons), reasons)
            self.assert_nonpass_review(observed)
            self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def test_cancel_after_spawn_kills_and_records_real_builder(self):
        runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
                                               "sha256:" + "a" * 64, store=self.store)
        adapter = runner.program_adapter
        original = adapter._spawn
        def cancel_after_registration(component, *args, **kwargs):
            child = original(component, *args, **kwargs)
            if component == "builder":
                adapter.cancel.request("interrupt", reason="fixture-real-cancel")
            return child
        adapter._spawn = cancel_after_registration
        self.assertEqual(runner.run_bounds(1)["selected"], 1)
        task = self.store.task(self.intent.task_id)
        self.assertNotEqual(task.status, TaskStatus.REVIEWED)
        self.assertFalse(self.store.outbox())
        attempt = self.store.attempts(self.intent.task_id)[0]
        lease = AttemptLease(self.intent.task_id, attempt.attempt_id, attempt.lease_epoch,
                             attempt.run_id, attempt.run_epoch, attempt.task_revision)
        nonpass = next(item["record"] for item in self.store.program().records(lease)
                       if item["kind"] == "nonpass")
        self.assertEqual(nonpass["status"], "cancelled")
        self.assertTrue(nonpass["result_path"])
        self.assertEqual(len(nonpass["processes"]), 1)
        proof = nonpass["processes"][0]
        self.assertTrue(proof["evidence"]["waiter_observed_exit"])
        self.assertTrue(proof["evidence"]["group_reaped"])
        self.assertNotEqual(proof["evidence"]["exit_code"], 0)
        from sqwidix.nextgen_supervisor import ProcessIdentityPort
        self.assertFalse(any(ProcessIdentityPort().alive(item) for item in
                             self.store.component_processes(attempt.attempt_id)))
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def write_cli_config(self, mode="deterministic-composition-v1", *, inside=False):
        path = (self.rootdir / "fixtures" / "composition.json" if inside else
                Path(self.temp.name) / "cli-configs" / "composition.json")
        path.parent.mkdir(exist_ok=True, mode=0o700)
        raw = {"schema_version": 1, "mode": mode, "fixture": True,
               "program_id": self.binding.program_id, "grant": self.grant.to_dict(),
               "tasks": [self.intent.to_dict()]}
        path.write_text(canonical_json(raw))
        path.chmod(0o600)
        return path

    def test_direct_composition_cli_config_and_authority_fences(self):
        from sqwidix.nextgen_supervisor import nextgen_cli
        from io import StringIO
        path = self.write_cli_config()
        state = Path(self.temp.name) / "cli-composition"
        output, error = StringIO(), StringIO()
        args = ["nextgen", "--fixture-root", str(self.rootdir), "--state-dir", str(state),
                "--config", str(path), "run-once", "--program-adapter", "local-deterministic-program"]
        self.assertEqual(nextgen_cli(args, environ=os.environ, stdout=output, stderr=error), 0, error.getvalue())
        result = json.loads(output.getvalue())
        self.assertEqual(result["mode"], "deterministic-composition-v1")
        self.assertEqual(result["tasks"][0]["status"], "reviewed")
        self.assertFalse(result["integrated"])
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")
        self.assertFalse((self.rootdir / "docs" / "one.txt").exists())
        for index, (mode, adapter, reason) in enumerate((
                ("deterministic-composition-v1", False, "program:explicit_adapter_required"),
                ("deterministic-fixture-v1", True, "program:explicit_fixture_mode_required"))):
            config = self.write_cli_config(mode, inside=mode == "deterministic-fixture-v1")
            argv = ["nextgen", "--fixture-root", str(self.rootdir), "--state-dir",
                    str(Path(self.temp.name) / ("rejected-cli-" + str(index))), "--config", str(config), "run-once"]
            if adapter:
                argv.extend(("--program-adapter", "local-deterministic-program"))
            output, error = StringIO(), StringIO()
            self.assertEqual(nextgen_cli(argv, environ=os.environ, stdout=output, stderr=error), 2)
            self.assertEqual(json.loads(error.getvalue()), {"error": reason})
            refused_state = Path(self.temp.name) / ("rejected-cli-" + str(index))
            self.assertFalse(refused_state.exists())
        output, error = StringIO(), StringIO()
        self.assertEqual(nextgen_cli(["nextgen", "--root", str(self.rootdir), "--state-dir", str(state),
            "--config", str(path), "run-once", "--program-adapter", "local-deterministic-program"],
            environ=os.environ, stdout=output, stderr=error), 2)
        self.assertEqual(json.loads(error.getvalue()), {"error": "root:prebound_adapter_required"})

    def test_composition_stop_requires_and_forwards_explicit_adapter(self):
        from sqwidix.nextgen_supervisor import nextgen_cli
        from io import StringIO
        config = self.write_cli_config()
        state = Path(self.temp.name) / "composition-stop"
        argv = ["nextgen", "--fixture-root", str(self.rootdir), "--state-dir", str(state),
                "--config", str(config), "stop"]
        output, error = StringIO(), StringIO()
        self.assertEqual(nextgen_cli(argv, environ=os.environ, stdout=output, stderr=error), 2)
        self.assertEqual(json.loads(error.getvalue()), {"error": "program:explicit_adapter_required"})
        self.assertFalse(state.exists())
        explicit = [*argv, "--program-adapter", "local-deterministic-program"]
        output, error = StringIO(), StringIO()
        self.assertEqual(nextgen_cli(explicit, environ=os.environ, stdout=output, stderr=error), 0,
                         error.getvalue())
        result = json.loads(output.getvalue())
        self.assertTrue(result["stop_requested"])
        self.assertTrue(result["stopped"])
        self.assertEqual(result["cleanup"], "confirmed")
        self.assertTrue(result["status"]["initialized"])

    def test_explicit_declared_fallback_identity_is_preserved(self):
        self.prepare()
        self.adapter.gateway_modes = {"technical": "fallback", "client": "fallback"}
        execution, observed = self.review_generated()
        self.assertEqual(observed.review.verdict, "accepted", observed.review.reason)
        self.store.record_generation_review(self.claim.lease, observed)
        saved = json.loads(Path(observed.review.result_path).read_text())
        for name in ("technical", "client"):
            self.assertEqual(saved["attempts"][0][name]["provider_identity"], "local.fixture-fallback")
            self.assertEqual(len(saved["attempts"][0][name]["fallback_identities"]), 1)

    def test_two_real_reviewers_persist_accepted_detached_handoff(self):
        self.prepare()
        execution = self.adapter.generate(self.runner, self.claim)
        transmission = self.store.review_pending(self.claim.lease)
        observed = self.adapter.review(self.runner, self.claim, execution.candidate,
                                       correlation_id=transmission.correlation_id)
        self.assertEqual(observed.review.verdict, "accepted", observed.review.reason)
        self.assertEqual(self.adapter.allocation.steps, self.intent.budget.steps)
        returned_budget = json.loads(Path(observed.review.result_path).read_text())["budget"]
        self.assertEqual(returned_budget["steps_reported"], 2)
        self.assertEqual(returned_budget["remaining_steps"], 0)
        reservations = [item for item in self.store.program().records(self.claim.lease)
                        if item["kind"] == "review_reserved"]
        self.assertEqual(len(reservations), 1)
        self.assertEqual(reservations[0]["record"]["steps"], 2)
        self.assertEqual(self.store._composition_step_usage(self.claim.lease, execution,
            self.store._reopen_generation(execution)[1]), 4)
        roles = [item.observation.component for item in observed.execution.processes]
        self.assertEqual(roles.count("technical"), 1)
        self.assertEqual(roles.count("client"), 1)
        request_root = Path(observed.review.result_path).parent
        process_root = request_root / "processes"
        session_directories = tuple(path for path in process_root.iterdir() if path.is_dir())
        self.assertEqual(len(session_directories), 2)
        for directory in (request_root.parent, request_root, process_root, *session_directories):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode) & 0o077, 0,
                             f"review parent must be private under the host's default umask: {directory}")
        self.store.record_generation_review(self.claim.lease, observed)
        task = self.store.task(self.claim.lease.task_id)
        self.assertEqual(task.status.value, "reviewed")
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        delivery = self.store.outbox()[0]
        self.assertEqual(delivery.delivery_id, "generation:" + self.claim.lease.attempt_id)
        self.assertEqual(delivery.idempotency_key, "nextgen:generation:" + self.claim.lease.attempt_id)
        self.assertEqual(delivery.payload["integration"], "pending-separate-integrator")
        self.assertEqual(delivery.payload["candidate_ref"], execution.candidate.to_dict())
        self.assertEqual(delivery.payload["parent_effects"], "not-applicable-detached-generation")
        self.assertEqual(delivery.status, "pending")

    def review_generated(self):
        execution = self.adapter.generate(self.runner, self.claim)
        transmission = self.store.review_pending(self.claim.lease)
        return execution, self.adapter.review(self.runner, self.claim, execution.candidate,
                                              correlation_id=transmission.correlation_id)

    def test_rejecting_pair_is_never_an_accepted_handoff(self):
        self.prepare()
        self.adapter.gateway_modes = {"technical": "reject", "client": "reject"}
        execution, observed = self.review_generated()
        self.assertEqual(observed.review.verdict, "repair_required", observed.review.reason)
        self.store.record_generation_review(self.claim.lease, observed)
        self.assertNotEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def assert_nonpass_review(self, observed=None):
        if observed is None:
            _execution, observed = self.review_generated()
        else:
            saved = [item["record"]["candidate"] for item in self.store.program().records(self.claim.lease)
                     if item["kind"] == "candidate"]
            self.assertEqual(saved, [observed.review.candidate.to_dict()])
        self.assertNotEqual(observed.review.verdict, "accepted")
        self.store.record_generation_review(self.claim.lease, observed)
        self.assertNotEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertTrue(any(item["kind"] == "reviewed"
                            for item in self.store.program().records(self.claim.lease)))
        sentinel = "sk-" + "Aa0" * 10
        for path in (Path(self.temp.name) / "state" / "composition" / "review").glob("**/*.json"):
            if path.name in {"child-result.json", "request.json", "whole-input.json", "stdout", "stderr"}:
                # Raw process diagnostics are private, never durable review
                # evidence. The sealed receipt must record their redaction.
                continue
            self.assertNotIn(sentinel.encode(), path.read_bytes())
        self.assertNotIn(sentinel, canonical_json(self.store.events()))

    def test_review_cancellation_is_a_typed_nonpass(self):
        self.prepare()
        execution = self.adapter.generate(self.runner, self.claim)
        self.adapter.cancel.request("interrupt", reason="fixture-cancel")
        transmission = self.store.review_pending(self.claim.lease)
        observed = self.adapter.review(self.runner, self.claim, execution.candidate,
                                       correlation_id=transmission.correlation_id)
        self.assertNotEqual(observed.review.verdict, "accepted")
        self.store.record_generation_review(self.claim.lease, observed)
        self.assertNotEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def test_unavailable_trusted_reviewer_is_a_typed_nonpass(self):
        self.prepare()
        self.adapter.gateway_modes = {"technical": "truncate", "client": "truncate"}
        _execution, observed = self.review_generated()
        self.assertEqual(observed.review.verdict, "inconclusive")
        self.assert_nonpass_review(observed)

    def test_arbitrary_check_command_is_not_an_acceptance_authority(self):
        for checks in ((TrustedCheck("noop", ("/bin/true",), 1.0),),
                       (TrustedCheck("failure", ("/bin/false",), 1.0),)):
            with self.subTest(executable=checks[0].argv[0]):
                with self.assertRaisesRegex(Exception, "trusted_checks_derived_from_intent"):
                    NextGenProgramAdapter(self.binding, state_root=Path(self.temp.name) / "state/composition",
                                          checks=checks)
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)

    def test_runner_persists_generation_cancel_without_dummy_success(self):
        self.runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
                                                   "sha256:" + "a" * 64, store=self.store)
        self.runner.program_adapter.cancel.request("interrupt", reason="fixture-cancel")
        self.assertTrue(self.runner.execute_once(self.runner._run))
        self.assertNotEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertFalse(self.store.outbox())
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
    def test_trusted_runner_reviews_without_parent_mutation(self):
        self.runner = ProgramRunner.trusted_fixture(self.binding, self.policy, (self.intent,),
                                                   "sha256:" + "a" * 64, store=self.store)
        self.assertTrue(self.runner.execute_once(self.runner._run))
        self.assertEqual(self.store.task(self.intent.task_id).status, TaskStatus.REVIEWED)
        self.assertFalse(self.runner.execute_once(self.runner._run))
        self.assertEqual(self.git(self.rootdir, "rev-parse", "HEAD"), self.parent_base_sha)
        self.assertEqual(self.git(self.rootdir, "status", "--porcelain"), "")
        self.assertEqual(self.store.outbox()[0].payload["integration"], "pending-separate-integrator")


class ReviewSpecTest(unittest.TestCase):
    def test_candidate_base_profiles_are_reused_without_modification(self):
        spec = ReviewSpec("review-request", "parent", Path("/unused/state"),
            ReviewerProfile("tech", "technical", "local.technical", "fixture"),
            ReviewerProfile("client", "client", "local.client", "fixture"),
            (TrustedCheck("check", ("/bin/true",), 1.0),), Budget(seconds=2, steps=2))
        self.assertEqual(len(spec.reviewers_sha256), 64)
        self.assertEqual(tuple(p.view for p in spec.profiles), ("technical", "client"))


if __name__ == "__main__":
    unittest.main()
