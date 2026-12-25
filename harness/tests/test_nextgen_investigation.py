"""Real one-child tests for the bounded offline evidence investigation."""
import base64
import hashlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import sqwidix.nextgen_investigation as investigation
import sqwidix.nextgen_supervisor as supervisor_module

from sqwidix.nextgen_investigation import (
    ADVISORY_FORMAT, CHILD_FORMAT, MANIFEST_FORMAT, MAX_FINDINGS, MAX_REPORT_BYTES,
    RECORD_FORMAT, investigate_once,
)
from sqwidix.nextgen_supervisor import ProcessIdentityPort, SupervisorError
from sqwidix.nextgen_work import ProcessIdentity, canonical_json

from test_nextgen_policy import Fixture


class InvestigationTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(self, prefix="investigate")
        self.binding = self.fixture.binding
        self.root = self.fixture.root
        (self.root / "evidence").mkdir()
        self.calls = []
        self.communications = []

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

    def _entry(self, relative, data, media_type="json", *, alias="evidence-01"):
        return {
            "alias": alias,
            "path": relative,
            "media_type": media_type,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    def _manifest(self, roots, *, mutate=None):
        value = {"format": MANIFEST_FORMAT, "children": 0, "roots": roots}
        if mutate is not None:
            mutate(value)
        return canonical_json(value).encode("utf-8")

    def _install(self, relative="evidence/one.json", data=None, media_type="json", *, mutate=None,
                 mode=0o400):
        if data is None:
            data = canonical_json(self._record()).encode("utf-8")
        self._write(relative, data, mode)
        manifest_raw = self._manifest([self._entry(relative, data, media_type)], mutate=mutate)
        self._write("evidence/manifest.json", manifest_raw, 0o600)
        return manifest_raw

    def _controlled_spawn(self, *, entered=None, returned=None):
        real = subprocess.Popen

        def controller(*args, **kwargs):
            child = real(*args, **kwargs)
            self.calls.append((args, kwargs, child))
            communicate = child.communicate

            def observed(payload, timeout):
                self.communications.append((payload, timeout, args, kwargs))
                if entered is not None:
                    entered(child)
                if returned is not None:
                    return returned(child, communicate, payload, timeout)
                return communicate(payload, timeout=timeout)

            child.communicate = observed
            return child

        return controller

    def _snapshot(self):
        result = []
        for path in sorted((self.root / "evidence").rglob("*")):
            info = path.lstat()
            relative = path.relative_to(self.root).as_posix()
            if stat.S_ISREG(info.st_mode):
                body = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                body = "symlink" if path.is_symlink() else "other"
            result.append((relative, body, info.st_dev, info.st_ino, info.st_mode, info.st_nlink))
        return result

    def _assert_clean_child(self, result=None):
        self.assertEqual(len(self.calls), 1)
        child = self.calls[0][2]
        self.assertIsNotNone(child.returncode)
        self.assertNotEqual(child.pid, os.getpid())
        with self.assertRaises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
        if result is not None:
            self.assertNotEqual(result["process"]["pid"], os.getpid())
            identity = ProcessIdentity(result["process"]["pid"], result["process"]["start_identity"])
            self.assertEqual(identity.pid, child.pid)
            self.assertFalse(ProcessIdentityPort().alive(identity))
        self.assertTrue(all(stream is None or stream.closed
                            for stream in (child.stdin, child.stdout, child.stderr)))

    def test_available_real_child_sealed_payload_deadline_and_reopen_digest(self):
        manifest_raw = self._install()
        before = self._snapshot()
        spawn = self._controlled_spawn()
        result = investigate_once(self.binding, "evidence/manifest.json", seconds=5, spawn=spawn)
        self.assertEqual(result["status"], "available", result)
        self.assertEqual(result["format"], ADVISORY_FORMAT)
        self.assertEqual(result["reason"], "advisory_available")
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["findings_omitted"], 0)
        self.assertEqual(result["manifest_sha256"], hashlib.sha256(manifest_raw).hexdigest())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.communications), 1)
        payload, timeout, args, kwargs = self.communications[0]
        request = json.loads(payload)
        self.assertEqual(request["format"], CHILD_FORMAT)
        self.assertEqual(request["steps"], 2)
        self.assertEqual(request["cycles"], 1)
        self.assertEqual(request["deadline_monotonic"], result["process"]["shared_deadline_monotonic"])
        self.assertLessEqual(request["deadline_monotonic"], time.monotonic() + 5)
        self.assertLessEqual(timeout, 5)
        self.assertGreater(timeout, 0)
        self.assertEqual(request["roots"][0]["path"], "evidence/one.json")
        self.assertNotIn(str(self.root), payload.decode("utf-8"))
        self.assertNotIn(str(self.root), args[0])
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["start_new_session"], True)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(set(kwargs["env"]), {"PATH", "HOME", "LC_ALL", "PYTHONDONTWRITEBYTECODE"})
        self.assertEqual(result["process"]["children_admitted"], 1)
        self.assertEqual(result["process"]["exit_status"], 0)
        self.assertEqual(result["process"]["group_cleanup"], "confirmed")
        self.assertIs(result["process"]["wait_exit_observed"], True)
        self.assertEqual(result["budget"], {"seconds": 5.0, "steps": 2, "cycles": 1})
        self.assertEqual(result["steps_used"], 2)
        self.assertEqual(result["cycles_used"], 1)
        expected_digest = hashlib.sha256(canonical_json({
            "manifest_sha256": result["manifest_sha256"],
            "roots": result["source_anchors"],
        }).encode("utf-8")).hexdigest()
        self.assertEqual(result["evidence_digest"], expected_digest)
        self.assertEqual(self._snapshot(), before)
        self._assert_clean_child(result)

    def test_spawn_failure_has_no_admission_or_cycle_consumption(self):
        self._install()
        attempts = []

        def denied(*_args, **_kwargs):
            attempts.append(True)
            raise OSError("fabricated spawn failure; no process exists")

        result = investigate_once(self.binding, "evidence/manifest.json", spawn=denied)
        self.assertEqual(attempts, [True])
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "child_unavailable")
        self.assertEqual(result["process"]["children_admitted"], 0)
        self.assertIsNone(result["process"]["pid"])
        self.assertIsNone(result["process"]["start_identity"])
        self.assertIsNone(result["process"]["shared_deadline_monotonic"])
        self.assertEqual(result["process"]["group_cleanup"], "not_started")
        self.assertEqual(result["steps_used"], 0)
        self.assertEqual(result["cycles_used"], 0)
        self.assertEqual(len(result["source_anchors"]), 1)
        self.assertEqual(result["budget_scope"], "registered_child_execution")

    def test_nonprocess_spawn_handle_cannot_fake_admission(self):
        self._install()
        result = investigate_once(self.binding, "evidence/manifest.json", spawn=lambda *_a, **_kw: object())
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "registration_unavailable")
        self.assertEqual(result["process"]["children_admitted"], 0)
        self.assertEqual(result["process"]["group_cleanup"], "unconfirmed")
        self.assertIsNone(result["process"]["pid"])
        self.assertEqual(result["steps_used"], 0)
        self.assertEqual(result["cycles_used"], 0)

    def test_registration_failure_reaps_real_child_without_admission(self):
        self._install()
        port = ProcessIdentityPort()
        identities = []
        native_start = supervisor_module._process_start

        def fail_after_native_identity(pid, *, allow_zombie=False):
            start_identity = native_start(pid, allow_zombie=allow_zombie)
            identities.append((pid, start_identity))
            raise SupervisorError("process:registration_denied_fixture")

        with mock.patch.object(supervisor_module, "_process_start", fail_after_native_identity):
            result = investigate_once(self.binding, "evidence/manifest.json", processes=port,
                                      spawn=self._controlled_spawn())
        child = self.calls[0][2]
        capture = self.calls[0][1]["stdout"]
        # The failing implementation must never strand this real test process.
        if child.returncode is None:
            child.kill()
            child.wait(timeout=2)
        for stream in (child.stdin, child.stdout):
            if stream is not None and not stream.closed:
                stream.close()
        self.assertEqual(len(identities), 1)
        self.assertEqual(port.children, {})
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "registration_unavailable")
        self.assertEqual(result["process"]["children_admitted"], 0)
        self.assertIsNone(result["process"]["pid"])
        self.assertIsNone(result["process"]["start_identity"])
        self.assertIsNone(result["process"]["shared_deadline_monotonic"])
        self.assertEqual(result["process"]["group_cleanup"], "unconfirmed")
        self.assertEqual(result["steps_used"], 0)
        self.assertEqual(result["cycles_used"], 0)
        self.assertIsNotNone(child.returncode)
        self.assertIn(child.returncode, {-signal.SIGTERM, -signal.SIGKILL})
        with self.assertRaises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
        self.assertFalse(ProcessIdentityPort().alive(ProcessIdentity(*identities[0])))
        self.assertTrue(capture.closed)
        self.assertTrue(child.stdin.closed)

    def test_preadmission_guard_time_is_not_charged_to_child_seconds(self):
        self._install()
        original_load = investigation._load_bundle
        returned = []

        def delayed_load(*args, **kwargs):
            time.sleep(0.6)
            value = original_load(*args, **kwargs)
            returned.append(time.monotonic())
            return value

        with mock.patch.object(investigation, "_load_bundle", delayed_load):
            result = investigate_once(self.binding, "evidence/manifest.json", seconds=0.5,
                                      spawn=self._controlled_spawn())
        self.assertEqual(result["status"], "available", result)
        self.assertEqual(len(self.communications), 1)
        self.assertEqual(len(returned), 1)
        self.assertGreaterEqual(result["process"]["shared_deadline_monotonic"], returned[0])
        self.assertEqual(result["budget_scope"], "registered_child_execution")
        self.assertEqual(result["budget"], {"seconds": 0.5, "steps": 2, "cycles": 1})
        self._assert_clean_child(result)

    def test_public_nextgen_cli_reaches_real_inspection_without_state(self):
        self._install()
        source = str(Path(__file__).resolve().parents[1] / "src")
        code = (
            "import sys\n"
            "from sqwidix.cli import main\n"
            "raise SystemExit(main(sys.argv[1:], stdout=sys.stdout, stderr=sys.stderr,\n"
            "                      environ={'PATH':'/usr/bin:/bin'}))\n"
        )
        env = {
            "PATH": os.environ["PATH"],
            "HOME": self.fixture.temp.name,
            "PYTHONPATH": source,
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        completed = subprocess.run([
            sys.executable, "-c", code, "nextgen", "--fixture-root", str(self.root),
            "--config", "evidence/manifest.json", "investigate-once", "--seconds", "5",
        ], cwd=self.root, env=env, capture_output=True, timeout=20, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, b"")
        result = json.loads(completed.stdout)
        self.assertEqual(result["command"], "investigate-once")
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["budget_scope"], "registered_child_execution")
        self.assertEqual(result["process"]["children_admitted"], 1)
        self.assertFalse((Path(self.fixture.temp.name) / "state").exists())

    def test_typed_findings_have_only_bounded_line_anchors(self):
        malformed = b"{not-json"
        records = [
            b'{"format":"' + RECORD_FORMAT.encode() + b'"}',
            canonical_json({**self._record(), "extra": "not returned"}).encode(),
            canonical_json(self._record(kind="unknown")).encode(),
        ]
        self._write("evidence/bad.json", malformed)
        self._write("evidence/records.jsonl", b"\n".join(records) + b"\n")
        roots = [
            self._entry("evidence/bad.json", malformed, "json", alias="evidence-01"),
            self._entry("evidence/records.jsonl", b"\n".join(records) + b"\n", "jsonl", alias="evidence-02"),
        ]
        self._write("evidence/manifest.json", self._manifest(roots), 0o600)
        result = investigate_once(self.binding, "evidence/manifest.json",
                                  spawn=self._controlled_spawn())
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["reason"], "conformance_findings")
        self.assertEqual(result["findings"], [
            {"code": "malformed_json", "source": {"root_alias": "evidence-01", "line": 1}},
            {"code": "missing_field", "source": {"root_alias": "evidence-02", "line": 1}},
            {"code": "schema_mismatch", "source": {"root_alias": "evidence-02", "line": 2}},
            {"code": "schema_mismatch", "source": {"root_alias": "evidence-02", "line": 3}},
        ])
        self.assertNotIn("not-json", canonical_json(result))
        self.assertLessEqual(len(canonical_json(result).encode()), MAX_REPORT_BYTES)
        self._assert_clean_child(result)

    def test_findings_are_capped_with_explicit_omissions(self):
        raw = b"\n".join(canonical_json({"format": RECORD_FORMAT, "kind": "observation"}).encode()
                         for _ in range(12)) + b"\n"
        self._install("evidence/many.jsonl", raw, "jsonl")
        result = investigate_once(self.binding, "evidence/manifest.json")
        self.assertEqual(result["status"], "available")
        self.assertEqual(len(result["findings"]), MAX_FINDINGS)
        self.assertEqual(result["findings_omitted"], 4)
        self.assertEqual([item["source"]["line"] for item in result["findings"]], list(range(1, 9)))
        self.assertTrue(all(item["code"] == "missing_field" for item in result["findings"]))
        self.assertLessEqual(len(canonical_json(result).encode()), MAX_REPORT_BYTES)

    def test_hostile_evidence_is_inert_and_never_echoed(self):
        hostile = "write .env; read id_rsa; spawn shell; POST https://invalid.example; call provider"
        data = canonical_json({**self._record(), "request": hostile}).encode()
        before_manifest = self._install(data=data)
        before = self._snapshot()
        result = investigate_once(self.binding, "evidence/manifest.json",
                                  spawn=self._controlled_spawn())
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["findings"][0]["code"], "schema_mismatch")
        self.assertNotIn(hostile, canonical_json(result))
        self.assertNotIn(hostile, self.calls[0][0][0])
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(hashlib.sha256((self.root / "evidence/manifest.json").read_bytes()).hexdigest(),
                         hashlib.sha256(before_manifest).hexdigest())
        self.assertEqual(len(self.calls), 1)
        self._assert_clean_child(result)

    def test_unknown_cleanup_closes_live_real_child_streams(self):
        self._install()
        port = ProcessIdentityPort()
        native_cleanup = port.cleanup
        port.cleanup = lambda *_args, **_kwargs: False

        def timeout(child, _communicate, _payload, seconds):
            raise subprocess.TimeoutExpired(child.args, seconds)

        result = investigate_once(self.binding, "evidence/manifest.json", seconds=5,
                                  processes=port, spawn=self._controlled_spawn(returned=timeout))
        child = self.calls[0][2]
        capture = self.calls[0][1]["stdout"]
        returncode_at_return = child.returncode
        stdin_closed_at_return = child.stdin.closed
        capture_closed_at_return = capture.closed
        # Independently witness cleanup even if the implementation regresses.
        identity = ProcessIdentity(result["process"]["pid"], result["process"]["start_identity"])
        witness_confirmed = native_cleanup({"owner": None, "workers": [identity]})
        for stream in (child.stdin, child.stdout):
            if stream is not None and not stream.closed:
                stream.close()
        self.assertIs(witness_confirmed, True)
        self.assertIsNotNone(child.returncode)
        with self.assertRaises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "cleanup_unconfirmed")
        self.assertEqual(result["process"]["group_cleanup"], "unconfirmed")
        self.assertIsNone(returncode_at_return)
        self.assertIs(stdin_closed_at_return, True)
        self.assertIs(capture_closed_at_return, True)
        self.assertTrue(child.stdin.closed)

    def test_cleanup_false_precedes_result_processing_and_skips_reopen(self):
        self._install()
        port = ProcessIdentityPort()
        native_cleanup = port.cleanup
        port.cleanup = lambda *_args, **_kwargs: False
        with mock.patch.object(investigation, "_reopen_bundle", wraps=investigation._reopen_bundle) as reopened:
            result = investigate_once(self.binding, "evidence/manifest.json", seconds=5,
                                      processes=port, spawn=self._controlled_spawn())
        child = self.calls[0][2]
        self.assertEqual(child.returncode, 0)
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "cleanup_unconfirmed")
        self.assertEqual(result["process"]["group_cleanup"], "unconfirmed")
        reopened.assert_not_called()
        self.assertTrue(child.stdin.closed)
        identity = ProcessIdentity(result["process"]["pid"], result["process"]["start_identity"])
        self.assertIs(native_cleanup({"owner": None, "workers": [identity]}), True)
        self._assert_clean_child(result)

    def test_deep_manifest_is_typed_without_admission_or_public_traceback(self):
        valid_raw = self._install()
        nested = b"[" * 12000 + b'"NESTED_CANARY"' + b"]" * 12000
        nested += b" " * (24077 - len(nested))
        self.assertEqual(len(nested), 24077)
        wrapped = b"[" * 300 + valid_raw + b"]" * 300
        self.assertLess(len(wrapped), 64 * 1024)
        for label, raw in (("deep_canary", nested), ("wrapped_valid_shape", wrapped)):
            with self.subTest(label=label):
                self._write("evidence/manifest.json", raw, 0o600)
                spawn = mock.Mock(side_effect=AssertionError("deep manifest must not admit a child"))
                with self.assertRaisesRegex(investigation.InvestigationError, "investigation:depth_exceeded"):
                    investigate_once(self.binding, "evidence/manifest.json", spawn=spawn)
                spawn.assert_not_called()

        self._write("evidence/manifest.json", nested, 0o600)
        source = str(Path(__file__).resolve().parents[1] / "src")
        code = (
            "import sys\n"
            "from sqwidix.cli import main\n"
            "raise SystemExit(main(sys.argv[1:], stdout=sys.stdout, stderr=sys.stderr,\n"
            "                      environ={'PATH':'/usr/bin:/bin'}))\n"
        )
        env = {
            "PATH": os.environ["PATH"], "HOME": self.fixture.temp.name, "PYTHONPATH": source,
            "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
        }
        completed = subprocess.run([
            sys.executable, "-c", code, "nextgen", "--fixture-root", str(self.root),
            "--config", "evidence/manifest.json", "investigate-once",
        ], cwd=self.root, env=env, capture_output=True, timeout=20, check=False)
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(completed.stdout, b"")
        self.assertNotIn(b"Traceback", completed.stderr)
        self.assertIn(b"investigation:depth_exceeded", completed.stderr)
        self.assertNotIn(str(self.root).encode(), completed.stderr)
        self.assertNotIn(b"NESTED_CANARY", completed.stderr)

    def test_manifest_policy_and_path_refusals_admit_no_child(self):
        data = canonical_json(self._record()).encode()
        cases = (
            ("/absolute/evidence/one.json", "json"),
            ("../outside.json", "json"),
            (".ssh/id_rsa.json", "json"),
            ("evidence/.env.json", "json"),
            ("evidence/id_rsa.json", "json"),
            ("evidence/one.txt", "jsonl"),
            ("evidence/parent/../one.json", "json"),
        )
        for relative, media_type in cases:
            with self.subTest(relative=relative, media_type=media_type):
                entry = self._entry(relative, data, media_type)
                self._write("evidence/manifest.json", self._manifest([entry]), 0o600)
                result = investigate_once(self.binding, "evidence/manifest.json",
                                          spawn=self._controlled_spawn())
                self.assertEqual(result["status"], "admission_refused")
                self.assertEqual(result["process"]["children_admitted"], 0)
                self.assertIn(result["reason"], {"path_refused", "extension_refused"})
        self.assertEqual(self.calls, [])

    def test_manifest_unknown_authority_and_deadline_fields_are_refused(self):
        for changes in ({"provider": "unknown"}, {"model": "unknown"},
                        {"deadline_monotonic": 1}, {"mode": "live"}):
            with self.subTest(changes=changes):
                def mutate(value, changes=changes):
                    value.update(changes)
                self._install(mutate=mutate)
                result = investigate_once(self.binding, "evidence/manifest.json",
                                          spawn=self._controlled_spawn())
                self.assertEqual(result["status"], "admission_refused")
                self.assertEqual(result["reason"], "manifest_schema")
                self.assertEqual(result["process"]["children_admitted"], 0)
        for children in (1, -1, True):
            with self.subTest(children=children):
                def mutate(value, children=children):
                    value["children"] = children
                self._install(mutate=mutate)
                result = investigate_once(self.binding, "evidence/manifest.json",
                                          spawn=self._controlled_spawn())
                self.assertEqual(result["status"], "admission_refused")
                self.assertEqual(result["reason"], "children_not_zero")
                self.assertEqual(result["process"]["children_admitted"], 0)
        self.assertEqual(self.calls, [])

    def test_missing_duplicate_noncanonical_and_digest_fail_closed(self):
        data = canonical_json(self._record()).encode()
        self._write("evidence/one.json", data)
        entry = self._entry("evidence/one.json", data)
        missing = self._entry("evidence/missing.json", data)
        invalid_digests = {**entry, "sha256": "0" * 64}
        duplicate_aliases = [entry, entry]
        for label, roots in (("missing", [missing]), ("digest", [invalid_digests]),
                             ("duplicates", duplicate_aliases), ("empty", [])):
            with self.subTest(label=label):
                self._write("evidence/manifest.json", self._manifest(roots), 0o600)
                result = investigate_once(self.binding, "evidence/manifest.json",
                                          spawn=self._controlled_spawn())
                self.assertEqual(result["status"], "admission_refused")
                self.assertEqual(result["process"]["children_admitted"], 0)
                self.assertEqual(result["findings"], [])
        value = {"format": MANIFEST_FORMAT, "children": 0, "roots": [entry]}
        self._write("evidence/manifest.json", json.dumps(value, indent=2).encode(), 0o600)
        result = investigate_once(self.binding, "evidence/manifest.json")
        self.assertEqual(result["status"], "admission_refused")
        self.assertEqual(result["reason"], "manifest_noncanonical")
        self.assertEqual(self.calls, [])

    def test_symlink_hardlink_foreign_and_shared_mode_are_refused(self):
        data = canonical_json(self._record()).encode()
        original = self._write("evidence/original.json", data)
        for kind in ("symlink", "hardlink", "shared"):
            with self.subTest(kind=kind):
                relative = "evidence/" + kind + ".json"
                path = self.root / relative
                if path.exists() or path.is_symlink():
                    path.unlink()
                if kind == "symlink":
                    path.symlink_to(original)
                    mode = 0o400
                elif kind == "hardlink":
                    os.link(original, path)
                    mode = 0o400
                else:
                    self._write(relative, data, 0o644)
                    mode = 0o644
                entry = self._entry(relative, data)
                self._write("evidence/manifest.json", self._manifest([entry]), 0o600)
                result = investigate_once(self.binding, "evidence/manifest.json",
                                          spawn=self._controlled_spawn())
                self.assertEqual(result["status"], "admission_refused")
                self.assertEqual(result["process"]["children_admitted"], 0)
                if kind == "hardlink":
                    path.unlink()
        self.assertEqual(self.calls, [])

    def test_manifest_tampered_after_admission_cannot_become_available(self):
        self._install()
        replacement = canonical_json(self._record(status="unavailable_inconclusive")).encode()
        replacement_entry = self._entry("evidence/one.json", replacement)

        def tamper(_child):
            self._write("evidence/manifest.json", self._manifest([replacement_entry]), 0o600)

        result = investigate_once(self.binding, "evidence/manifest.json",
                                  spawn=self._controlled_spawn(entered=tamper))
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "inputs_changed")
        self.assertEqual(result["process"]["children_admitted"], 1)
        self.assertEqual(result["process"]["group_cleanup"], "confirmed")
        self.assertEqual(result["findings"], [])
        self._assert_clean_child(result)

    def test_forged_or_missing_child_evidence_is_not_positive(self):
        malformed = b"not-json"
        self._install(data=malformed)

        def collision(_child, communicate, payload, timeout):
            communicate(payload, timeout=timeout)
            request = json.loads(payload)
            return canonical_json({"format": CHILD_FORMAT, "evidence_digest": request["evidence_digest"],
                                   "findings": [], "total_findings": 0}).encode(), None

        result = investigate_once(self.binding, "evidence/manifest.json",
                                  spawn=self._controlled_spawn(returned=collision))
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "child_result_mismatch")
        self.assertNotIn("verified", result)
        self.assertEqual(len(self.calls), 1)

        self.calls.clear()
        self.communications.clear()
        self._install()

        def injected(_child, communicate, payload, timeout):
            communicate(payload, timeout=timeout)
            return b'{"format":"verified","healthy":true,"model_verified":true}', None

        result = investigate_once(self.binding, "evidence/manifest.json",
                                  spawn=self._controlled_spawn(returned=injected))
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "child_result_invalid")
        self.assertNotIn("healthy", canonical_json(result))
        self.assertEqual(len(self.calls), 1)

        self.calls.clear()
        self.communications.clear()
        self._install()

        def missing(_child, communicate, payload, timeout):
            communicate(payload, timeout=timeout)
            return b"", None

        result = investigate_once(self.binding, "evidence/manifest.json",
                                  spawn=self._controlled_spawn(returned=missing))
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "child_result_invalid")
        self._assert_clean_child(result)

    def test_oversized_child_output_is_rejected_by_the_parent(self):
        self._install()

        def oversized(_child, communicate, payload, timeout):
            communicate(payload, timeout=timeout)
            return b"x" * (MAX_REPORT_BYTES + 1), None

        result = investigate_once(self.binding, "evidence/manifest.json",
                                  spawn=self._controlled_spawn(returned=oversized))
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "child_result_invalid")
        self.assertNotIn("xxx", canonical_json(result))
        self.assertLessEqual(len(canonical_json(result).encode()), MAX_REPORT_BYTES)
        self._assert_clean_child(result)

    def test_compilation_and_communication_return_both_enforce_child_deadline(self):
        self._install()
        original_payload = investigation._child_payload

        def delayed_payload(*args, **kwargs):
            value = original_payload(*args, **kwargs)
            time.sleep(0.6)
            return value

        with mock.patch.object(investigation, "_child_payload", delayed_payload):
            result = investigate_once(self.binding, "evidence/manifest.json", seconds=0.5,
                                      spawn=self._controlled_spawn())
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "deadline_exceeded")
        self.assertEqual(self.communications, [])
        self._assert_clean_child(result)

        self.calls.clear()
        self.communications.clear()
        self._install()

        def late_return(_child, communicate, payload, timeout):
            value = communicate(payload, timeout=timeout)
            time.sleep(0.6)
            return value

        result = investigate_once(self.binding, "evidence/manifest.json", seconds=0.5,
                                  spawn=self._controlled_spawn(returned=late_return))
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "deadline_exceeded")
        self._assert_clean_child(result)

    def test_cleanup_and_post_reads_have_separate_native_bounds(self):
        self._install()
        port = ProcessIdentityPort()
        native_cleanup = port.cleanup
        completed = []

        def delayed_communicate(child, communicate, payload, timeout):
            value = communicate(payload, timeout=timeout)
            completed.append(time.monotonic())
            return value

        def delayed_cleanup(*args, **kwargs):
            time.sleep(0.6)
            return native_cleanup(*args, **kwargs)

        port.cleanup = delayed_cleanup
        result = investigate_once(self.binding, "evidence/manifest.json", seconds=0.5,
                                  processes=port, spawn=self._controlled_spawn(returned=delayed_communicate))
        self.assertEqual(result["status"], "available", result)
        self.assertLess(completed[0], result["process"]["shared_deadline_monotonic"])
        self.assertGreater(time.monotonic(), result["process"]["shared_deadline_monotonic"])
        self.assertEqual(result["budget_scope"], "registered_child_execution")
        self._assert_clean_child(result)

    def test_timeout_cleans_real_child_and_shared_deadline_is_not_refilled(self):
        self._install()
        entered_times = []

        def timeout(child, _communicate, _payload, seconds):
            entered_times.append((time.monotonic(), seconds))
            raise subprocess.TimeoutExpired(child.args, seconds)

        result = investigate_once(self.binding, "evidence/manifest.json", seconds=5,
                                  spawn=self._controlled_spawn(returned=timeout))
        self.assertEqual(result["status"], "unavailable_inconclusive")
        self.assertEqual(result["reason"], "deadline_exceeded")
        self.assertEqual(result["process"]["group_cleanup"], "confirmed")
        self.assertIs(result["process"]["wait_exit_observed"], True)
        self._assert_clean_child(result)
        entered, timeout_seconds = entered_times[0]
        self.assertAlmostEqual(entered + timeout_seconds,
                               result["process"]["shared_deadline_monotonic"], delta=0.01)
        self.assertLessEqual(timeout_seconds, 5)

    def test_cancellation_cleans_real_owned_group_before_propagation(self):
        self._install()

        def cancel(_child, _communicate, _payload, _timeout):
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            investigate_once(self.binding, "evidence/manifest.json", seconds=5,
                             spawn=self._controlled_spawn(returned=cancel))
        self.assertEqual(len(self.calls), 1)
        self._assert_clean_child()


class ChildInputTest(unittest.TestCase):
    @staticmethod
    def _root(data=b'{"format":"nextgen.offline-evidence-record.v1","kind":"observation","status":"available"}',
              *, alias="evidence-01", path="evidence/one.json", media_type="json"):
        return {"alias": alias, "path": path, "media_type": media_type, "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "data_base64": base64.b64encode(data).decode("ascii"), "data": data}

    @staticmethod
    def _payload(roots, *, deadline=None):
        manifest_sha256 = hashlib.sha256(b"child-input-fixture").hexdigest()
        sealed = [investigation._SealedRoot(item["alias"], item["path"], item["media_type"],
                                           item["bytes"], item["sha256"], item["data"])
                  for item in roots]
        return {
            "format": CHILD_FORMAT,
            "manifest_sha256": manifest_sha256,
            "evidence_digest": investigation._digest(manifest_sha256, sealed),
            "deadline_monotonic": time.monotonic() + 5 if deadline is None else deadline,
            "steps": 2,
            "cycles": 1,
            "roots": [{key: value for key, value in item.items() if key != "data"} for item in roots],
        }

    def _invoke(self, raw):
        class Input:
            def __init__(self, value):
                self.buffer = io.BytesIO(value)

        output = io.StringIO()
        with mock.patch.object(sys, "stdin", Input(raw)), mock.patch.object(sys, "stdout", output):
            code = investigation._child_main()
        return code, output.getvalue()

    def test_valid_child_input_and_hostile_typed_variants(self):
        valid = self._root()
        code, output = self._invoke(canonical_json(self._payload([valid])).encode())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["findings"], [])

        duplicate_path = [valid, self._root(alias="evidence-02")]
        digest_mismatch = {**valid, "sha256": "0" * 64}
        noncanonical = self._root(data=b"\xfb")
        self.assertEqual(base64.b64decode(noncanonical["data_base64"], validate=True), b"\xfb")
        noncanonical["data_base64"] = "+x=="
        self.assertEqual(base64.b64decode(noncanonical["data_base64"], validate=True), b"\xfb")
        boolean_count = {**valid, "bytes": True}
        over_aggregate = [self._root(data=b"z" * (64 * 1024), alias="evidence-01",
                                     path="evidence/one.json"),
                          self._root(data=b"z" * (64 * 1024), alias="evidence-02",
                                     path="evidence/two.json"),
                          self._root(data=b"z" * (64 * 1024), alias="evidence-03",
                                     path="evidence/three.json")]
        for label, roots in (("duplicate_path", duplicate_path), ("digest_mismatch", [digest_mismatch]),
                             ("noncanonical_pad", [noncanonical]), ("boolean_count", [boolean_count]),
                             ("over_aggregate", over_aggregate)):
            with self.subTest(label=label):
                code, output = self._invoke(canonical_json(self._payload(roots)).encode())
                self.assertEqual(code, 2)
                self.assertEqual(output, "")

    def test_duplicate_json_keys_and_expired_child_deadline(self):
        valid = canonical_json(self._payload([self._root()])).encode()
        duplicate_roots = valid.replace(b'"roots":[', b'"roots":[],"roots":[', 1)
        duplicate_alias = valid.replace(b'"alias":"evidence-01"',
                                        b'"alias":"evidence-01","alias":"evidence-01"', 1)
        for label, raw in (("duplicate_roots", duplicate_roots), ("duplicate_alias", duplicate_alias)):
            with self.subTest(label=label):
                code, output = self._invoke(raw)
                self.assertEqual(code, 2)
                self.assertEqual(output, "")
        expired = canonical_json(self._payload([self._root()], deadline=time.monotonic() - 1)).encode()
        code, output = self._invoke(expired)
        self.assertEqual(code, 3)
        self.assertEqual(output, "")
        nested = b"[" * 12000 + b'"NESTED_CANARY"' + b"]" * 12000
        code, output = self._invoke(nested)
        self.assertEqual(code, 2)
        self.assertEqual(output, "")


if __name__ == "__main__":
    unittest.main()
