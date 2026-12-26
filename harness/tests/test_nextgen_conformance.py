"""Measured, ordered and fail-closed tests for offline bundle conformance."""
import copy
import hashlib
import io
import json
import math
import os
import stat
import threading
import unittest
from pathlib import Path

from sqwidix.cli import main as cli_main
from sqwidix.nextgen_conformance import (
    MAX_REPORT_BYTES,
    ConformanceController,
    ConformanceError,
    ConformanceSignal,
    conformance_once,
)
from sqwidix.nextgen_investigation import MANIFEST_FORMAT, RECORD_FORMAT
from sqwidix.nextgen_supervisor import nextgen_cli
from sqwidix.nextgen_work import canonical_json

from test_nextgen_policy import Fixture


class ForbiddenThreads:
    def __init__(self):
        self.calls = 0

    def __call__(self, *args, **kwargs):
        del args, kwargs
        self.calls += 1
        raise AssertionError("no worker construction is admitted")


class CountingThreads:
    def __init__(self):
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return threading.Thread(*args, **kwargs)


class ReverseController(ConformanceController):
    """A rendezvous, never a sleep: index 1 is joined before index 0 proceeds."""

    def __init__(self):
        self.rendezvous = threading.Barrier(2)
        self.release_zero = threading.Event()
        self.lock = threading.Lock()
        self.active_global = {"baseline": 0, "parallel": 0}
        self.max_global = {"baseline": 0, "parallel": 0}
        self.active_paths = {}
        self.max_path = {}
        self.identities = set()

    def before_operation(self, phase, case):
        with self.lock:
            self.active_global[phase] += 1
            self.max_global[phase] = max(self.max_global[phase], self.active_global[phase])
            path_key = (phase, case.root.path)
            self.active_paths[path_key] = self.active_paths.get(path_key, 0) + 1
            self.max_path[path_key] = max(self.max_path.get(path_key, 0), self.active_paths[path_key])
            self.identities.add((case.root.alias, case.root.sha256, case.operation))
        if phase == "parallel" and case.index in {0, 1}:
            self.rendezvous.wait(timeout=1.0)
            if case.index == 0 and not self.release_zero.wait(timeout=1.0):
                raise ConformanceSignal("context_aborted")

    def after_operation(self, phase, case, outcome):
        with self.lock:
            self.active_global[phase] -= 1
            path_key = (phase, case.root.path)
            self.active_paths[path_key] -= 1
        return outcome

    def joined(self, phase, case):
        if phase == "parallel" and case.index == 1:
            self.release_zero.set()


class CancelAfterBaselineOne(ConformanceController):
    def __init__(self, cancel_event):
        self.cancel_event = cancel_event

    def joined(self, phase, case):
        if phase == "baseline" and case.index == 0:
            self.cancel_event.set()


class ContextAbort(ConformanceController):
    def before_operation(self, phase, case):
        if phase == "parallel" and case.index == 1:
            raise ConformanceSignal("context_aborted")


class InFlightException(ConformanceController):
    def before_operation(self, phase, case):
        if phase == "parallel" and case.index == 1:
            raise RuntimeError("controller-private-detail-must-not-escape")


class AlterReceipt(ConformanceController):
    def __init__(self, kind):
        self.kind = kind

    def after_operation(self, phase, case, outcome):
        if phase != "parallel" or case.index != 1:
            return outcome
        if self.kind == "missing":
            return None
        candidate = copy.deepcopy(outcome)
        if self.kind == "forged":
            candidate["result_digest"] = "0" * 64
        elif self.kind == "duplicate_index":
            candidate["index"] = 0
        elif self.kind == "wrong_operation":
            candidate["operation"] = "not-registered"
        elif self.kind == "wrong_root":
            candidate["root_sha256"] = "f" * 64
        return candidate


class BlockingController(ConformanceController):
    def __init__(self):
        self.release = threading.Event()
        self.exited = threading.Event()

    def before_operation(self, phase, case):
        if phase != "baseline" or case.index != 0:
            return
        try:
            if not self.release.wait(timeout=0.5):
                raise ConformanceSignal("context_aborted")
        finally:
            self.exited.set()


class FailingSecondStart:
    """Fail only the second comparison start while its peer is start-gated."""

    def __call__(self, *args, **kwargs):
        name = kwargs["name"]
        if name.endswith("parallel-1"):
            class DeniedStart(threading.Thread):
                def start(self):
                    raise OSError("private start failure")
            return DeniedStart(*args, **kwargs)
        return threading.Thread(*args, **kwargs)


class PostStartFailureFactory:
    """A real native start followed by a raising public start method."""

    def __init__(self):
        self.release_body = threading.Event()
        self.native_entered = threading.Event()
        self.children = []
        self.failed = []
        self.join_error = False

    def __call__(self, *args, **kwargs):
        if not kwargs["name"].endswith("parallel-0"):
            child = threading.Thread(*args, **kwargs)
            self.children.append(child)
            return child
        factory = self

        class PostStartFailure(threading.Thread):
            def start(self):
                super().start()
                # Public identity evidence is present before the induced error.
                if self.ident is None:
                    raise AssertionError("native identity missing after real start")
                raise OSError("private post-start detail")

            def join(self, timeout=None):
                if factory.join_error:
                    raise OSError("private pending-join detail")
                return super().join(timeout=timeout)

            def run(self):
                factory.native_entered.set()
                super().run()
                # Keep the real native handle alive after its target finishes;
                # the bounded Event releases independently, never with a sleep.
                factory.release_body.wait(timeout=0.2)

        child = PostStartFailure(*args, **kwargs)
        self.children.append(child)
        self.failed.append(child)
        return child

    def witness_cleanup(self):
        self.release_body.set()
        for child in self.children:
            if child.ident is not None and child.is_alive():
                threading.Thread.join(child, timeout=1.0)


class JoinFailureFactory:
    def __init__(self):
        self.children = []

    def __call__(self, *args, **kwargs):
        class JoinFailure(threading.Thread):
            def join(self, timeout=None):
                del timeout
                raise OSError("private join detail")

        child = JoinFailure(*args, **kwargs)
        self.children.append(child)
        return child

    def witness_cleanup(self, controller):
        controller.release.set()
        for child in self.children:
            if child.ident is not None:
                threading.Thread.join(child, timeout=1.0)


class ConformanceTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(self, prefix="conformance")
        self.binding = self.fixture.binding
        self.root = self.fixture.root
        (self.root / "evidence").mkdir()
        self.manifest_raw = None

    def _write(self, relative, data, mode=0o400):
        path = self.root / relative
        if path.exists() or path.is_symlink():
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        return path

    def _record(self, **changes):
        value = {"format": RECORD_FORMAT, "kind": "observation", "status": "available"}
        value.update(changes)
        return value

    def _entry(self, relative, data, media_type="json", alias="evidence-01"):
        return {
            "alias": alias, "path": relative, "media_type": media_type,
            "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        }

    def _manifest(self, roots, changes=None):
        value = {"format": MANIFEST_FORMAT, "children": 0, "roots": roots}
        if changes:
            value.update(changes)
        return canonical_json(value).encode()

    def _install(self, count=2):
        roots = []
        for number in range(1, count + 1):
            relative = "evidence/" + str(number) + ".json"
            data = canonical_json(self._record()).encode()
            self._write(relative, data)
            roots.append(self._entry(relative, data, alias="evidence-" + str(number).zfill(2)))
        self.manifest_raw = self._manifest(roots)
        self._write("evidence/manifest.json", self.manifest_raw, 0o600)
        return roots

    def _save_report(self, report, relative="evidence/report.json"):
        raw = canonical_json(report).encode()
        self.assertLessEqual(len(raw), MAX_REPORT_BYTES)
        self._write(relative, raw, 0o600)
        return relative

    def _snapshot(self):
        values = []
        for path in sorted((self.root / "evidence").rglob("*")):
            info = path.lstat()
            relative = path.relative_to(self.root).as_posix()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if stat.S_ISREG(info.st_mode) else None
            values.append((relative, digest, info.st_dev, info.st_ino, info.st_mode, info.st_nlink))
        return values

    def _run(self, count=2, **kwargs):
        self._install(count)
        return conformance_once(self.binding, "evidence/manifest.json", **kwargs)

    def test_real_reverse_finish_order_measured_two_and_immutable_inputs(self):
        controller = ReverseController()
        self._install(2)
        before = self._snapshot()
        result = conformance_once(self.binding, "evidence/manifest.json", seconds=5,
                                  controller=controller)
        self.assertEqual(result["status"], "equivalent", result)
        self.assertIs(result["model_verified"], False)
        self.assertEqual(result["provider_calls"], 0)
        self.assertIsNone(result["speedup"])
        self.assertIn("excluded from semantic_digest", result["timing_note"])
        self.assertEqual(result["baseline"]["max_in_flight"], 1)
        self.assertEqual(result["parallel"]["max_in_flight"], 2)
        self.assertEqual(controller.max_global, {"baseline": 1, "parallel": 2})
        self.assertTrue(all(value <= 1 for value in controller.max_path.values()))
        self.assertEqual(len(controller.identities), 4)
        self.assertEqual({item[2] for item in controller.identities}, {"digest-sha256", "inspect-structure"})
        for phase in (result["baseline"], result["parallel"]):
            self.assertEqual(phase["active_in_flight"], 0)
            self.assertEqual(phase["unconfirmed_joins"], 0)
            self.assertEqual(phase["completed_count"], 4)
            self.assertEqual(phase["admitted"], 4)
            self.assertEqual(phase["steps_used"], 4)
            self.assertEqual(phase["cycles_used"], 1)
            self.assertEqual(phase["budget"], {
                "seconds": 5.0, "steps": 4, "cycles": 1, "scope": "registered_thread_phase",
            })
            self.assertIs(type(phase["elapsed_ns"]), int)
            self.assertGreater(phase["elapsed_ns"], 0)
            self.assertTrue(math.isfinite(phase["elapsed_ns"]))
            self.assertEqual([item["index"] for item in phase["outcomes"]], [0, 1, 2, 3])
            self.assertTrue(all(item["status"] == "completed" for item in phase["outcomes"]))
        self.assertEqual(result["parallel"]["finish_order"][:2], [1, 0])
        self.assertEqual(result["recorded_reverse_finish_order"][:2], [1, 0])
        self.assertNotEqual(result["parallel"]["finish_order"], result["baseline"]["finish_order"])
        self.assertEqual(result["baseline"]["semantic_digest"], result["parallel"]["semantic_digest"])
        self.assertEqual(result["semantic_digest"], result["baseline"]["semantic_digest"])
        self.assertEqual(result["validation"]["workers_started"], 8)
        self.assertEqual(self._snapshot(), before)
        self.assertLessEqual(len(canonical_json(result).encode()), MAX_REPORT_BYTES)

    def test_workers_one_and_repeated_inputs_have_exact_semantic_identity(self):
        first = self._run(2, workers=1, seconds=5)
        before = self._snapshot()
        second = conformance_once(self.binding, "evidence/manifest.json", workers=1, seconds=5)
        self.assertEqual(first["status"], "equivalent")
        self.assertEqual(second["status"], "equivalent")
        self.assertEqual(first["baseline"]["max_in_flight"], 1)
        self.assertEqual(first["parallel"]["max_in_flight"], 1)
        self.assertEqual(first["semantic_digest"], second["semantic_digest"])
        self.assertEqual(first["inputs_digest"], second["inputs_digest"])
        self.assertEqual(first["baseline"]["outcomes"], second["baseline"]["outcomes"])
        self.assertEqual(first["parallel"]["outcomes"], second["parallel"]["outcomes"])
        self.assertIsNone(first["speedup"])
        self.assertEqual(self._snapshot(), before)

    def test_invalid_budgets_and_worker_types_admit_nothing(self):
        self._install(1)
        forbidden = ForbiddenThreads()
        for workers in (True, False, 0, 3, 1.0, "2"):
            with self.subTest(workers=workers):
                with self.assertRaisesRegex(ConformanceError, "conformance:workers"):
                    conformance_once(self.binding, "evidence/manifest.json", workers=workers,
                                     thread_factory=forbidden)
        for seconds in (True, False, 0, float("nan"), float("inf"), 31,
                        10 ** 10000, -(10 ** 10000)):
            with self.subTest(seconds=seconds):
                with self.assertRaisesRegex(ConformanceError, "conformance:seconds"):
                    conformance_once(self.binding, "evidence/manifest.json", seconds=seconds,
                                     thread_factory=forbidden)
        self.assertEqual(forbidden.calls, 0)

    def test_duplicate_malformed_and_digest_sources_refuse_before_threads(self):
        self._install(1)
        data = (self.root / "evidence/1.json").read_bytes()
        entry = self._entry("evidence/1.json", data)
        cases = {
            "duplicate_root": self._manifest([entry, {**entry, "alias": "evidence-02"}]),
            "malformed_manifest": b"{private-malformed-input",
            "digest_mismatch": self._manifest([{**entry, "sha256": "0" * 64}]),
            "children_not_zero": self._manifest([entry], {"children": 1}),
        }
        forbidden = ForbiddenThreads()
        for reason, raw in cases.items():
            with self.subTest(reason=reason):
                self._write("evidence/manifest.json", raw, 0o600)
                result = conformance_once(self.binding, "evidence/manifest.json",
                                          thread_factory=forbidden)
                self.assertEqual(result["status"], "admission_refused")
                self.assertEqual(result["reason"], reason)
                self.assertIsNone(result["input_count"])
                self.assertIsNone(result["inputs_digest"])
                self.assertIsNone(result["baseline"])
                self.assertIsNone(result["parallel"])
                self.assertEqual(result["validation"]["workers_started"], 0)
        self.assertEqual(forbidden.calls, 0)
        self.assertNotIn(b"private-malformed-input", canonical_json(result).encode())

    def test_inflight_controller_exception_is_typed_and_releases_count(self):
        result = self._run(2, controller=InFlightException(), seconds=5)
        self.assertEqual(result["status"], "inconclusive")
        parallel = result["parallel"]
        self.assertEqual(parallel["reason"], "worker_controller_failed")
        self.assertEqual(parallel["max_in_flight"], 2)
        self.assertEqual(parallel["active_in_flight"], 0)
        self.assertEqual(parallel["unconfirmed_joins"], 0)
        self.assertEqual(parallel["admitted"], 2)
        self.assertIsNone(parallel["semantic_digest"])
        self.assertNotIn("controller-private-detail", canonical_json(result))
        self.assertIn("not_admitted", {item["error"] for item in parallel["outcomes"]})

    def test_constructor_and_second_start_failures_do_not_inflate_admission(self):
        denied = ForbiddenThreads()
        result = self._run(1, thread_factory=denied, seconds=5)
        # ForbiddenThreads deliberately raises its testing error, translated to
        # the same bounded start failure as an OS refusal.
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["baseline"]["admitted"], 0)
        self.assertEqual(result["baseline"]["max_in_flight"], 0)
        self.assertEqual(result["baseline"]["steps_used"], 0)
        self.assertIsNone(result["parallel"])
        self.assertEqual(denied.calls, 1)

        result = self._run(2, thread_factory=FailingSecondStart(), seconds=5)
        parallel = result["parallel"]
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(parallel["reason"], "worker_start_failed")
        self.assertEqual(parallel["admitted"], 1)
        self.assertEqual(parallel["max_in_flight"], 1)
        self.assertEqual(parallel["active_in_flight"], 0)
        self.assertEqual(parallel["unconfirmed_joins"], 0)
        self.assertEqual(parallel["outcomes"][1]["error"], "worker_start_failed")
        self.assertNotEqual(parallel["outcomes"][0]["status"], "completed")

    def test_post_start_error_retains_exact_thread_until_cleanup_proof(self):
        factory = PostStartFailureFactory()
        self.addCleanup(factory.witness_cleanup)
        result = self._run(2, thread_factory=factory, seconds=5)
        child = factory.failed[0]
        self.assertTrue(factory.native_entered.is_set())
        self.assertIsNotNone(child.ident)
        self.assertFalse(child.is_alive())
        parallel = result["parallel"]
        self.assertIsNotNone(parallel)
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(parallel["reason"], "worker_start_failed")
        self.assertEqual(parallel["admitted"], 0)
        self.assertEqual(parallel["steps_used"], 1)
        self.assertEqual(parallel["max_in_flight"], 1)
        self.assertEqual(parallel["active_in_flight"], 0)
        self.assertEqual(parallel["unconfirmed_joins"], 0)
        self.assertEqual(parallel["outcomes"][0]["error"], "worker_start_failed")
        self.assertIsNone(parallel["semantic_digest"])
        self.assertNotIn("private post-start detail", canonical_json(result))
        # The other constructed comparison handle was never started.
        other = factory.children[-1]
        self.assertIsNot(other, child)
        self.assertIsNone(other.ident)

    def test_post_start_join_error_preserves_unadmitted_pending_owner(self):
        factory = PostStartFailureFactory()
        factory.join_error = True
        self.addCleanup(factory.witness_cleanup)
        result = self._run(2, thread_factory=factory, seconds=5)
        child = factory.failed[0]
        self.assertTrue(factory.native_entered.is_set())
        self.assertTrue(child.is_alive(), "post-start pending native handle must still be live")
        parallel = result["parallel"]
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(parallel["reason"], "join_unconfirmed")
        self.assertEqual(parallel["admitted"], 0)
        self.assertEqual(parallel["steps_used"], 1)
        self.assertEqual(parallel["max_in_flight"], 1)
        self.assertEqual(parallel["active_in_flight"], 1)
        self.assertEqual(parallel["unconfirmed_joins"], 1)
        self.assertEqual(parallel["outcomes"][0]["error"], "join_unconfirmed")
        self.assertIsNone(result["semantic_digest"])
        self.assertNotIn("private pending-join detail", canonical_json(result))
        factory.witness_cleanup()
        self.assertFalse(child.is_alive())

    def test_join_exception_is_typed_unknown_while_native_thread_is_live(self):
        class ObserveJoined(BlockingController):
            def __init__(self):
                super().__init__()
                self.joined_calls = []

            def joined(self, phase, case):
                self.joined_calls.append((phase, case.index))

        controller = ObserveJoined()
        factory = JoinFailureFactory()
        self.addCleanup(factory.witness_cleanup, controller)
        result = self._run(1, thread_factory=factory, controller=controller, seconds=0.05)
        child = factory.children[0]
        self.assertTrue(child.is_alive(), "fixture must return while native child is really live")
        baseline = result["baseline"]
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(baseline["reason"], "join_unconfirmed")
        self.assertEqual(baseline["outcomes"][0]["error"], "join_unconfirmed")
        self.assertEqual(baseline["admitted"], 1)
        self.assertEqual(baseline["steps_used"], 1)
        self.assertEqual(baseline["active_in_flight"], 1)
        self.assertEqual(baseline["unconfirmed_joins"], 1)
        self.assertEqual(baseline["completed_count"], 0)
        self.assertEqual(controller.joined_calls, [])
        self.assertIsNone(result["semantic_digest"])
        self.assertNotIn("private join detail", canonical_json(result))
        factory.witness_cleanup(controller)
        self.assertFalse(child.is_alive())

    def test_giant_replay_budget_and_public_seconds_are_bounded_refusals(self):
        result = self._run(1, seconds=5)
        oversized = copy.deepcopy(result)
        oversized["baseline"]["budget"]["seconds"] = 10 ** 4000
        relative = self._save_report(oversized)
        forbidden = ForbiddenThreads()
        refused = conformance_once(self.binding, "evidence/manifest.json", verify_path=relative,
                                   thread_factory=forbidden)
        self.assertEqual(refused["status"], "admission_refused")
        self.assertEqual(refused["reason"], "replay_phase_mismatch")
        self.assertEqual(forbidden.calls, 0)
        encoded = canonical_json(refused)
        self.assertNotIn("Overflow", encoded)
        self.assertNotIn("0" * 200, encoded)

        stdout, stderr = io.StringIO(), io.StringIO()
        rc = nextgen_cli([
            "nextgen", "--fixture-root", str(self.root), "--config", "evidence/manifest.json",
            "conformance-once", "--seconds", "1" + "0" * 10000,
        ], stdout=stdout, stderr=stderr, environ={"PATH": "/usr/bin:/bin"})
        self.assertEqual(rc, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(json.loads(stderr.getvalue()), {"error": "conformance:seconds"})
        self.assertLessEqual(len(stderr.getvalue().encode()), 300)
        self.assertNotIn(str(self.root), stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertEqual(forbidden.calls, 0)

    def test_deadline_join_timeout_stays_unknown_and_can_be_cleaned(self):
        controller = BlockingController()
        result = self._run(1, seconds=0.05, controller=controller)
        self.assertEqual(result["status"], "inconclusive")
        baseline = result["baseline"]
        self.assertEqual(baseline["reason"], "join_unconfirmed")
        self.assertEqual(baseline["outcomes"][0]["status"], "unknown")
        self.assertEqual(baseline["outcomes"][0]["error"], "join_unconfirmed")
        self.assertEqual(baseline["active_in_flight"], 1)
        self.assertEqual(baseline["unconfirmed_joins"], 1)
        self.assertEqual(baseline["completed_count"], 0)
        self.assertIsNone(baseline["semantic_digest"])
        self.assertIsNone(result["parallel"])
        self.assertGreaterEqual(baseline["elapsed_ns"], 40_000_000)
        self.assertLess(baseline["elapsed_ns"], 500_000_000)
        controller.release.set()
        self.assertTrue(controller.exited.wait(timeout=1.0))

    def test_parent_cancel_and_worker_context_abort_fail_closed(self):
        cancel = threading.Event()
        result = self._run(1, cancel_event=cancel, controller=CancelAfterBaselineOne(cancel), seconds=5)
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["baseline"]["reason"], "cancelled")
        self.assertEqual(result["baseline"]["completed_count"], 1)
        self.assertTrue(result["baseline"]["prefix_committed"])
        self.assertIsNone(result["parallel"])

        result = self._run(2, controller=ContextAbort(), seconds=5)
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["parallel"]["reason"], "context_aborted")
        self.assertEqual(result["parallel"]["active_in_flight"], 0)
        self.assertIsNone(result["semantic_digest"])

    def test_forged_missing_duplicate_and_wrong_receipts_never_pass(self):
        for kind in ("forged", "missing", "duplicate_index", "wrong_operation", "wrong_root"):
            with self.subTest(kind=kind):
                result = self._run(2, controller=AlterReceipt(kind), seconds=5)
                self.assertEqual(result["status"], "inconclusive")
                self.assertEqual(result["parallel"]["active_in_flight"], 0)
                self.assertEqual(result["parallel"]["outcomes"][1]["status"], "unknown")
                expected = "worker_receipt_missing" if kind == "missing" else "worker_result_mismatch"
                self.assertEqual(result["parallel"]["outcomes"][1]["error"], expected)
                self.assertEqual([item["index"] for item in result["parallel"]["outcomes"]], [0, 1, 2, 3])
                self.assertIsNone(result["semantic_digest"])
                self.assertIn("not_admitted", {item["error"] for item in result["parallel"]["outcomes"]})

    def test_complete_replay_rechecks_without_workers_and_rejects_mutations(self):
        result = self._run(2, seconds=5)
        relative = self._save_report(result)
        forbidden = ForbiddenThreads()
        replay = conformance_once(self.binding, "evidence/manifest.json", verify_path=relative,
                                  thread_factory=forbidden)
        self.assertEqual(replay["status"], "equivalent")
        self.assertEqual(replay["validation"], {
            "state": "replay_complete", "replay_requested": True, "workers_started": 0,
            "admissions_this_call": 0, "baseline_reused": True, "parallel_reused": True,
        })
        self.assertEqual(replay["semantic_digest"], result["semantic_digest"])
        self.assertEqual(forbidden.calls, 0)

        mutations = {}
        missing = copy.deepcopy(result)
        missing["parallel"]["outcomes"].pop(0)
        mutations["missing_record"] = missing
        duplicate = copy.deepcopy(result)
        duplicate["parallel"]["outcomes"][0] = copy.deepcopy(duplicate["parallel"]["outcomes"][1])
        mutations["duplicate_index"] = duplicate
        wrong_phase = copy.deepcopy(result)
        wrong_phase["baseline"], wrong_phase["parallel"] = wrong_phase["parallel"], wrong_phase["baseline"]
        mutations["wrong_phase"] = wrong_phase
        wrong_digest = copy.deepcopy(result)
        wrong_digest["parallel"]["outcomes"][0]["result_digest"] = "0" * 64
        mutations["wrong_digest"] = wrong_digest
        false_model = copy.deepcopy(result)
        false_model["model_verified"] = True
        mutations["wrong_authority"] = false_model
        wrong_status_type = copy.deepcopy(result)
        wrong_status_type["status"] = []
        mutations["wrong_status_type"] = wrong_status_type
        for label, mutant in mutations.items():
            with self.subTest(label=label):
                self._save_report(mutant)
                refused = conformance_once(self.binding, "evidence/manifest.json", verify_path=relative,
                                           thread_factory=forbidden)
                self.assertEqual(refused["status"], "admission_refused", label)
                self.assertTrue(refused["reason"].startswith("replay_"), refused)
                self.assertIsNone(refused["baseline"])
                self.assertIsNone(refused["parallel"])
        self.assertEqual(forbidden.calls, 0)

    def test_malformed_noncanonical_and_stale_replay_are_explicit_refusals(self):
        result = self._run(1, seconds=5)
        relative = self._save_report(result)
        forbidden = ForbiddenThreads()
        self._write(relative, b'{"format":"x","format":"y"}', 0o600)
        refused = conformance_once(self.binding, "evidence/manifest.json", verify_path=relative,
                                   thread_factory=forbidden)
        self.assertEqual(refused["status"], "admission_refused")
        self.assertEqual(refused["reason"], "replay_schema")
        self._save_report(result)
        data = canonical_json(self._record(status="unavailable_inconclusive")).encode()
        self._write("evidence/1.json", data)
        entry = self._entry("evidence/1.json", data)
        self.manifest_raw = self._manifest([entry])
        self._write("evidence/manifest.json", self.manifest_raw, 0o600)
        refused = conformance_once(self.binding, "evidence/manifest.json", verify_path=relative,
                                   thread_factory=forbidden)
        self.assertEqual(refused["status"], "admission_refused")
        self.assertEqual(refused["reason"], "replay_identity_mismatch")
        self.assertEqual(forbidden.calls, 0)

    def test_valid_partial_baseline_replay_only_starts_parallel(self):
        cancel = threading.Event()
        partial = self._run(1, cancel_event=cancel, controller=CancelAfterBaselineOne(cancel), seconds=5)
        self.assertTrue(partial["baseline"]["prefix_committed"])
        relative = self._save_report(partial)
        counting = CountingThreads()
        resumed = conformance_once(self.binding, "evidence/manifest.json", verify_path=relative,
                                   thread_factory=counting, seconds=5)
        # A separate guarded call below proves corrupt prefixes admit nothing.
        self.assertEqual(resumed["status"], "inconclusive")
        self.assertEqual(resumed["reason"], "baseline_prefix_incomplete")
        self.assertEqual(resumed["baseline"], partial["baseline"])
        self.assertEqual(resumed["parallel"]["completed_count"], 2)
        self.assertEqual(resumed["parallel"]["admitted"], 2)
        self.assertEqual(resumed["validation"]["workers_started"], 2)
        self.assertEqual(resumed["validation"]["admissions_this_call"], 2)
        self.assertTrue(resumed["validation"]["baseline_reused"])
        self.assertIsNone(resumed["semantic_digest"])
        self.assertEqual(counting.calls, 2)

        corrupt = copy.deepcopy(partial)
        corrupt["baseline"]["outcomes"][0]["result_digest"] = "0" * 64
        self._save_report(corrupt)
        denied = ForbiddenThreads()
        refused = conformance_once(self.binding, "evidence/manifest.json", verify_path=relative,
                                   thread_factory=denied)
        self.assertEqual(refused["status"], "admission_refused")
        self.assertTrue(refused["reason"].startswith("replay_"))
        self.assertEqual(denied.calls, 0)

        raw_reason = copy.deepcopy(partial)
        raw_reason["baseline"]["reason"] = "untrusted-private-controller-text"
        self._save_report(raw_reason)
        refused = conformance_once(self.binding, "evidence/manifest.json", verify_path=relative,
                                   thread_factory=denied)
        self.assertEqual(refused["status"], "admission_refused")
        self.assertNotIn("untrusted-private-controller-text", canonical_json(refused))
        self.assertEqual(denied.calls, 0)

    def test_input_change_between_phases_cannot_become_equivalent(self):
        class TamperAfterBaseline(ConformanceController):
            def __init__(self, root):
                self.root = root

            def joined(inner, phase, case):
                if phase == "baseline" and case.index == 1:
                    data = canonical_json(self._record(status="unavailable_inconclusive")).encode()
                    self._write("evidence/1.json", data)

        result = self._run(1, controller=TamperAfterBaseline(self.root), seconds=5)
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["reason"], "inputs_changed")
        self.assertEqual(result["baseline"]["status"], "completed")
        self.assertIsNone(result["parallel"])
        self.assertIsNone(result["semantic_digest"])

    def test_public_plugin_success_replay_refusal_and_old_state_requirement(self):
        self._install(2)
        argv = ["nextgen", "--fixture-root", str(self.root), "--config", "evidence/manifest.json",
                "conformance-once", "--workers", "2", "--seconds", "5"]
        stdout, stderr = io.StringIO(), io.StringIO()
        rc = cli_main(argv, stdout=stdout, stderr=stderr, environ={"PATH": "/usr/bin:/bin"})
        self.assertEqual(rc, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["command"], "conformance-once")
        self.assertEqual(result["status"], "equivalent")
        self.assertEqual(result["parallel"]["max_in_flight"], 2)
        self.assertFalse((self.root / "state").exists())
        relative = self._save_report(result)
        stdout, stderr = io.StringIO(), io.StringIO()
        rc = cli_main(argv + ["--verify", relative], stdout=stdout, stderr=stderr,
                      environ={"PATH": "/usr/bin:/bin"})
        self.assertEqual(rc, 0, stderr.getvalue())
        replay = json.loads(stdout.getvalue())
        self.assertEqual(replay["validation"]["state"], "replay_complete")
        self.assertEqual(replay["validation"]["workers_started"], 0)

        bad_stdout, bad_stderr = io.StringIO(), io.StringIO()
        rc = nextgen_cli(argv[:-4] + ["--workers", "3", "--seconds", "5"],
                         stdout=bad_stdout, stderr=bad_stderr, environ={"PATH": "/usr/bin:/bin"})
        self.assertEqual(rc, 2)
        self.assertIn("error", bad_stderr.getvalue())
        self.assertEqual(bad_stdout.getvalue(), "")

        self.fixture.add()
        path, _config = self.fixture.save()
        old_stdout, old_stderr = io.StringIO(), io.StringIO()
        rc = nextgen_cli(["nextgen", "--fixture-root", str(self.root), "--config", str(path), "start"],
                         stdout=old_stdout, stderr=old_stderr, environ={"PATH": "/usr/bin:/bin"})
        self.assertEqual(rc, 2)
        self.assertIn("cli:state_dir_required", old_stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
