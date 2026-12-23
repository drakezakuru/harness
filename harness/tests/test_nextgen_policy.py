"""Safety tests for the explicit NextGen root/grant boundary."""
import dataclasses
import hashlib
import json
import os
import subprocess
import threading
import unittest
from unittest import mock
from pathlib import Path
from tempfile import TemporaryDirectory

from sqwidix.nextgen_policy import (FIXTURE_MARKER, FIXTURE_MODE, NextGenPolicy,
    PinnedStateDirectory, PolicyError, bind_fixture_root, inspect_git_root,
    load_fixture_config, prebind_root, safe_rooted_path)
from sqwidix.nextgen_work import (AttemptBudget, OwnerGrant, RetryPolicy,
    StopSemantics, WorkIntent, canonical_json, digest_json)


class Fixture:
    """An entirely temporary Git fixture; never a production worktree."""
    def __init__(self, test, path=None, prefix="fixture", program_id="fixture-test"):
        self.temp = TemporaryDirectory(prefix="nextgen-policy-")
        test.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.base = root / "base"
        self.base.mkdir()
        self.git(self.base, "init", "-q", "-b", "main")
        (self.base / "README").write_text("isolated fixture\n")
        self.git(self.base, "add", "README")
        self.git(self.base, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "-q", "-m", "base")
        self.head = self.git(self.base, "rev-parse", "HEAD")
        self.root = root / (prefix + " worktree")
        self.branch = "impl/nextgen-fixture-" + prefix
        self.git(self.base, "worktree", "add", "-q", "-b", self.branch, str(self.root))
        self.program_id = program_id
        self.marker = self.root / FIXTURE_MARKER
        self.marker.write_text(canonical_json({"schema_version": 1, "program_id": self.program_id,
                                               "root": str(self.root), "fixture": True}))
        self.binding = bind_fixture_root(self.root)
        self.grant = OwnerGrant(self.program_id, "fixture-grant", 1,
            "fixture:out-of-band-owner-approval",
            ("fixture.process",), ("deterministic-fixture",), ("docs/**", "fixtures/**"))
        self.policy = NextGenPolicy(self.grant, max_pending_candidates=1)
        self.tasks = []

    @staticmethod
    def git(cwd, *args):
        env = {"PATH": os.environ["PATH"], "HOME": "/dev/null", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        result = subprocess.run(["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=10, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def add(self, task_id="task-one", *, owner="human:one", path="docs/one.txt",
            content="verified fixture result\n", outcomes=(), operation="replace",
            seconds=5, steps=3, cycles=3, max_attempts=2, priority=0):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        command = {"target": path, "content": content, "outcomes": list(outcomes), "op": operation}
        intent = WorkIntent(program_id=self.program_id, task_id=task_id, stable_task_key=task_id,
            title="Deterministic fixture", source_ref="fixture:typed-input", parent_id=None, parent_attempt_id=None,
            owner_id=owner, branch=self.branch, worktree=".", parent_base_sha=self.head,
            grant=self.grant, owned_paths=(path,), session_id="fixture-session",
            selected_action="fixture.process", selected_input_json=canonical_json(command),
            stop=StopSemantics(), budget=AttemptBudget(seconds=seconds, steps=steps, cycles=cycles),
            retry=RetryPolicy(max_attempts=max_attempts, backoff_seconds=0.02), tools=("deterministic-fixture",),
            evidence_paths=(path,), accepted_intent=True, fixture=True, priority=priority)
        self.tasks.append(intent)
        return intent

    def save(self):
        (self.root / "fixtures").mkdir(exist_ok=True)
        path = (self.root / "fixtures" / "config.json").resolve()
        path.write_text(canonical_json({"schema_version": 1, "mode": FIXTURE_MODE,
            "fixture": True, "program_id": self.program_id, "grant": self.grant.to_dict(),
            "tasks": [task.to_dict() for task in self.tasks]}))
        self.binding = bind_fixture_root(self.root)
        path.chmod(0o600)
        return path, load_fixture_config(path, self.binding)


class RootPolicyTest(unittest.TestCase):
    def test_fixture_binding_paths_and_config(self):
        fixture = Fixture(self)
        fixture.add()
        path, config = fixture.save()
        self.assertEqual(config.binding.root, str(fixture.root))
        self.assertEqual(config.tasks[0].grant, config.policy.grant)
        with self.assertRaisesRegex(PolicyError, "root:must_be_canonical"):
            inspect_git_root(str(fixture.root) + "/.")
        (fixture.root / "out").symlink_to("/tmp")
        with self.assertRaisesRegex(PolicyError, "path:symlink_or_owner"):
            safe_rooted_path(fixture.binding, "out/file")
        (fixture.root / "link").symlink_to(path)
        with self.assertRaisesRegex(PolicyError, "fixture:config_outside_root|path:symlink"):
            load_fixture_config(fixture.root / "link", fixture.binding)

    def test_no_root_flag_is_authority_and_marker_is_fenced(self):
        fixture = Fixture(self, prefix="other")
        fixture.add()
        path, _ = fixture.save()
        raw = {"schema_version": 1, "mode": FIXTURE_MODE, "fixture": True,
               "program_id": fixture.program_id, "grant": fixture.grant.to_dict(),
               "tasks": [dataclasses.asdict(task) for task in fixture.tasks]}
        raw["tasks"][0]["owner_id"] = "agent:unknown"
        path.write_text(json.dumps(raw))
        with self.assertRaisesRegex(PolicyError, "fixture:task_owner"):
            load_fixture_config(path, fixture.binding)
        fixture.marker.write_text("{}")
        with self.assertRaisesRegex(PolicyError, "marker:record"):
            bind_fixture_root(fixture.root)

    def test_foreign_or_shared_root_is_not_a_fixture_grant(self):
        fixture = Fixture(self, prefix="branch-check")
        binding = fixture.binding
        fixture.git(fixture.root, "checkout", "-q", "-b", "implementation/not-fixture")
        with self.assertRaisesRegex(PolicyError, "root:branch_not_dedicated"):
            bind_fixture_root(fixture.root)
        (fixture.base / ".nextgen-prebound-root.json").write_text(json.dumps({"schema_version": 1,
            "program_id": "not-authorized", "root": str(fixture.base), "fixture": False}))
        with self.assertRaisesRegex(PolicyError, "root:branch_not_dedicated"):
            prebind_root(fixture.base, program_id="not-authorized", branch="main")

    def test_non_fixture_config_and_disallowed_action_fail_closed(self):
        fixture = Fixture(self)
        fixture.add()
        path, config = fixture.save()
        raw = json.loads(path.read_text())
        raw["tasks"][0]["accepted_intent"] = False
        raw["tasks"][0]["selected_action"] = "implement.try(tool_call)"
        path.write_text(json.dumps(raw))
        with self.assertRaisesRegex(PolicyError, "intent:owner_acceptance_required|unknown_action"):
            load_fixture_config(path, fixture.binding)
        self.assertFalse(config.policy.admits_candidate(1))
        self.assertTrue(config.policy.admits_candidate(0))


class PinnedRootLifecycleTest(unittest.TestCase):
    @staticmethod
    def descriptor_targets():
        targets = []
        for entry in os.listdir("/proc/self/fd"):
            try:
                targets.append(os.readlink(os.path.join("/proc/self/fd", entry)))
            except FileNotFoundError:
                # Enumerating /proc/self/fd itself briefly opens a descriptor.
                # A persistently leaked constructor descriptor remains readable.
                pass
        return sorted(targets)

    def test_close_returns_every_owned_descriptor(self):
        from sqwidix.nextgen_store import NextGenStore
        with TemporaryDirectory(prefix="nextgen-rootfd-", dir="/tmp") as directory:
            base = Path(directory).resolve()
            baseline = self.descriptor_targets()
            for _ in range(3):
                parent = NextGenStore(base / "state")
                child = parent.program()
                self.addCleanup(parent.close)
                parent.close()
                self.assertTrue(parent._closed)
                self.assertTrue(child._closed)
                self.assertEqual(self.descriptor_targets(), baseline)

            # A database opened before its subsequent ownership/mode check
            # fails must also be closed, not just its ancestor directories.
            invalid = base / "invalid"
            invalid.mkdir(mode=0o700)
            (invalid / "state.sqlite3").write_bytes(b"")
            (invalid / "state.sqlite3").chmod(0o644)
            with self.assertRaises(PolicyError) as failure:
                PinnedStateDirectory(invalid)
            self.assertEqual(str(failure.exception), "state:private_file_required")
            self.assertEqual(self.descriptor_targets(), baseline)

            shared = base / "shared"
            shared.mkdir(mode=0o700)
            shared.chmod(0o777)
            with self.assertRaisesRegex(PolicyError, "state:shared_directory"):
                PinnedStateDirectory(shared / "state")
            self.assertEqual(self.descriptor_targets(), baseline)
            with self.assertRaisesRegex(PolicyError, "state:root_cannot_be_filesystem_root"):
                PinnedStateDirectory("/")
            self.assertEqual(self.descriptor_targets(), baseline)

            # An opened child belongs to _open_directory until it returns. A
            # failed identity inspection must not rely on _nodes for cleanup.
            ancestor = base / "inspection-ancestor"
            ancestor.mkdir(mode=0o700)
            actual_fstat = os.fstat

            def fail_child_inspection(fd):
                if os.readlink(f"/proc/self/fd/{fd}") != "/":
                    raise OSError("injected directory inspection failure")
                return actual_fstat(fd)

            with mock.patch("sqwidix.nextgen_policy.os.fstat", new=fail_child_inspection):
                with self.assertRaisesRegex(OSError, "injected directory inspection failure"):
                    PinnedStateDirectory(ancestor / "state")
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_initial_database_creation_collision_is_typed_and_retryable(self):
        from sqwidix.nextgen_program_store import ProgramStoreError
        from sqwidix.nextgen_store import NextGenStore
        with TemporaryDirectory(prefix="nextgen-create-race-", dir="/tmp") as directory:
            parents = [NextGenStore(Path(directory).resolve() / "state")
                       for _ in range(2)]
            for parent in parents:
                self.addCleanup(parent.close)
            ready = threading.Barrier(2)
            actual_open = os.open
            results = [None, None]

            def scheduled_open(name, flags, *args, **kwargs):
                creating = isinstance(name, str) and name == "state.sqlite3" and flags & os.O_CREAT
                if creating:
                    # Both constructors must observe the pre-creation missing
                    # file before either real O_EXCL operation is allowed.
                    ready.wait(5)
                return actual_open(name, flags, *args, **kwargs)

            def construct(index):
                try:
                    results[index] = (parents[index].program(), None)
                except BaseException as exc:
                    results[index] = (None, exc)

            threads = [threading.Thread(target=construct, args=(index,),
                                        name="creation-collision")
                       for index in range(2)]
            with mock.patch("sqwidix.nextgen_policy.os.open", new=scheduled_open):
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            published = [sidecar for sidecar, _ in results if sidecar is not None]
            errors = [error for _, error in results if error is not None]
            self.assertEqual(len(published), 1, results)
            self.assertEqual(len(errors), 1, results)
            self.assertIs(type(errors[0]), ProgramStoreError)
            self.assertEqual(str(errors[0]), "program_store:private_path")
            self.assertIsInstance(errors[0].__cause__, PolicyError)
            self.assertEqual(str(errors[0].__cause__), "state:database_creation_collision")
            failed = next(parent for parent, (_, error) in zip(parents, results) if error)
            self.assertIsNone(getattr(failed, "_program_store", None))
            retried = failed.program()
            self.assertIsNotNone(retried)
            self.assertIs(retried, failed.program())
            self.assertFalse(retried._closed)
            for parent in parents:
                parent.close()

    def test_existing_empty_database_schema_collision_remains_distinct(self):
        from sqwidix.nextgen_program_store import ProgramStoreError
        from sqwidix.nextgen_store import NextGenStore
        with TemporaryDirectory(prefix="nextgen-schema-race-", dir="/tmp") as directory:
            root = Path(directory).resolve() / "state" / "composition"
            root.parent.mkdir(mode=0o700)
            PinnedStateDirectory(root).close()
            parents = [NextGenStore(root.parent) for _ in range(2)]
            for parent in parents:
                self.addCleanup(parent.close)
            from sqwidix.nextgen_program_store import ProgramGenerationStore
            actual_connect = ProgramGenerationStore._connect
            ready = threading.Barrier(2)

            class PausedConnection:
                def __init__(self, connection):
                    self.connection = connection
                def execute(self, sql, *args, **kwargs):
                    result = self.connection.execute(sql, *args, **kwargs)
                    if sql == "PRAGMA user_version":
                        ready.wait(5)
                    return result
                def __getattr__(self, name):
                    return getattr(self.connection, name)

            def scheduled_connect(store):
                connection = actual_connect(store)
                if threading.current_thread().name.startswith("schema-collision"):
                    return PausedConnection(connection)
                return connection

            results = [None, None]
            def construct(index):
                try:
                    results[index] = (parents[index].program(), None)
                except BaseException as exc:
                    results[index] = (None, exc)

            threads = [threading.Thread(target=construct, args=(index,),
                                        name="schema-collision")
                       for index in range(2)]
            with mock.patch.object(ProgramGenerationStore, "_connect", new=scheduled_connect):
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            errors = [error for _, error in results if error is not None]
            self.assertEqual(sum(sidecar is not None for sidecar, _ in results), 1, results)
            self.assertEqual(len(errors), 1, results)
            self.assertEqual(str(errors[0]), "program_store:private_path")
            self.assertNotIsInstance(errors[0].__cause__, PolicyError)
            self.assertNotEqual(str(errors[0].__cause__), "state:database_creation_collision")
            failed = next(parent for parent, (_, error) in zip(parents, results) if error)
            self.assertIsNone(getattr(failed, "_program_store", None))
            self.assertIsNotNone(failed.program())
            for parent in parents:
                parent.close()


if __name__ == "__main__":
    unittest.main()
