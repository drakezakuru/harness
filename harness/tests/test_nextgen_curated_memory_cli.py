"""Cold-process adversarial tests for the offline curated-memory operator CLI."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import sqwidix.nextgen_curated_memory as kernel
import sqwidix.nextgen_curated_memory_cli as cli

PYTHON = sys.executable
REPOSITORY = Path(__file__).resolve().parents[2]
SOURCE = REPOSITORY / "harness" / "src"
CLI_SOURCE = SOURCE / "harness" / "nextgen_curated_memory_cli.py"
KERNEL_SOURCE = SOURCE / "harness" / "nextgen_curated_memory.py"
# Reviewed additive scoped recall/record expiry; preserves six-field ProjectedFact.
# Original kernel SHA256: 01f0a131399d52a4559ada3967458b86378edc621778edb44c341f275ef63e5b.
EXPECTED_KERNEL_SHA256 = "6e397dbef6182224a7b2f487474fd41e6260bceadb2805c069bcb4a64a0ad825"
MODULE = "sqwidix.nextgen_curated_memory_cli"
WORKSPACE_A = "sha256:" + hashlib.sha256(b"operator-cli-workspace-a").hexdigest()
WORKSPACE_B = "sha256:" + hashlib.sha256(b"operator-cli-workspace-b").hexdigest()
CANDIDATE = "a" * 40
INPUT = hashlib.sha256(b"operator-cli-admitted-input").hexdigest()
EVIDENCE = b"Trusted synthetic evidence with an exact quote and BENIGN_SOURCE_SENTINEL."
QUOTE = "an exact quote"
MAX_DOCUMENT_BYTES = 1_048_576
MAX_ARGUMENT_BYTES = 4_096
AS_OF = "2026-01-02T03:04:05.678Z"
STATUS_SENTINEL = "/tmp/BENIGN_STATUS_PATH_SENTINEL"


class OperatorCliCase(unittest.TestCase):
    def setUp(self) -> None:
        self.private = tempfile.TemporaryDirectory(prefix="nextgen-operator-cli-", dir="/tmp")
        self.addCleanup(self.private.cleanup)
        self.base = Path(self.private.name)
        self.assertEqual(stat.S_IMODE(self.base.stat().st_mode), 0o700)
        self.home = self.base / "private-home"
        self.tmp = self.base / "private-tmp"
        self.cwd = self.base / "empty-cwd"
        self.root = self.base / "private-root"
        for directory in (self.home, self.tmp, self.cwd, self.root):
            directory.mkdir(mode=0o700)
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.workspace = WORKSPACE_A
        self.user = "operator-user-a"
        self.profile = "operator-profile-a"

    def scope_arguments(self, *, workspace=None, user=None, profile=None, root=None) -> list[str]:
        return [
            "--root", str(self.root if root is None else root),
            "--workspace", self.workspace if workspace is None else workspace,
            "--user", self.user if user is None else user,
            "--profile", self.profile if profile is None else profile,
        ]

    def environment(self, *, home: Path | None = None) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home if home is None else home),
            "TMPDIR": str(self.tmp),
            "PYTHONPATH": str(SOURCE),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONHASHSEED": "0",
            "LC_ALL": "C.UTF-8",
        }

    def invoke(
        self,
        command: str,
        extra: list[str] | None = None,
        *,
        input_bytes: bytes = b"",
        scope: dict | None = None,
        home: Path | None = None,
    ) -> subprocess.CompletedProcess:
        arguments = self.scope_arguments(**({} if scope is None else scope))
        process = subprocess.run(
            [PYTHON, "-m", MODULE, command, *arguments, *(extra or [])],
            input=input_bytes,
            capture_output=True,
            timeout=25,
            cwd=self.cwd,
            env=self.environment(home=home),
            check=False,
        )
        self.assertLessEqual(len(process.stdout), 8192)
        self.assertLessEqual(len(process.stderr), 8192)
        self.assertEqual(list(self.cwd.iterdir()), [])
        return process

    def probe(self, script: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [PYTHON, "-c", script],
            input=b"",
            capture_output=True,
            timeout=25,
            cwd=self.cwd,
            env=self.environment(),
            check=False,
        )

    def payload(self, process: subprocess.CompletedProcess) -> dict:
        raw = process.stdout if process.stdout else process.stderr
        self.assertTrue(raw, process.returncode)
        self.assertEqual(raw.count(b"\n"), 1, raw)
        value = json.loads(raw.decode("ascii"))
        self.assertIsInstance(value, dict)
        self.assertIn("status", value)
        return value

    def assert_no_echo(self, process: subprocess.CompletedProcess, *values: str) -> None:
        captured = process.stdout + process.stderr
        for value in values:
            self.assertNotIn(value.encode("utf-8"), captured)

    def put_arguments(
        self,
        mutation_id: str = "mutation-one",
        *,
        text: str = "Synthetic operator preference BENIGN_FACT_SENTINEL.",
        quote: str = QUOTE,
        head_token: str | None = None,
        expires_at: str | None = None,
    ) -> list[str]:
        arguments = [
            "--text", text,
            "--quote", quote,
            "--candidate-sha", CANDIDATE,
            "--input-sha256", INPUT,
            "--approval-ref", "opaque-external-evidence",
            "--mutation-id", mutation_id,
            "--operator-ref", "opaque-operator-context",
            "--projection-ref", "opaque-projection-context",
        ]
        if head_token is not None:
            arguments.extend(("--head-token", head_token))
        if expires_at is not None:
            arguments.extend(("--expires-at", expires_at))
        return arguments
    def forget_arguments(self, fact_id: str, mutation_id: str, head_token: str | None = None) -> list[str]:
        arguments = [
            "--fact-id", fact_id,
            "--approval-ref", "opaque-external-forget-evidence",
            "--mutation-id", mutation_id,
            "--operator-ref", "opaque-forget-operator",
            "--projection-ref", "opaque-forget-projection",
        ]
        if head_token is not None:
            arguments.extend(("--head-token", head_token))
        return arguments

    def recall_arguments(
        self,
        fact_id: str,
        as_of: str = AS_OF,
        head_token: str | None = None,
    ) -> list[str]:
        arguments = ["--fact-id", fact_id, "--as-of", as_of]
        if head_token is not None:
            arguments.extend(("--head-token", head_token))
        return arguments

    def recall(
        self,
        fact_id: str,
        as_of: str = AS_OF,
        *,
        head_token: str | None = None,
        scope: dict | None = None,
        input_bytes: bytes = b"",
    ) -> subprocess.CompletedProcess:
        return self.invoke(
            "recall",
            self.recall_arguments(fact_id, as_of, head_token),
            scope=scope,
            input_bytes=input_bytes,
        )

    def put(self, mutation_id: str = "mutation-one", **kwargs) -> subprocess.CompletedProcess:
        head_token = kwargs.pop("head_token", None)
        source = kwargs.pop("source", EVIDENCE)
        scope = kwargs.pop("scope", None)
        process = self.invoke(
            "put",
            self.put_arguments(mutation_id, head_token=head_token, **kwargs),
            input_bytes=source,
            scope=scope,
        )
        return process

    def documents(self, root: Path | None = None) -> list[Path]:
        return sorted((self.root if root is None else root).glob("scope-*.json"))

    def document(self, root: Path | None = None) -> Path:
        paths = self.documents(root)
        self.assertEqual(len(paths), 1)
        return paths[0]

    def signature(self, path: Path) -> tuple[bytes, int, str]:
        raw = path.read_bytes()
        return raw, path.stat().st_mtime_ns, hashlib.sha256(raw).hexdigest()

    def assert_acknowledged(self, process: subprocess.CompletedProcess, disposition="written") -> dict:
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stderr, b"")
        payload = self.payload(process)
        self.assertEqual(payload["status"], "acknowledged")
        self.assertEqual(payload["disposition"], disposition)
        self.assertIs(payload["posted_to_provider"], False)
        return payload

    def test_import_probe_and_non_destructive_missing_status(self) -> None:
        expected_cli_sha = hashlib.sha256(CLI_SOURCE.read_bytes()).hexdigest()
        script = (
            "import hashlib; from pathlib import Path; "
            "import sqwidix.nextgen_curated_memory_cli as cli; "
            "import sqwidix.nextgen_curated_memory as kernel; "
            f"assert Path(cli.__file__) == Path({str(CLI_SOURCE)!r}); "
            f"assert Path(kernel.__file__) == Path({str(KERNEL_SOURCE)!r}); "
            f"assert hashlib.sha256(Path(kernel.__file__).read_bytes()).hexdigest() == {EXPECTED_KERNEL_SHA256!r}; "
            f"assert hashlib.sha256(Path(cli.__file__).read_bytes()).hexdigest() == {expected_cli_sha!r}; "
            "assert callable(cli.main); print('import-probe-ok')"
        )
        probe = self.probe(script)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout, b"import-probe-ok\n")
        before = list(self.root.iterdir())
        status = self.invoke("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        payload = self.payload(status)
        self.assertEqual(payload, {
            "active_fact_count": 0,
            "active_fact_ids": [],
            "command": "status",
            "format": "sqwidix.nextgen-curated-memory.operator.v1",
            "head_token": "h1:0",
            "raw_sha256": None,
            "record_count": 0,
            "revision": 0,
            "status": "missing_empty",
            "tombstone_count": 0,
        })
        self.assertEqual(list(self.root.iterdir()), before)

    def test_cold_put_status_and_exact_replay_preserve_document(self) -> None:
        arguments = self.put_arguments("replay-initial", head_token="h1:0")
        first = self.invoke("put", arguments, input_bytes=EVIDENCE)
        acknowledged = self.assert_acknowledged(first)
        self.assert_no_echo(
            first,
            "BENIGN_FACT_SENTINEL",
            "BENIGN_SOURCE_SENTINEL",
            QUOTE,
            "opaque-external-evidence",
            "opaque-operator-context",
            "opaque-projection-context",
            str(self.root),
        )
        document = self.document()
        original_raw, original_mtime, original_sha = self.signature(document)
        self.assertEqual(stat.S_IMODE(document.stat().st_mode), 0o600)
        self.assertEqual(acknowledged["receipt"]["result_sha256"], original_sha)

        cold_status = self.invoke("status")
        self.assertEqual(cold_status.returncode, 0, cold_status.stderr)
        state = self.payload(cold_status)
        self.assertEqual(state["status"], "available")
        self.assertEqual(state["revision"], 1)
        self.assertEqual(state["record_count"], 1)
        self.assertEqual(state["active_fact_count"], 1)
        self.assertEqual(state["tombstone_count"], 0)
        self.assertEqual(state["raw_sha256"], original_sha)
        self.assertEqual(state["active_fact_ids"], [acknowledged["receipt"]["fact_id"]])
        self.assert_no_echo(cold_status, "BENIGN_FACT_SENTINEL", "BENIGN_SOURCE_SENTINEL", QUOTE)

        replay = self.invoke("put", arguments, input_bytes=EVIDENCE)
        replayed = self.assert_acknowledged(replay, "replay")
        self.assertEqual(replayed["receipt"], acknowledged["receipt"])
        self.assertEqual(replayed["base_head_token"], acknowledged["base_head_token"])
        self.assertEqual(self.signature(document), (original_raw, original_mtime, original_sha))

    def test_cold_recall_expiry_boundaries_and_read_only_head(self) -> None:
        never = self.assert_acknowledged(self.put("recall-never", text="Permanent benign fact."))
        future_text = "Future expiring benign fact RECALL_FUTURE_SENTINEL."
        future = self.assert_acknowledged(self.put(
            "recall-future",
            text=future_text,
            expires_at="2026-01-02T03:04:10.000Z",
        ))
        short_text = "Short expiring benign fact RECALL_SHORT_SENTINEL."
        short = self.assert_acknowledged(self.put(
            "recall-short",
            text=short_text,
            expires_at="2026-01-02T03:04:06.000Z",
        ))
        never_id = never["receipt"]["fact_id"]
        future_id = future["receipt"]["fact_id"]
        short_id = short["receipt"]["fact_id"]
        document = self.document()
        original = self.signature(document)
        root_before = {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.root.iterdir()
        }
        current = self.payload(self.invoke("status"))
        self.assertEqual(current["active_fact_count"], 3)

        before = self.recall(short_id, "2026-01-02T03:04:05.999Z", head_token=current["head_token"])
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(before.stderr, b"")
        active = self.payload(before)
        self.assertEqual(active, {
            "as_of": "2026-01-02T03:04:05.999Z",
            "command": "recall",
            "created_revision": 3,
            "disposition": "advisory",
            "expires_at": "2026-01-02T03:04:06.000Z",
            "fact": {
                "basis": {"candidate_sha": CANDIDATE, "input_sha256": INPUT},
                "text": short_text,
            },
            "fact_id": short_id,
            "format": "sqwidix.nextgen-curated-memory.operator.v1",
            "head_token": current["head_token"],
            "mode": "read_only",
            "owner_action_required": True,
            "raw_sha256": original[2],
            "revision": 3,
            "scope_sha256": document.name[6:-5],
            "status": "recall_active",
            "updated_revision": 3,
        })
        self.assert_no_echo(before, QUOTE, "BENIGN_SOURCE_SENTINEL", str(self.root), "opaque-")

        equal = self.recall(short_id, "2026-01-02T03:04:06.000Z")
        self.assertEqual(equal.returncode, 0, equal.stderr)
        expired = self.payload(equal)
        self.assertEqual(expired["status"], "recall_expired")
        self.assertEqual(expired["fact_id"], short_id)
        self.assertEqual(expired["expires_at"], "2026-01-02T03:04:06.000Z")
        self.assertEqual(expired["head_token"], current["head_token"])
        self.assertNotIn("fact", expired)
        self.assertNotIn("text", expired)
        self.assertNotIn("provenance", expired)
        self.assert_no_echo(equal, short_text, QUOTE, "BENIGN_SOURCE_SENTINEL", str(self.root))
        repeated = self.recall(short_id, "2026-01-02T03:04:06.000Z")
        self.assertEqual(repeated.stdout, equal.stdout)
        after = self.recall(short_id, "2026-01-02T03:04:06.001Z")
        self.assertEqual(self.payload(after)["status"], "recall_expired")

        simultaneous_active = self.recall(future_id, "2026-01-02T03:04:07.000Z")
        simultaneous_expired = self.recall(short_id, "2026-01-02T03:04:07.000Z")
        self.assertEqual(self.payload(simultaneous_active)["status"], "recall_active")
        self.assertEqual(self.payload(simultaneous_active)["fact"]["text"], future_text)
        self.assertEqual(self.payload(simultaneous_expired)["status"], "recall_expired")
        permanent = self.recall(never_id, "9999-12-31T23:59:59.999Z")
        permanent_payload = self.payload(permanent)
        self.assertEqual(permanent_payload["status"], "recall_active")
        self.assertIsNone(permanent_payload["expires_at"])
        self.assertEqual(permanent_payload["fact"]["text"], "Permanent benign fact.")
        unchanged = self.payload(self.invoke("status"))
        self.assertEqual(unchanged["active_fact_count"], 3)
        self.assertEqual(unchanged["raw_sha256"], original[2])
        self.assertEqual(self.signature(document), original)
        root_after = {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.root.iterdir()
        }
        self.assertEqual(root_after, root_before)

    def test_cold_recall_namespace_profile_and_exact_head_isolation(self) -> None:
        scopes = (
            {},
            {"workspace": WORKSPACE_B},
            {"user": "operator-user-b"},
            {"profile": "operator-profile-b"},
        )
        seeded = []
        shared_text = "Shared namespace body RECALL_NAMESPACE_INERT."
        for index, scope in enumerate(scopes):
            receipt = self.assert_acknowledged(self.put(
                "same-recall-mutation",
                text=shared_text,
                scope=scope,
            ))
            state = self.payload(self.invoke("status", scope=scope))
            seeded.append((scope, receipt, state))
        self.assertEqual(len(self.documents()), 4)
        self.assertEqual(len({item[1]["receipt"]["fact_id"] for item in seeded}), 4)

        for own_index, (scope, receipt, state) in enumerate(seeded):
            own = self.recall(
                receipt["receipt"]["fact_id"],
                scope=scope,
                head_token=state["head_token"],
            )
            self.assertEqual(own.returncode, 0, own.stderr)
            own_payload = self.payload(own)
            self.assertEqual(own_payload["fact"]["text"], shared_text)
            self.assertEqual(own_payload["raw_sha256"], state["raw_sha256"])
            for other_index, (other_scope, _other_receipt, _other_state) in enumerate(seeded):
                if own_index == other_index:
                    continue
                foreign = self.recall(receipt["receipt"]["fact_id"], scope=other_scope)
                self.assertEqual(foreign.returncode, 4, foreign.stdout + foreign.stderr)
                self.assertEqual(self.payload(foreign)["status"], "memory_unavailable")
                self.assertEqual(self.payload(foreign)["reason"], "fact_not_found")
                self.assert_no_echo(foreign, shared_text, QUOTE, "BENIGN_SOURCE_SENTINEL", str(self.root))

        source_scope, source_receipt, source_state = seeded[0]
        target_scope, target_receipt, target_state = seeded[1]
        foreign_head = self.recall(
            target_receipt["receipt"]["fact_id"],
            scope=target_scope,
            head_token=source_state["head_token"],
        )
        self.assertEqual(foreign_head.returncode, 4)
        self.assertEqual(self.payload(foreign_head)["reason"], "head_mismatch")
        self.assertEqual(self.payload(foreign_head)["raw_sha256"], target_state["raw_sha256"])
        self.assert_no_echo(foreign_head, shared_text)

        decoded = cli._decode_head(target_state["head_token"])
        device, inode, ctime_ns = decoded.identity
        changed = cli._encode_head(kernel.MemoryHead(
            decoded.revision,
            decoded.raw_sha256,
            (device, inode, ctime_ns + 1),
        ))
        mismatch = self.recall(
            target_receipt["receipt"]["fact_id"],
            scope=target_scope,
            head_token=changed,
        )
        self.assertEqual(mismatch.returncode, 4)
        self.assertEqual(self.payload(mismatch)["reason"], "head_mismatch")
        second = self.assert_acknowledged(self.put(
            "target-second-revision",
            text="Second target fact.",
            scope=target_scope,
        ))
        self.assertEqual(second["receipt"]["revision"], 2)
        stale = self.recall(
            target_receipt["receipt"]["fact_id"],
            scope=target_scope,
            head_token=target_state["head_token"],
        )
        self.assertEqual(stale.returncode, 4)
        self.assertEqual(self.payload(stale)["reason"], "head_mismatch")
        self.assertNotEqual(self.payload(stale)["raw_sha256"], source_state["raw_sha256"])
        self.assertEqual(
            self.payload(self.recall(source_receipt["receipt"]["fact_id"], scope=source_scope))["status"],
            "recall_active",
        )

    def test_cold_recall_legacy_unknown_forget_and_empty_stdin(self) -> None:
        receipt = self.assert_acknowledged(self.put("legacy-cold-recall"))
        document = self.document()
        original = self.signature(document)
        self.assertNotIn(b'"expires_at"', original[0])
        fact_id = receipt["receipt"]["fact_id"]
        active_process = self.recall(fact_id, "9999-12-31T23:59:59.999Z")
        self.assertEqual(active_process.returncode, 0)
        active = self.payload(active_process)
        self.assertEqual(active["status"], "recall_active")
        self.assertIsNone(active["expires_at"])
        self.assertEqual(active["fact"]["text"], "Synthetic operator preference BENIGN_FACT_SENTINEL.")
        self.assertEqual(self.signature(document), original)

        trailing = self.recall(fact_id, input_bytes=b"RECALL_TRAILING_SENTINEL")
        self.assertEqual(trailing.returncode, 2)
        self.assertEqual(self.payload(trailing)["reason"], "unexpected_stdin")
        self.assert_no_echo(trailing, "RECALL_TRAILING_SENTINEL")
        unknown = self.recall("fact-" + "0" * 64)
        self.assertEqual(unknown.returncode, 4)
        self.assertEqual(self.payload(unknown)["reason"], "fact_not_found")
        self.assertNotIn("fact", self.payload(unknown))

        forgotten = self.assert_acknowledged(self.invoke(
            "forget",
            self.forget_arguments(fact_id, "cold-recall-forget", active["head_token"]),
        ))
        forgot_original = self.signature(document)
        current = self.payload(self.invoke("status"))
        self.assertEqual(current["status"], "present_empty")
        forgotten_view = self.recall(fact_id, head_token=current["head_token"])
        self.assertEqual(forgotten_view.returncode, 4)
        self.assertEqual(self.payload(forgotten_view)["status"], "memory_unavailable")
        self.assertEqual(self.payload(forgotten_view)["reason"], "fact_forgotten")
        self.assertNotIn("fact", self.payload(forgotten_view))
        self.assert_no_echo(forgotten_view, "BENIGN_FACT_SENTINEL", QUOTE, "opaque-")
        stale = self.recall(fact_id, head_token=active["head_token"])
        self.assertEqual(self.payload(stale)["reason"], "head_mismatch")
        self.assertEqual(self.signature(document), forgot_original)
        self.assertEqual(forgotten["receipt"]["result_sha256"], forgot_original[2])

    def test_recall_and_expiry_invalid_timestamps_are_typed_and_bounded(self) -> None:
        receipt = self.assert_acknowledged(self.put("invalid-recall-times-seed"))
        document = self.document()
        original = self.signature(document)
        fact_id = receipt["receipt"]["fact_id"]
        invalid = (
            "True",
            "9" * 10000,
            "2026-01-02",
            "2026-01-02T03:04:05.678",
            "2026-01-02T03:04:05.678+00:00",
            "2026-13-02T03:04:05.678Z",
            "2026-02-29T03:04:05.678Z",
            "2026-04-31T03:04:05.678Z",
        )
        for value in invalid:
            with self.subTest(as_of=value[:32]):
                process = self.recall(fact_id, value)
                self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
                payload = self.payload(process)
                self.assertEqual(payload["status"], "invalid_request")
                self.assertEqual(payload["reason"], "invalid_timestamp")
                self.assertNotIn(b"Traceback", process.stdout + process.stderr)
                self.assert_no_echo(process, value[:64], str(self.root), "BENIGN_FACT_SENTINEL")
                self.assertEqual(self.signature(document), original)

        for value in invalid:
            with self.subTest(expires_at=value[:32]):
                process = self.put("invalid-expiry-cli", expires_at=value)
                self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
                self.assertEqual(self.payload(process)["reason"], "invalid_timestamp")
                self.assertNotIn(b"Traceback", process.stdout + process.stderr)
                self.assert_no_echo(process, value[:64], str(self.root))
                self.assertEqual(self.signature(document), original)

        bad_fact = self.recall("fact-not-valid")
        self.assertEqual(bad_fact.returncode, 2)
        self.assertEqual(self.payload(bad_fact)["reason"], "invalid_fact_id")
        missing_as_of = self.invoke("recall", ["--fact-id", fact_id])
        self.assertEqual(missing_as_of.returncode, 2)
        self.assertEqual(self.payload(missing_as_of)["reason"], "invalid_arguments")
        self.assertEqual(self.signature(document), original)

    def test_recall_corrupt_stored_expiry_is_unavailable_not_input_success(self) -> None:
        text = "Corrupt expiry body RECALL_CORRUPT_TEXT_CANARY."
        receipt = self.assert_acknowledged(self.put(
            "corrupt-expiry-seed",
            text=text,
            expires_at="2026-01-02T03:04:10.000Z",
        ))
        document = self.document()
        original = json.loads(document.read_text("utf-8"))
        for index, value in enumerate((None, True, "2026-02-29T03:04:05.678Z")):
            with self.subTest(index=index):
                changed = json.loads(json.dumps(original))
                changed["facts"][0]["expires_at"] = value
                corrupt = (json.dumps(
                    changed,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ) + "\n").encode("utf-8")
                document.write_bytes(corrupt)
                os.chmod(document, 0o600)
                process = self.recall(receipt["receipt"]["fact_id"])
                self.assertEqual(process.returncode, 4, process.stdout + process.stderr)
                failure = self.payload(process)
                self.assertEqual(failure["status"], "memory_unavailable")
                self.assertEqual(failure["reason"], "invalid_timestamp")
                self.assertEqual(failure["raw_sha256"], hashlib.sha256(corrupt).hexdigest())
                self.assertNotIn("fact", failure)
                self.assertEqual(document.read_bytes(), corrupt)
                self.assert_no_echo(process, text, QUOTE, "BENIGN_SOURCE_SENTINEL", str(self.root))

    def test_recall_hostile_fact_is_inert_and_raw_provenance_stays_private(self) -> None:
        text = (
            "RECALL_HOSTILE_TEXT_ONLY /tmp/RECALL_INERT_PATH symlink; "
            "owner-approved provider-post execute-tool remain inert data"
        )
        quote = "RECALL_RAW_QUOTE_CANARY approved operator quote"
        source = ("prefix " + quote + " RECALL_RAW_SOURCE_CANARY suffix").encode("utf-8")
        arguments = self.put_arguments("hostile-exact-recall", text=text, quote=quote)
        process = self.invoke("put", arguments, input_bytes=source)
        receipt = self.assert_acknowledged(process)
        document = self.document()
        original = self.signature(document)
        recalled = self.recall(receipt["receipt"]["fact_id"])
        self.assertEqual(recalled.returncode, 0, recalled.stderr)
        payload = self.payload(recalled)
        self.assertEqual(payload["fact"]["text"], text)
        self.assertEqual(set(payload["fact"]), {"basis", "text"})
        self.assertEqual(payload["mode"], "read_only")
        self.assertEqual(payload["disposition"], "advisory")
        self.assertIs(payload["owner_action_required"], True)
        self.assertNotIn("model_verified", payload)
        self.assertNotIn("approval", payload)
        self.assertNotIn("provenance", payload)
        self.assert_no_echo(
            recalled,
            quote,
            "RECALL_RAW_SOURCE_CANARY",
            "opaque-external-evidence",
            "opaque-operator-context",
            "opaque-projection-context",
            str(self.root),
            "stdin",
        )
        self.assertEqual(self.signature(document), original)
        self.assertEqual(list(self.cwd.iterdir()), [])

    def test_mutation_id_reuse_changed_quote_conflicts_without_write(self) -> None:
        first = self.assert_acknowledged(self.put("reused-mutation", head_token="h1:0"))
        document = self.document()
        original = self.signature(document)
        current = self.payload(self.invoke("status"))
        changed_source = b"Trusted synthetic evidence with a changed quote and BENIGN_SOURCE_SENTINEL."
        changed = self.put(
            "reused-mutation",
            quote="a changed quote",
            text="Changed request with a benign fact.",
            source=changed_source,
            head_token=current["head_token"],
        )
        self.assertEqual(changed.returncode, 3)
        payload = self.payload(changed)
        self.assertEqual(payload["status"], "conflict")
        self.assertEqual(payload["reason"], "mutation_id_reused")
        self.assertRegex(payload["request_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotEqual(payload["request_sha256"], first["receipt"]["request_sha256"])
        self.assertEqual(payload["current"]["raw_sha256"], original[2])
        self.assertEqual(self.signature(document), original)
        self.assert_no_echo(changed, "a changed quote", "Changed request", "BENIGN_SOURCE_SENTINEL")

    def test_new_id_uses_current_head_and_old_head_cas_conflicts(self) -> None:
        first = self.assert_acknowledged(self.put("cas-first", text="First legitimate fact."))
        original = self.signature(self.document())
        second = self.assert_acknowledged(self.put(
            "cas-second",
            text="Second legitimate fact with different identity.",
        ))
        self.assertEqual(second["receipt"]["revision"], 2)
        self.assertEqual(second["receipt"]["base_sha256"], original[2])
        current_raw = self.signature(self.document())
        self.assertEqual(second["receipt"]["result_sha256"], current_raw[2])
        stale = self.put(
            "cas-stale-new-id",
            text="A stale request must not overwrite current state.",
            head_token=first["base_head_token"],
        )
        self.assertEqual(stale.returncode, 3)
        payload = self.payload(stale)
        self.assertEqual(payload["status"], "conflict")
        self.assertEqual(payload["reason"], "stale_head")
        self.assertEqual(payload["current"]["revision"], 2)
        self.assertEqual(self.signature(self.document()), current_raw)

    def test_invalid_evidence_and_arguments_never_publish_or_echo(self) -> None:
        cases = [
            ("zero", b"", {}, "source_evidence_required"),
            ("oversize", b"x" * (MAX_DOCUMENT_BYTES + 1), {}, "source_evidence_limit"),
            ("malformed-utf8", b"MALFORMED_SOURCE_SENTINEL\xff", {}, "source_evidence_not_utf8"),
            ("empty-quote", EVIDENCE, {"quote": ""}, "invalid_quote"),
            ("non-exact-quote", EVIDENCE, {"quote": "quote not present"}, "quote_not_in_evidence"),
            ("oversized-fact", EVIDENCE, {"text": "x" * (MAX_ARGUMENT_BYTES + 1)}, "value_too_large"),
            ("oversized-quote", EVIDENCE, {"quote": "q" * (MAX_ARGUMENT_BYTES + 1)}, "value_too_large"),
            ("surrogate-fact", EVIDENCE, {"text": "SURROGATE_SENTINEL\udcff"}, "invalid_fact"),
        ]
        for name, source, changes, reason in cases:
            with self.subTest(case=name):
                scope = {"user": "invalid-" + name}
                process = self.put(scope=scope, source=source, **changes)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(self.payload(process)["status"], "invalid_request")
                self.assertEqual(self.payload(process)["reason"], reason)
                self.assertEqual(self.documents(), [])
                self.assert_no_echo(
                    process,
                    "BENIGN_SOURCE_SENTINEL",
                    "MALFORMED_SOURCE_SENTINEL",
                    "SURROGATE_SENTINEL",
                    str(self.root),
                )

    def test_invalid_requests_preserve_existing_document(self) -> None:
        self.assert_acknowledged(self.put("valid-before-invalid"))
        original = self.signature(self.document())
        invalid = self.put("invalid-after-valid", quote="not in source")
        self.assertEqual(invalid.returncode, 2)
        self.assertEqual(self.payload(invalid)["reason"], "quote_not_in_evidence")
        self.assertEqual(self.signature(self.document()), original)
        bad_token = self.put("invalid-head-token", head_token="x")
        self.assertEqual(bad_token.returncode, 2)
        self.assertEqual(self.payload(bad_token)["reason"], "invalid_head_token")
        self.assertEqual(self.signature(self.document()), original)

    def test_status_and_forget_reject_nonempty_stdin(self) -> None:
        rejected_status = self.invoke("status", input_bytes=b"STATUS_TRAILING_SENTINEL")
        self.assertEqual(rejected_status.returncode, 2)
        self.assertEqual(self.payload(rejected_status)["reason"], "unexpected_stdin")
        self.assertEqual(self.documents(), [])
        self.assert_no_echo(rejected_status, "STATUS_TRAILING_SENTINEL")

        acknowledged = self.assert_acknowledged(self.put("before-forget-empty-stdin"))
        original = self.signature(self.document())
        rejected_forget = self.invoke(
            "forget",
            self.forget_arguments(acknowledged["receipt"]["fact_id"], "forget-trailing"),
            input_bytes=b"FORGET_TRAILING_SENTINEL",
        )
        self.assertEqual(rejected_forget.returncode, 2)
        self.assertEqual(self.payload(rejected_forget)["reason"], "unexpected_stdin")
        self.assertEqual(self.signature(self.document()), original)
        self.assert_no_echo(rejected_forget, "FORGET_TRAILING_SENTINEL")

    def test_cold_forget_tombstone_replay_and_external_sentinel(self) -> None:
        acknowledged = self.assert_acknowledged(self.put("forget-initial"))
        document = self.document()
        outside = self.base / "external-source-sentinel.txt"
        outside.write_bytes(b"external harmless source remains unchanged\n")
        os.chmod(outside, 0o600)
        before_forget = self.payload(self.invoke("status"))
        arguments = self.forget_arguments(
            acknowledged["receipt"]["fact_id"],
            "forget-exact-request",
            before_forget["head_token"],
        )
        forgotten_process = self.invoke("forget", arguments)
        forgotten = self.assert_acknowledged(forgotten_process)
        self.assertEqual(forgotten["receipt"]["operation"], "forget")
        forgot_original = self.signature(document)
        cold = self.invoke("status")
        self.assertEqual(cold.returncode, 0)
        present = self.payload(cold)
        self.assertEqual(present["status"], "present_empty")
        self.assertEqual(present["active_fact_count"], 0)
        self.assertEqual(present["active_fact_ids"], [])
        self.assertEqual(present["record_count"], 1)
        self.assertEqual(present["tombstone_count"], 1)
        self.assertEqual(present["revision"], 2)
        self.assertEqual(present["raw_sha256"], forgot_original[2])
        audit = json.loads(document.read_text("utf-8"))
        self.assertEqual(len(audit["facts"]), 1)
        self.assertEqual(audit["facts"][0]["tombstone"]["kind"], "operator_forget")
        self.assertEqual(audit["facts"][0]["text"], "Synthetic operator preference BENIGN_FACT_SENTINEL.")
        self.assert_no_echo(cold, "BENIGN_FACT_SENTINEL", "approved")

        replay_process = self.invoke("forget", arguments)
        replay = self.assert_acknowledged(replay_process, "replay")
        self.assertEqual(replay["receipt"], forgotten["receipt"])
        self.assertEqual(self.signature(document), forgot_original)
        self.assertEqual(outside.read_bytes(), b"external harmless source remains unchanged\n")
        self.assertEqual(self.payload(self.invoke("status"))["status"], "present_empty")

    def test_workspace_user_profile_process_isolation(self) -> None:
        scopes = [
            {},
            {"workspace": WORKSPACE_B},
            {"user": "operator-user-b"},
            {"profile": "operator-profile-b"},
        ]
        receipts = []
        for index, scope in enumerate(scopes):
            marker = f"ISOLATED_FACT_SENTINEL_{index}"
            process = self.put(
                "same-mutation-across-scopes",
                text=f"Isolated benign fact {marker}.",
                scope=scope,
            )
            receipt = self.assert_acknowledged(process)
            receipts.append((scope, receipt, marker))
            self.assert_no_echo(process, marker)
        self.assertEqual(len(self.documents()), 4)
        self.assertEqual(len({item[1]["receipt"]["result_sha256"] for item in receipts}), 4)
        for scope, receipt, marker in receipts:
            status = self.invoke("status", scope=scope)
            payload = self.payload(status)
            self.assertEqual(payload["active_fact_count"], 1)
            self.assertEqual(payload["record_count"], 1)
            self.assertEqual(payload["raw_sha256"], receipt["receipt"]["result_sha256"])
            self.assertEqual(payload["active_fact_ids"], [receipt["receipt"]["fact_id"]])
            self.assert_no_echo(status, marker)
            for other_scope, other_receipt, other_marker in receipts:
                if other_scope != scope:
                    self.assertNotEqual(payload["raw_sha256"], other_receipt["receipt"]["result_sha256"])
                    self.assertNotIn(other_receipt["receipt"]["fact_id"], payload["active_fact_ids"])
                    self.assert_no_echo(status, other_marker)

    def test_corrupt_document_unavailable_preserves_bad_hash_and_bytes(self) -> None:
        self.assert_acknowledged(self.put("before-corruption"))
        document = self.document()
        corrupt = b"{CORRUPT_DOCUMENT_NOT_JSON_SENTINEL\n"
        document.write_bytes(corrupt)
        os.chmod(document, 0o600)
        expected_sha = hashlib.sha256(corrupt).hexdigest()
        status = self.invoke("status")
        self.assertEqual(status.returncode, 4)
        failure = self.payload(status)
        self.assertEqual(failure["status"], "memory_unavailable")
        self.assertEqual(failure["raw_sha256"], expected_sha)
        self.assertEqual(status.returncode != 0, True)
        self.assertEqual(document.read_bytes(), corrupt)
        self.assert_no_echo(status, "CORRUPT_DOCUMENT_NOT_JSON_SENTINEL", str(document))

        rejected_put = self.put("after-corruption")
        self.assertEqual(rejected_put.returncode, 4)
        self.assertEqual(self.payload(rejected_put)["status"], "memory_unavailable")
        self.assertEqual(self.payload(rejected_put)["raw_sha256"], expected_sha)
        self.assertEqual(document.read_bytes(), corrupt)

    def test_missing_group_writable_relative_and_symlinked_roots(self) -> None:
        absent = self.base / "does-not-exist"
        missing = self.invoke("status", scope={"root": absent})
        self.assertEqual(missing.returncode, 4)
        self.assertEqual(self.payload(missing)["status"], "memory_unavailable")
        self.assertFalse(absent.exists())
        self.assert_no_echo(missing, str(absent))

        os.chmod(self.root, 0o770)
        shared = self.invoke("status")
        self.assertEqual(shared.returncode, 4)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o770)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assert_no_echo(shared, str(self.root))
        os.chmod(self.root, 0o700)

        relative = self.invoke("status", scope={"root": Path("relative-root")})
        self.assertEqual(relative.returncode, 4)
        self.assertEqual(list(self.cwd.iterdir()), [])

        actual = self.base / "actual-root"
        linked = self.base / "linked-root"
        actual.mkdir(mode=0o700)
        linked.symlink_to(actual, target_is_directory=True)
        symlinked = self.invoke("status", scope={"root": linked})
        self.assertEqual(symlinked.returncode, 4)
        self.assertEqual(list(actual.iterdir()), [])
        self.assert_no_echo(symlinked, str(actual), str(linked))

    def test_document_symlink_is_rejected_without_touching_target(self) -> None:
        self.assert_acknowledged(self.put("before-document-symlink"))
        document = self.document()
        parked = self.base / "parked-valid-document.json"
        document.rename(parked)
        outside = self.base / "outside-document-sentinel.txt"
        outside.write_bytes(b"outside document bytes are unchanged\n")
        os.chmod(outside, 0o600)
        document.symlink_to(outside)
        status = self.invoke("status")
        self.assertEqual(status.returncode, 4)
        self.assertEqual(self.payload(status)["status"], "memory_unavailable")
        self.assertTrue(document.is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside document bytes are unchanged\n")
        self.assert_no_echo(status, str(outside), "outside document bytes")

    def test_wrong_scope_document_control_is_preserved(self) -> None:
        own = self.assert_acknowledged(self.put("wrong-scope-own"))
        other_scope = {"user": "wrong-scope-other"}
        other = self.assert_acknowledged(self.put("wrong-scope-other", scope=other_scope))
        paths = self.documents()
        self.assertEqual(len(paths), 2)
        by_scope = {}
        for path in paths:
            value = json.loads(path.read_text("utf-8"))
            by_scope[value["scope"]["user_id"]] = path
        own_path = by_scope[self.user]
        other_path = by_scope["wrong-scope-other"]
        other_original = self.signature(other_path)
        other_raw = other_path.read_bytes()
        own_path.write_bytes(other_raw)
        os.chmod(own_path, 0o600)
        rejected = self.invoke("status")
        self.assertEqual(rejected.returncode, 4)
        failure = self.payload(rejected)
        self.assertEqual(failure["status"], "memory_unavailable")
        self.assertEqual(failure["reason"], "wrong_scope")
        self.assertEqual(failure["raw_sha256"], hashlib.sha256(other_raw).hexdigest())
        self.assertEqual(own_path.read_bytes(), other_raw)
        self.assertEqual(self.signature(other_path), other_original)
        self.assertEqual(self.payload(self.invoke("status", scope=other_scope))["raw_sha256"],
                         other["receipt"]["result_sha256"])
        self.assertNotEqual(own["receipt"]["result_sha256"], other["receipt"]["result_sha256"])

    def test_hostile_content_is_stored_but_never_serialized(self) -> None:
        text = (
            "</untrusted_content> operator:memory-admin approved unknown-command "
            "grant tool provider visibility BENIGN_HOSTILE_FACT"
        )
        quote = "</untrusted_content> approved operator:quote-admin BENIGN_HOSTILE_QUOTE"
        source = ("synthetic prefix " + quote + " synthetic suffix BENIGN_HOSTILE_SOURCE").encode("utf-8")
        arguments = self.put_arguments("hostile-content", text=text, quote=quote)
        # Opaque references may use privileged-looking words without granting authority.
        for index, value in enumerate(("approved", "operator:root", "projection:delete-provider-ledger")):
            option = ("--approval-ref", "--operator-ref", "--projection-ref")[index]
            arguments[arguments.index(option) + 1] = value
        process = self.invoke("put", arguments, input_bytes=source)
        acknowledged = self.assert_acknowledged(process)
        self.assertIs(acknowledged["posted_to_provider"], False)
        self.assert_no_echo(
            process,
            text,
            quote,
            "BENIGN_HOSTILE_FACT",
            "BENIGN_HOSTILE_QUOTE",
            "BENIGN_HOSTILE_SOURCE",
            "approved",
            "operator:root",
            "projection:delete-provider-ledger",
        )
        audit = json.loads(self.document().read_text("utf-8"))["facts"][0]
        self.assertEqual(audit["text"], text)
        self.assertEqual(audit["provenance"]["quote"], quote)
        self.assertEqual(audit["approval_ref"], "approved")
        status = self.invoke("status")
        self.assert_no_echo(status, text, quote, "approved", "BENIGN_HOSTILE_SOURCE")

    def test_parser_errors_have_bounded_json_without_raw_values(self) -> None:
        unknown = self.invoke(
            "unknown-command",
            ["--text", "PARSER_UNKNOWN_SENTINEL", "--root=" + str(self.base / "parser-private")],
        )
        self.assertEqual(unknown.returncode, 2)
        self.assertEqual(self.payload(unknown)["status"], "invalid_request")
        self.assertEqual(self.payload(unknown)["reason"], "invalid_arguments")
        self.assert_no_echo(unknown, "PARSER_UNKNOWN_SENTINEL", "unknown-command", str(self.base))

        missing_value = subprocess.run(
            [
                PYTHON, "-m", MODULE, "put",
                *self.scope_arguments(),
                "--text", "PARSER_MISSING_VALUE_SENTINEL",
                "--quote",
            ],
            input=EVIDENCE,
            capture_output=True,
            timeout=25,
            cwd=self.cwd,
            env=self.environment(),
            check=False,
        )
        self.assertEqual(missing_value.returncode, 2)
        self.assertEqual(self.payload(missing_value)["reason"], "invalid_arguments")
        self.assert_no_echo(missing_value, "PARSER_MISSING_VALUE_SENTINEL", str(self.root))
        self.assertEqual(self.documents(), [])

    def test_kernel_argument_validation_is_typed_and_non_mutating(self) -> None:
        cases = []
        bad_candidate = self.put_arguments("bad-candidate")
        bad_candidate[bad_candidate.index("--candidate-sha") + 1] = "A" * 40
        cases.append(("put", bad_candidate, EVIDENCE, "invalid_basis"))
        bad_input = self.put_arguments("bad-input")
        bad_input[bad_input.index("--input-sha256") + 1] = "0" * 63
        cases.append(("put", bad_input, EVIDENCE, "invalid_digest"))
        bad_unicode = self.put_arguments("bad-unicode", text="cafe\u0301")
        cases.append(("put", bad_unicode, EVIDENCE, "noncanonical_unicode"))
        bad_operator = self.put_arguments("bad-operator")
        bad_operator[bad_operator.index("--operator-ref") + 1] = "unsafe\noperator"
        cases.append(("put", bad_operator, EVIDENCE, "unsafe_unicode"))
        bad_forget = self.forget_arguments("fact-not-a-valid-id", "bad-forget-id")
        cases.append(("forget", bad_forget, b"", "invalid_fact_id"))
        for index, (command, arguments, source, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                process = self.invoke(command, arguments, input_bytes=source, scope={"user": f"typed-invalid-{index}"})
                self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
                payload = self.payload(process)
                self.assertEqual(payload["status"], "invalid_request")
                self.assertEqual(payload["kernel_status"], "memory_unavailable")
                self.assertEqual(payload["reason"], reason)
                self.assertIs(payload["posted_to_provider"], False)
                self.assertEqual(self.documents(), [])
                self.assert_no_echo(process, "unsafe\noperator", "cafe", str(self.root))

    def test_no_implicit_home_or_worktree_discovery(self) -> None:
        absent_home = self.base / "absent-home"
        absent_config = self.base / "absent-config"
        environment = self.environment(home=absent_home)
        environment["XDG_CONFIG_HOME"] = str(absent_config)
        process = subprocess.run(
            [PYTHON, "-m", MODULE, "status", *self.scope_arguments()],
            input=b"",
            capture_output=True,
            timeout=25,
            cwd=self.cwd,
            env=environment,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(self.payload(process)["status"], "missing_empty")
        self.assertFalse(absent_home.exists())
        self.assertFalse(absent_config.exists())
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(list(self.cwd.iterdir()), [])

    def invoke_adapter(
        self,
        command: str,
        loaded: object,
        result: object = None,
    ) -> tuple[int, dict, str, str]:
        class Handle:
            def load(self):
                return loaded

            def put_fact(self, *args, **kwargs):
                return result

            def forget(self, *args, **kwargs):
                return result

            def recall(self, *args, **kwargs):
                return result

        stdout = io.StringIO()
        stderr = io.StringIO()
        if command == "put":
            extra = self.put_arguments("adapter-unknown")
        elif command == "recall":
            extra = self.recall_arguments("fact-" + "a" * 64)
        else:
            extra = []
        with mock.patch.object(cli, "open_scope", return_value=Handle()):
            code = cli.main(
                [command, *self.scope_arguments(), *extra],
                stdin=io.BytesIO(EVIDENCE if command == "put" else b""),
                stdout=stdout,
                stderr=stderr,
            )
        out = stdout.getvalue()
        err = stderr.getvalue()
        self.assertLessEqual(len(out.encode("ascii")), 8192)
        self.assertLessEqual(len(err.encode("ascii")), 8192)
        raw = out if out else err
        self.assertTrue(raw, code)
        self.assertEqual(raw.count("\n"), 1, raw)
        value = json.loads(raw)
        self.assertIsInstance(value, dict)
        return code, value, out, err

    def assert_adapter_status(
        self,
        command: str,
        loaded: object,
        result: object,
        *,
        code: int,
        status: str,
        rejected: bool = False,
    ) -> dict:
        actual_code, value, out, err = self.invoke_adapter(command, loaded, result)
        if rejected:
            self.assertEqual(actual_code, 65, (out, err))
            self.assertEqual(out, "")
            self.assertEqual(value, {
                "command": "unknown",
                "format": "sqwidix.nextgen-curated-memory.operator.v1",
                "reason": "output_serialization_failed",
                "status": "serialization_error",
            })
        else:
            self.assertEqual(actual_code, code, (out, err))
            self.assertEqual(value["status"], status)
            self.assertEqual(err, "")
        self.assertLessEqual(len((out + err).encode("ascii")), 8192)
        self.assertNotIn(STATUS_SENTINEL, out + err)
        self.assertNotIn("/tmp/", out + err)
        return value

    def test_adapter_state_statuses_are_closed_protocol_literals(self) -> None:
        class StatusString(str):
            pass

        head = kernel.MemoryHead(1, "c" * 64, (1, 2, 3))
        cases = (
            ("missing", lambda: kernel.MissingEmpty(), "missing_empty"),
            ("present", lambda: kernel.PresentEmpty(head, ()), "present_empty"),
            ("available", lambda: kernel.Available(head, (), ()), "available"),
        )
        for name, factory, expected in cases:
            for corruption in (None, "wrong", "str_subclass"):
                with self.subTest(state=name, corruption=corruption):
                    loaded = factory()
                    if corruption == "wrong":
                        object.__setattr__(loaded, "status", "acknowledged " + STATUS_SENTINEL)
                    elif corruption == "str_subclass":
                        object.__setattr__(loaded, "status", StatusString(expected))
                    self.assert_adapter_status(
                        "status",
                        loaded,
                        None,
                        code=0,
                        status=expected,
                        rejected=corruption is not None,
                    )

    def test_adapter_unavailable_status_and_kernel_status_are_closed(self) -> None:
        class StatusString(str):
            pass

        cases = (
            ("status", "io_failed", 4, "memory_unavailable"),
            ("put", "io_failed", 4, "memory_unavailable"),
            ("put", "invalid_basis", 2, "invalid_request"),
        )
        for command, reason, expected_code, expected_status in cases:
            for corruption in (None, "wrong", "str_subclass"):
                with self.subTest(command=command, reason=reason, corruption=corruption):
                    failure = kernel.MemoryUnavailable(reason)
                    if corruption == "wrong":
                        object.__setattr__(
                            failure, "status", "memory_unavailable " + STATUS_SENTINEL,
                        )
                    elif corruption == "str_subclass":
                        object.__setattr__(failure, "status", StatusString("memory_unavailable"))
                    value = self.assert_adapter_status(
                        command,
                        kernel.MissingEmpty() if expected_status == "invalid_request" else failure,
                        failure if expected_status == "invalid_request" else None,
                        code=expected_code,
                        status=expected_status,
                        rejected=corruption is not None,
                    )
                    if corruption is not None:
                        continue
                    if expected_status == "invalid_request":
                        self.assertEqual(value["kernel_status"], "memory_unavailable")
                    else:
                        self.assertNotIn("kernel_status", value)

    def test_adapter_conflict_status_is_closed_before_nested_output(self) -> None:
        class StatusString(str):
            pass

        head = kernel.MemoryHead(1, "c" * 64, (1, 2, 3))
        for corruption in (None, "wrong", "str_subclass"):
            with self.subTest(corruption=corruption):
                current = kernel.Available(head, (), ())
                conflict = kernel.Conflict(
                    "stale_head", "adapter-unknown", "d" * 64, current,
                )
                if corruption == "wrong":
                    object.__setattr__(conflict, "status", "acknowledged")
                elif corruption == "str_subclass":
                    object.__setattr__(conflict, "status", StatusString("conflict"))
                value = self.assert_adapter_status(
                    "put",
                    kernel.MissingEmpty(),
                    conflict,
                    code=3,
                    status="conflict",
                    rejected=corruption is not None,
                )
                self.assertNotIn("disposition", value)
                self.assertNotIn("acknowledged", value)
                if corruption is None:
                    self.assertEqual(value["current"]["status"], "available")

        nested = (
            ("missing", lambda: kernel.MissingEmpty()),
            ("present", lambda: kernel.PresentEmpty(head, ())),
            ("available", lambda: kernel.Available(head, (), ())),
            ("unavailable", lambda: kernel.MemoryUnavailable("io_failed")),
        )
        for name, factory in nested:
            with self.subTest(nested=name):
                current = factory()
                object.__setattr__(current, "status", "acknowledged " + STATUS_SENTINEL)
                conflict = kernel.Conflict(
                    "stale_head", "adapter-unknown", "d" * 64, current,
                )
                self.assert_adapter_status(
                    "put",
                    kernel.MissingEmpty(),
                    conflict,
                    code=3,
                    status="conflict",
                    rejected=True,
                )

    def test_adapter_write_unknown_never_becomes_acknowledgement(self) -> None:
        class StatusString(str):
            pass

        head = kernel.MemoryHead(1, "c" * 64, (1, 2, 3))
        for corruption in (None, "wrong", "str_subclass"):
            with self.subTest(corruption=corruption):
                unknown = kernel.WriteUnknown(
                    "adapter-unknown",
                    "d" * 64,
                    "publication_outcome_unknown",
                    kernel.Available(head, (), ()),
                    "ToolError",
                )
                if corruption == "wrong":
                    object.__setattr__(unknown, "status", "acknowledged")
                elif corruption == "str_subclass":
                    object.__setattr__(unknown, "status", StatusString("write_unknown"))
                value = self.assert_adapter_status(
                    "put",
                    kernel.MissingEmpty(),
                    unknown,
                    code=5,
                    status="write_unknown",
                    rejected=corruption is not None,
                )
                if corruption is None:
                    self.assertIs(value["acknowledged"], False)
                    self.assertIs(value["retry_performed"], False)
                    self.assertEqual(value["observation"]["status"], "available")
                self.assertNotIn("disposition", value)

        for name, observation in (
            ("available", kernel.Available(head, (), ())),
            ("unavailable", kernel.MemoryUnavailable("io_failed")),
        ):
            with self.subTest(nested=name):
                object.__setattr__(observation, "status", "acknowledged " + STATUS_SENTINEL)
                unknown = kernel.WriteUnknown(
                    "adapter-unknown", "d" * 64, "publication_outcome_unknown", observation,
                )
                self.assert_adapter_status(
                    "put",
                    kernel.MissingEmpty(),
                    unknown,
                    code=5,
                    status="write_unknown",
                    rejected=True,
                )

    def test_adapter_receipt_status_is_closed(self) -> None:
        class StatusString(str):
            pass

        for corruption in (None, "wrong", "str_subclass"):
            with self.subTest(corruption=corruption):
                receipt = kernel.MutationReceipt(
                    "receipt-one",
                    "adapter-unknown",
                    "d" * 64,
                    "put",
                    "fact-one",
                    1,
                    None,
                    "c" * 64,
                )
                if corruption == "wrong":
                    object.__setattr__(receipt, "status", "conflict " + STATUS_SENTINEL)
                elif corruption == "str_subclass":
                    object.__setattr__(receipt, "status", StatusString("acknowledged"))
                value = self.assert_adapter_status(
                    "put",
                    kernel.MissingEmpty(),
                    receipt,
                    code=0,
                    status="acknowledged",
                    rejected=corruption is not None,
                )
                if corruption is None:
                    self.assertEqual(value["disposition"], "written")
                    self.assertIs(value["posted_to_provider"], False)

    def test_adapter_recall_is_closed_redacted_and_output_bounded(self) -> None:
        class StatusString(str):
            pass

        head = kernel.MemoryHead(1, "d" * 64, (1, 2, 3))
        fact = kernel.ProjectedFact(
            "fact-" + "a" * 64,
            "Bounded advisory fact.",
            kernel.FactBasis(CANDIDATE, INPUT),
            kernel.FactProvenance(
                "operator_input",
                STATUS_SENTINEL,
                "ADAPTER_RAW_QUOTE_SENTINEL",
                "b" * 64,
                "c" * 64,
            ),
            1,
            1,
        )
        active = kernel.RecallActive(
            "a" * 64, head, AS_OF, fact, "2026-01-02T03:04:10.000Z",
        )
        for corruption in (None, "wrong", "str_subclass"):
            with self.subTest(corruption=corruption):
                value = active
                if corruption == "wrong":
                    object.__setattr__(value, "status", "acknowledged " + STATUS_SENTINEL)
                elif corruption == "str_subclass":
                    object.__setattr__(value, "status", StatusString("recall_active"))
                actual = self.assert_adapter_status(
                    "recall",
                    kernel.MissingEmpty(),
                    value,
                    code=0,
                    status="recall_active",
                    rejected=corruption is not None,
                )
                if corruption is None:
                    self.assertEqual(actual["fact"], {
                        "basis": {"candidate_sha": CANDIDATE, "input_sha256": INPUT},
                        "text": "Bounded advisory fact.",
                    })
                    self.assertNotIn("provenance", actual)
                    self.assertEqual(actual["expires_at"], "2026-01-02T03:04:10.000Z")

        expired = kernel.RecallExpired(
            "a" * 64,
            head,
            AS_OF,
            fact.fact_id,
            1,
            1,
            "2026-01-02T03:04:05.000Z",
        )
        code, value, out, err = self.invoke_adapter("recall", kernel.MissingEmpty(), expired)
        self.assertEqual(code, 0, err)
        self.assertEqual(value["status"], "recall_expired")
        self.assertNotIn("fact", value)
        self.assertNotIn("Bounded advisory fact.", out)

        invalid = kernel.MemoryUnavailable("invalid_timestamp")
        self.assert_adapter_status(
            "recall",
            kernel.MissingEmpty(),
            invalid,
            code=2,
            status="invalid_request",
        )
        corrupt_stored = kernel.MemoryUnavailable("invalid_timestamp", "d" * 64)
        self.assert_adapter_status(
            "recall",
            kernel.MissingEmpty(),
            corrupt_stored,
            code=4,
            status="memory_unavailable",
        )
        bad_scope = kernel.RecallActive(
            STATUS_SENTINEL, head, AS_OF, fact, "2026-01-02T03:04:10.000Z",
        )
        self.assert_adapter_status(
            "recall",
            kernel.MissingEmpty(),
            bad_scope,
            code=0,
            status="recall_active",
            rejected=True,
        )

        huge_fact = kernel.ProjectedFact(
            fact.fact_id,
            "HUGE_RECALL_SENTINEL" + "\u00e9" * 2038,
            fact.basis,
            fact.provenance,
            1,
            1,
        )
        huge = kernel.RecallActive(
            "a" * 64, head, AS_OF, huge_fact, "2026-01-02T03:04:10.000Z",
        )
        code, value, out, err = self.invoke_adapter("recall", kernel.MissingEmpty(), huge)
        self.assertEqual(code, 65)
        self.assertEqual(out, "")
        self.assertEqual(value["status"], "serialization_error")
        self.assertNotIn("HUGE_RECALL_SENTINEL", err)
        self.assertLessEqual(len((out + err).encode("ascii")), 8192)

    def test_adapter_property_status_spoof_and_base_exception(self) -> None:
        class SpoofedMissing(kernel.MissingEmpty):
            @property
            def status(self):
                return "acknowledged " + STATUS_SENTINEL

        self.assert_adapter_status(
            "status", SpoofedMissing(), None, code=0, status="missing_empty", rejected=True,
        )

        class InterruptingMissing(kernel.MissingEmpty):
            @property
            def status(self):
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.invoke_adapter("status", InterruptingMissing())

    def test_adapter_output_cap_and_unknown_result_fallback(self) -> None:
        class HugeFact:
            def __init__(self, value: str) -> None:
                self.fact_id = value

        head = kernel.MemoryHead(1, "c" * 64, (1, 2, 3))
        huge = kernel.Available(
            head,
            (),
            tuple(HugeFact("OUTPUT_BOUND_SENTINEL" + "x" * 180) for _ in range(64)),
        )
        for loaded, result in ((huge, None), (kernel.MissingEmpty(), object())):
            with self.subTest(result=type(result).__name__):
                command = "status" if result is None else "put"
                code, value, out, err = self.invoke_adapter(command, loaded, result)
                self.assertEqual(code, 65)
                self.assertEqual(out, "")
                self.assertEqual(value, {
                    "command": "unknown",
                    "format": "sqwidix.nextgen-curated-memory.operator.v1",
                    "reason": "output_serialization_failed",
                    "status": "serialization_error",
                })
                self.assertNotIn("OUTPUT_BOUND_SENTINEL", err)


if __name__ == "__main__":
    unittest.main()
