"""Safety tests for the explicit NextGen root/grant boundary."""
from contextlib import ExitStack
import dataclasses
import errno
import fcntl
import hashlib
import json
import os
import sqlite3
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

    def test_public_sqlite_journal_unlink_is_not_an_identity_attack(self):
        import time
        from sqwidix.nextgen_program_store import ProgramGenerationStore
        from sqwidix.nextgen_work import AttemptLease
        with ExitStack() as resources:
            directory = resources.enter_context(TemporaryDirectory(
                prefix="nextgen-public-journal-race-"))
            baseline = self.descriptor_targets()
            base = Path(directory).resolve()
            reader = ProgramGenerationStore(base / "state", clock=time.time)
            writer = ProgramGenerationStore(base / "state", clock=time.time,
                                           fence=lambda lease: None)
            resources.callback(reader.close)
            resources.callback(writer.close)
            lease = AttemptLease("journal-task", "journal-attempt", 1,
                                 "journal-run", 1, 1)
            journal_ready = threading.Event()
            writer_done = threading.Event()
            release_commit = threading.Event()
            journal_opened = threading.Event()
            observations = []
            read_results = []
            writer_results = []
            errors = []
            real_open = os.open

            # Only this public writer's connection is scheduled after its
            # real SQLite INSERT. No global provider/connection is replaced.
            original_connect = writer._connect

            def scheduled_public_connection():
                if threading.current_thread() is not writer_thread:
                    return original_connect()
                connection = original_connect()

                class ConnectionSchedule:
                    def execute(self, *args, **kwargs):
                        result = connection.execute(*args, **kwargs)
                        if args and str(args[0]).startswith("INSERT INTO records"):
                            journal_ready.set()
                            if not release_commit.wait(10.0):
                                raise AssertionError("bounded writer schedule timeout")
                        return result

                    def __getattr__(self, name):
                        return getattr(connection, name)

                return ConnectionSchedule()

            def ordinary_public_writer():
                writer._connect = scheduled_public_connection
                try:
                    writer_results.append(writer.append(
                        lease, "claimed", {"case": "ordinary-public-write"}))
                except BaseException as exc:
                    errors.append(("writer", exc))
                finally:
                    writer_done.set()

            def scheduled_open(name, flags, *args, **kwargs):
                fd = real_open(name, flags, *args, **kwargs)
                if (name == "state.sqlite3-journal"
                        and threading.current_thread() is threading.main_thread()):
                    try:
                        before = os.fstat(fd)
                        journal_opened.set()
                        release_commit.set()
                        if not writer_done.wait(10.0):
                            raise AssertionError("bounded reader wait for real commit")
                        after = os.fstat(fd)
                        observations.append((before, after))
                    except BaseException:
                        release_commit.set()
                        raise
                return fd

            def public_reader():
                try:
                    with mock.patch("sqwidix.nextgen_policy.os.open",
                                    new=scheduled_open):
                        read_results.append(reader.records(lease))
                except BaseException as exc:
                    errors.append(("reader", exc))
                finally:
                    release_commit.set()

            writer_thread = threading.Thread(target=ordinary_public_writer,
                                             name="ordinary-public-journal-writer")
            writer_thread.start()
            try:
                self.assertTrue(journal_ready.wait(10.0))
                journal_path = base / "state" / "state.sqlite3-journal"
                self.assertTrue(journal_path.is_file())
                # The main thread is the public reader and joins the writer
                # before final close; the scheduled open releases its commit.
                public_reader()
                writer_thread.join(15.0)
            finally:
                release_commit.set()
                writer_thread.join(5.0)
            self.assertFalse(writer_thread.is_alive())
            if errors:
                self.fail([(kind, type(error).__name__, str(error))
                           for kind, error in errors])
            self.assertTrue(journal_opened.is_set())
            self.assertEqual(len(observations), 1)
            before, after = observations[0]
            self.assertEqual(before.st_nlink, 1)
            self.assertEqual(after.st_nlink, 0)
            self.assertEqual((before.st_dev, before.st_ino),
                             (after.st_dev, after.st_ino))
            self.assertFalse(journal_path.exists())
            self.assertTrue(writer_done.is_set())
            self.assertEqual(len(writer_results), 1)
            self.assertEqual(len(read_results), 1)
            self.assertTrue(writer.records(lease))
            os.fstat(reader._root._fd)
            os.fstat(writer._root._fd)
            reader.close()
            writer.close()
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_sidecar_disappearance_does_not_weaken_identity_checks(self):
        with ExitStack() as resources:
            directory = resources.enter_context(TemporaryDirectory(
                prefix="nextgen-sidecar-identity-"))
            baseline = self.descriptor_targets()
            base = Path(directory).resolve()
            root = PinnedStateDirectory(base / "state")
            resources.callback(root.close)
            sidecar = "state.sqlite3-journal"
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC

            def create_sidecar():
                return os.open(sidecar, flags | os.O_CREAT | os.O_EXCL,
                               0o600, dir_fd=root._fd)

            fd = create_sidecar()
            other = base / "other-link"
            try:
                os.link(base / "state" / sidecar, other)
                with self.assertRaisesRegex(PolicyError,
                                            "state:unsafe_file_identity"):
                    root._check_file(fd, sidecar, sidecar,
                                     allow_unlinked_sidecar=True)
            finally:
                other.unlink()
                os.close(fd)
                os.unlink(sidecar, dir_fd=root._fd)

            fd = create_sidecar()
            try:
                with mock.patch("sqwidix.nextgen_policy.os.getuid",
                                return_value=os.getuid() + 1):
                    with self.assertRaisesRegex(PolicyError,
                                                "state:unsafe_file_identity"):
                        root._check_file(fd, sidecar, sidecar,
                                         allow_unlinked_sidecar=True)
                os.chmod(sidecar, 0o644, dir_fd=root._fd,
                         follow_symlinks=False)
                with self.assertRaisesRegex(PolicyError,
                                            "state:private_file_required"):
                    root._check_file(fd, sidecar, sidecar,
                                     allow_unlinked_sidecar=True)
                os.chmod(sidecar, 0o600, dir_fd=root._fd,
                         follow_symlinks=False)
                os.unlink(sidecar, dir_fd=root._fd)
                info = os.fstat(fd)
                self.assertEqual(info.st_nlink, 0)
                self.assertEqual(root._check_file(fd, sidecar, sidecar,
                                                  allow_unlinked_sidecar=True),
                                 info)
            finally:
                os.close(fd)

            # A vanished original inode does not excuse an existing replacement.
            fd = create_sidecar()
            replacement = None
            try:
                os.unlink(sidecar, dir_fd=root._fd)
                self.assertEqual(os.fstat(fd).st_nlink, 0)
                replacement = create_sidecar()
                self.assertNotEqual(os.fstat(fd).st_ino,
                                    os.fstat(replacement).st_ino)
                with self.assertRaisesRegex(PolicyError, "state:file_replaced"):
                    root._check_file(fd, sidecar, sidecar,
                                     allow_unlinked_sidecar=True)
            finally:
                os.close(fd)
                if replacement is not None:
                    os.close(replacement)
                os.unlink(sidecar, dir_fd=root._fd)

            fd = os.open(sidecar, flags | os.O_CREAT | os.O_EXCL,
                         0o600, dir_fd=root._fd)
            try:
                with self.assertRaisesRegex(PolicyError,
                                            "state:unsafe_file_identity"):
                    root._check_file(root._fd, sidecar, sidecar,
                                     allow_unlinked_sidecar=True)
                os.unlink(sidecar, dir_fd=root._fd)
                os.close(fd)
                fd = None
                os.symlink(base / "outside-victim",
                           base / "state" / sidecar)
                with self.assertRaises(OSError):
                    root._check_sidecars(root._fd)
            finally:
                if fd is not None:
                    os.close(fd)
                os.unlink(sidecar, dir_fd=root._fd)
            os.mkfifo(sidecar, 0o600, dir_fd=root._fd)
            fd = os.open(sidecar, os.O_RDONLY | os.O_NONBLOCK, dir_fd=root._fd)
            # Validate a nonregular, already-open descriptor directly. Opening
            # a FIFO for a path-based reader would wait for a writer itself.
            with self.assertRaisesRegex(PolicyError,
                                        "state:unsafe_file_identity"):
                root._check_file(fd, sidecar, sidecar,
                                 allow_unlinked_sidecar=True)
            root._verify_directory()
            os.close(fd)
            os.unlink(sidecar, dir_fd=root._fd)

            # Main database file identity retains the original sole-link rule
            # even after the same descriptor is accepted for a vanished journal.
            fd = os.open("state.sqlite3", flags, dir_fd=root._fd)
            try:
                self.assertEqual(os.fstat(fd).st_nlink, 1)
                os.unlink("state.sqlite3", dir_fd=root._fd)
                self.assertEqual(os.fstat(fd).st_nlink, 0)
                with self.assertRaisesRegex(PolicyError,
                                            "state:unsafe_file_identity"):
                    root._check_file(fd, "state.sqlite3", "state.sqlite3")
            finally:
                os.close(fd)
                root.close()
            self.assertEqual(self.descriptor_targets(), baseline)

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
            actual_close = os.close

            def fail_child_inspection(fd):
                if os.readlink(f"/proc/self/fd/{fd}") != "/":
                    raise OSError("injected directory inspection failure")
                return actual_fstat(fd)

            with mock.patch("sqwidix.nextgen_policy.os.fstat", new=fail_child_inspection):
                with self.assertRaisesRegex(OSError, "injected directory inspection failure"):
                    PinnedStateDirectory(ancestor / "state")
            self.assertEqual(self.descriptor_targets(), baseline)

            # Two-fault cleanup: primary inspection EIO and cleanup EBADF both
            # before and after actual release. The fallback must inspect this
            # exact fd, close it when still live, and preserve inspection EIO.
            state_path = (ancestor / "state").as_posix()
            for release_before_error in (False, True):
                with self.subTest(release_before_error=release_before_error):
                    inspected = []
                    close_injected = []

                    def child_eio_once(fd):
                        target = os.readlink(f"/proc/self/fd/{fd}")
                        if target == state_path and not inspected:
                            inspected.append(fd)
                            raise OSError(errno.EIO, "injected child inspection EIO")
                        return actual_fstat(fd)

                    def live_ebadf_once(fd):
                        if inspected and fd == inspected[0] and not close_injected:
                            close_injected.append(fd)
                            actual_fstat(fd)
                            fcntl.fcntl(fd, fcntl.F_GETFD)
                            if release_before_error:
                                actual_close(fd)
                            raise OSError(errno.EBADF, "reported cleanup close EBADF")
                        return actual_close(fd)

                    with mock.patch("sqwidix.nextgen_policy.os.fstat", new=child_eio_once), \
                            mock.patch("sqwidix.nextgen_policy.os.close", new=live_ebadf_once):
                        with self.assertRaisesRegex(OSError, "injected child inspection EIO") as failure:
                            PinnedStateDirectory(ancestor / "state")
                    self.assertEqual(failure.exception.errno, errno.EIO)
                    self.assertNotIn("reported cleanup close EBADF", str(failure.exception))
                    self.assertEqual(len(inspected), 1)
                    self.assertEqual(close_injected, inspected)
                    with self.assertRaises(OSError) as released:
                        os.fstat(inspected[0])
                    self.assertEqual(released.exception.errno, errno.EBADF)
                    self.assertEqual(self.descriptor_targets(), baseline)

    def test_failed_close_retains_live_descriptors_until_retry(self):
        from sqwidix.nextgen_program_store import ProgramGenerationStore
        from sqwidix.nextgen_store import NextGenStore
        import time
        with TemporaryDirectory(prefix="nextgen-close-retry-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            for kind in ("parent", "standalone"):
                with self.subTest(kind=kind):
                    base = Path(directory).resolve() / kind
                    base.mkdir(mode=0o700)
                    if kind == "parent":
                        parent = NextGenStore(base / "state")
                        store = parent.program()
                    else:
                        parent = None
                        store = ProgramGenerationStore(base / "composition", clock=time.time)
                    self.addCleanup(parent.close if parent is not None else store.close)
                    root = store._root
                    descriptors = [root._database, *[fd for _, fd in root._nodes]]
                    real_close = os.close

                    def fail_database_close_once(fd):
                        if fd == root._database:
                            raise OSError("injected descriptor close failure")
                        real_close(fd)

                    with mock.patch("sqwidix.nextgen_policy.os.close", new=fail_database_close_once):
                        with self.assertRaisesRegex(OSError, "injected descriptor close failure"):
                            parent.close() if parent is not None else store.close()
                    self.assertFalse(root._closed)
                    os.fstat(root._database)
                    for _, fd in root._nodes:
                        os.fstat(fd)
                    if parent is not None:
                        self.assertFalse(parent._closed)
                        self.assertIs(parent._program_store, store)
                    else:
                        # Parent failure and failed deferred final release both
                        # stay retryable; zero admissions cannot conceal a live
                        # root behind a logical close marker.
                        self.assertFalse(store._closed)
                        self.assertEqual(store._admission_users, 0)
                    parent.close() if parent is not None else store.close()
                    self.assertTrue(store._closed)
                    self.assertTrue(root._closed)
                    if parent is not None:
                        self.assertTrue(parent._closed)
                        self.assertIsNone(getattr(parent, "_program_store", None))
                    for fd in descriptors:
                        with self.assertRaises(OSError):
                            os.fstat(fd)
                    store.close() if parent is None else parent.close()
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_concurrent_standalone_retry_never_closes_reused_foreign_fd(self):
        import time
        from sqwidix.nextgen_program_store import ProgramGenerationStore
        with TemporaryDirectory(prefix="nextgen-concurrent-close-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            base = Path(directory).resolve()
            store = ProgramGenerationStore(base / "composition", clock=time.time)
            root = store._root
            target = root._database
            descriptors = [target, *[fd for _, fd in root._nodes]]
            original_identity = os.fstat(target)
            real_close = os.close
            real_open = os.open
            real_lock = root._close_lock
            foreign = []
            try:
                injected = []

                def fail_initial_drain(fd):
                    if fd == target and not injected:
                        injected.append(fd)
                        raise OSError(errno.EBADF, "initial standalone drain failure")
                    return real_close(fd)

                with mock.patch("sqwidix.nextgen_policy.os.close", new=fail_initial_drain):
                    with self.assertRaisesRegex(OSError, "initial standalone drain failure"):
                        store.close()
                self.assertTrue(store._close_root_failed)
                self.assertFalse(store._closed)
                self.assertEqual(store._admission_users, 0)
                self.assertEqual(root._database, target)
                os.fstat(target)

                # Observe arrival at the real RLock without changing its
                # acquisition semantics. Both public callers reach the retry;
                # only one can enter the descriptor drain.
                lock_callers = []
                lock_guard = threading.Lock()
                both_callers = threading.Event()

                class ObservedCloseLock:
                    def __enter__(self):
                        owner = threading.get_ident()
                        with lock_guard:
                            if owner not in lock_callers:
                                lock_callers.append(owner)
                                if len(lock_callers) == 2:
                                    both_callers.set()
                        real_lock.acquire()
                        return self

                    def __exit__(self, exc_type, exc, traceback):
                        real_lock.release()

                close_entries = []
                foreign_identity = []
                foreign_path = base / "independent-open"

                def racing_close(fd):
                    if fd != target:
                        return real_close(fd)
                    close_entries.append(threading.get_ident())
                    if len(close_entries) == 1:
                        real_close(fd)
                        # A legitimate independent open reuses the exact raw
                        # number before the competing public call can finish.
                        foreign_fd = real_open(foreign_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
                        foreign.append(foreign_fd)
                        info = os.fstat(foreign_fd)
                        foreign_identity.append((info.st_dev, info.st_ino))
                        # A broken lock must release this wait through timeout;
                        # final assertions still preserve the failure evidence.
                        both_callers.wait(5)
                        return None
                    # If descriptor ownership is broken, this really closes
                    # the foreign replacement; assertions below must catch it.
                    return real_close(fd)

                errors = [None, None]
                start = threading.Barrier(3)

                def closer(index):
                    try:
                        start.wait(5)
                        store.close()
                    except BaseException as exc:
                        errors[index] = exc

                root._close_lock = ObservedCloseLock()
                threads = [threading.Thread(target=closer, args=(index,),
                    name="standalone-close-retry", daemon=True) for index in range(2)]
                with mock.patch("sqwidix.nextgen_policy.os.close", new=racing_close):
                    for thread in threads:
                        thread.start()
                    start.wait(5)
                    for thread in threads:
                        thread.join(10)

                self.assertFalse(any(thread.is_alive() for thread in threads))
                self.assertEqual(errors, [None, None])
                self.assertTrue(both_callers.is_set())
                self.assertEqual(len(set(lock_callers)), 2)
                self.assertEqual(len(close_entries), 1, close_entries)
                self.assertEqual(foreign, [target])
                self.assertEqual(len(foreign_identity), 1)
                self.assertNotEqual(foreign_identity[0],
                    (original_identity.st_dev, original_identity.st_ino))
                current = os.fstat(foreign[0])
                fcntl.fcntl(foreign[0], fcntl.F_GETFD)
                self.assertEqual((current.st_dev, current.st_ino), foreign_identity[0])
                for fd in descriptors:
                    if fd != target:
                        with self.assertRaises(OSError):
                            os.fstat(fd)
                self.assertTrue(store._closed)
                self.assertTrue(root._closed)
                self.assertFalse(store._close_root_failed)
                store.close()  # Ordinary third close is a joined no-op.
                self.assertEqual(len(close_entries), 1)
            finally:
                root._close_lock = real_lock
                if not store._closed:
                    store.close()
                for fd in foreign:
                    try:
                        real_close(fd)
                    except OSError:
                        pass
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_normal_concurrent_close_joins_final_root_drain(self):
        import time
        from sqwidix.nextgen_program_store import ProgramGenerationStore
        with TemporaryDirectory(prefix="nextgen-normal-close-join-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            store = ProgramGenerationStore(Path(directory).resolve() / "composition",
                                           clock=time.time)
            self.addCleanup(store.close)
            root = store._root
            raw_close = os.close
            raw_close_entered = threading.Event()
            release_raw_close = threading.Event()
            started = [threading.Event(), threading.Event()]
            returned = [threading.Event(), threading.Event()]
            results = ["pending", "pending"]
            raw_closers = []

            def hold_database_close(descriptor):
                if descriptor == root._database:
                    raw_closers.append(threading.get_ident())
                    raw_close_entered.set()
                    if not release_raw_close.wait(10):
                        raise AssertionError("test did not release descriptor close")
                return raw_close(descriptor)

            def closer(index):
                started[index].set()
                try:
                    store.close()
                except BaseException as error:
                    results[index] = error
                else:
                    results[index] = None
                finally:
                    returned[index].set()

            threads = [threading.Thread(target=closer, args=(index,),
                                        name=f"normal-close-{index}")
                       for index in range(2)]
            try:
                with mock.patch("sqwidix.nextgen_policy.os.close", new=hold_database_close):
                    threads[0].start()
                    self.assertTrue(raw_close_entered.wait(10))
                    threads[1].start()
                    self.assertTrue(started[1].wait(10))
                    # This is a user-observable lifecycle outcome, not just a
                    # private flag: a contender cannot join by returning
                    # success while this actual descriptor drain is blocked.
                    self.assertFalse(returned[1].wait(0.1))
                    self.assertFalse(returned[0].is_set())
                    os.fstat(root._database)
                    release_raw_close.set()
                    for thread in threads:
                        thread.join(10)
            finally:
                release_raw_close.set()
                for thread in threads:
                    if thread.is_alive():
                        thread.join(10)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual(results, [None, None])
            self.assertEqual(raw_closers, [threads[0].ident])
            self.assertTrue(store._closed)
            self.assertTrue(root._closed)
            self.assertFalse(store._close_root_failed)
            store.close()  # Ordinary terminal close remains idempotent.
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_concurrent_standalone_retry_failures_remain_recoverable(self):
        import time
        from sqwidix.nextgen_program_store import ProgramGenerationStore
        with TemporaryDirectory(prefix="nextgen-concurrent-close-errors-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            store = ProgramGenerationStore(Path(directory).resolve() / "composition", clock=time.time)
            root = store._root
            target = root._database
            descriptors = [target, *[fd for _, fd in root._nodes]]
            real_close = os.close
            try:
                initial = []

                def fail_initial_drain(fd):
                    if fd == target and not initial:
                        initial.append(fd)
                        raise OSError(errno.EBADF, "initial deferred close failure")
                    return real_close(fd)

                with mock.patch("sqwidix.nextgen_policy.os.close", new=fail_initial_drain):
                    with self.assertRaisesRegex(OSError, "initial deferred close failure"):
                        store.close()
                self.assertTrue(store._close_root_failed)
                self.assertFalse(store._closed)
                self.assertEqual(root._database, target)

                errors = [None, None]
                attempts = []
                start = threading.Barrier(3)

                def persistent_failure(fd):
                    if fd == target:
                        attempts.append(threading.get_ident())
                        raise OSError(errno.EIO, "persistent public retry failure")
                    return real_close(fd)

                def closer(index):
                    try:
                        start.wait(5)
                        store.close()
                    except BaseException as exc:
                        errors[index] = exc

                threads = [threading.Thread(target=closer, args=(index,),
                    name="failed-close-retry", daemon=True) for index in range(2)]
                with mock.patch("sqwidix.nextgen_policy.os.close", new=persistent_failure):
                    for thread in threads:
                        thread.start()
                    start.wait(5)
                    for thread in threads:
                        thread.join(10)
                self.assertFalse(any(thread.is_alive() for thread in threads))
                self.assertEqual(len(attempts), 2)
                self.assertEqual(len(set(attempts)), 2)
                self.assertEqual([type(error) for error in errors], [OSError, OSError])
                self.assertEqual([error.errno for error in errors], [errno.EIO, errno.EIO])
                self.assertTrue(store._close_root_failed)
                self.assertFalse(store._closed)
                self.assertFalse(root._closed)
                self.assertEqual(root._database, target)
                for fd in descriptors:
                    os.fstat(fd)

                # Two failed public owners leave no sticky in-progress flag or
                # deadlock. Ordinary recovery, then an inactive close, works.
                store.close()
                store.close()
                self.assertTrue(store._closed)
                self.assertTrue(root._closed)
                self.assertFalse(store._close_root_failed)
                for fd in descriptors:
                    with self.assertRaises(OSError):
                        os.fstat(fd)
            finally:
                if not store._closed:
                    store.close()
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_directory_close_failure_retries_only_live_descriptors(self):
        with TemporaryDirectory(prefix="nextgen-directory-close-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            root = PinnedStateDirectory(Path(directory).resolve() / "state")
            self.addCleanup(root.close)
            descriptors = [root._database, *[fd for _, fd in root._nodes]]
            target = root._nodes[len(root._nodes) // 2][1]
            real_close = os.close

            def fail_one_directory_close(fd):
                if fd == target:
                    raise OSError("injected ancestor close failure")
                real_close(fd)

            with mock.patch("sqwidix.nextgen_policy.os.close", new=fail_one_directory_close):
                with self.assertRaisesRegex(OSError, "injected ancestor close failure"):
                    root.close()
            self.assertFalse(root._closed)
            self.assertIn(target, [fd for _, fd in root._nodes])
            self.assertIsNone(root._database)
            with self.assertRaises(OSError):
                os.fstat(descriptors[0])
            for _, fd in root._nodes:
                os.fstat(fd)

            def close_only_live_on_retry(fd):
                # Reject a double-close of an fd retired by the first pass,
                # rather than removing the EBADF symptom through best effort.
                fcntl.fcntl(fd, fcntl.F_GETFD)
                real_close(fd)

            with mock.patch("sqwidix.nextgen_policy.os.close", new=close_only_live_on_retry):
                root.close()
            self.assertTrue(root._closed)
            self.assertEqual(root._nodes, [])
            for fd in descriptors:
                with self.assertRaises(OSError):
                    os.fstat(fd)
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_database_ebadf_does_not_abandon_a_live_descriptor(self):
        with TemporaryDirectory(prefix="nextgen-ebadf-close-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            root = PinnedStateDirectory(Path(directory).resolve() / "state")
            self.addCleanup(root.close)
            database = root._database
            descriptors = [database, *[fd for _, fd in root._nodes]]
            real_close = os.close

            def fail_without_closing(fd):
                raise OSError(errno.EBADF, "injected close error on live descriptor")

            with mock.patch("sqwidix.nextgen_policy.os.close", new=fail_without_closing):
                with self.assertRaises(OSError) as failure:
                    root.close()
            self.assertEqual(failure.exception.errno, errno.EBADF)
            self.assertFalse(root._closed)
            self.assertEqual(root._database, database)
            for fd in descriptors:
                os.fstat(fd)

            closed = []

            def close_then_report_ebadf(fd):
                real_close(fd)
                if fd == database:
                    closed.append(fd)
                    raise OSError(errno.EBADF, "close completed before wrapper error")

            with mock.patch("sqwidix.nextgen_policy.os.close", new=close_then_report_ebadf):
                with self.assertRaisesRegex(OSError, "close completed before wrapper error"):
                    root.close()
            self.assertEqual(closed, [database])
            self.assertFalse(root._closed)
            self.assertIsNone(root._database, "measured release must retire this descriptor")
            root.close()
            self.assertTrue(root._closed)
            for fd in descriptors:
                with self.assertRaises(OSError):
                    os.fstat(fd)
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_program_constructor_oserror_is_typed_and_unpublished(self):
        from sqwidix.nextgen_program_store import ProgramStoreError
        from sqwidix.nextgen_store import NextGenStore
        with TemporaryDirectory(prefix="nextgen-public-oserror-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            parent = NextGenStore(Path(directory).resolve() / "state")
            try:
                parent_descriptors = self.descriptor_targets()
                real_fstat = os.fstat

                def fail_composition_inspection(fd):
                    if os.readlink(f"/proc/self/fd/{fd}").endswith("/composition"):
                        raise OSError(errno.EIO, "injected public composition inspection failure")
                    return real_fstat(fd)

                with mock.patch("sqwidix.nextgen_policy.os.fstat", new=fail_composition_inspection):
                    with self.assertRaisesRegex(ProgramStoreError, "^program_store:private_path$"):
                        parent.program()
                self.assertIsNone(getattr(parent, "_program_store", None))
                self.assertEqual(self.descriptor_targets(), parent_descriptors)
                child = parent.program()
                self.assertIs(parent.program(), child)
            finally:
                parent.close()
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_active_admission_refuses_close_before_calling_child(self):
        from sqwidix.nextgen_store import NextGenStore, StoreError
        with TemporaryDirectory(prefix="nextgen-busy-close-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            parent = NextGenStore(Path(directory).resolve() / "state")
            try:
                child = parent.program()
                entered = threading.Event()
                release = threading.Event()
                admitted = []

                def hold_admission():
                    try:
                        with child.review_admission():
                            entered.set()
                            self.assertTrue(release.wait(5))
                    except BaseException as exc:
                        admitted.append(exc)

                thread = threading.Thread(target=hold_admission, name="held-admission")
                thread.start()
                self.assertTrue(entered.wait(5))
                try:
                    with mock.patch.object(child, "close", wraps=child.close) as close:
                        with self.assertRaisesRegex(StoreError, "program:review_admission_fenced"):
                            parent.close()
                        close.assert_not_called()
                finally:
                    release.set()
                    thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(admitted, [])
                self.assertFalse(parent._closed)
                self.assertFalse(child._closed)
                self.assertIs(parent.program(), child)
            finally:
                parent.close()
            self.assertTrue(parent._closed)
            self.assertTrue(child._closed)
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_parent_root_close_failure_is_retryable(self):
        from sqwidix.nextgen_store import NextGenStore
        with TemporaryDirectory(prefix="nextgen-parent-close-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            parent = NextGenStore(Path(directory).resolve() / "state")
            self.addCleanup(parent.close)
            program = parent.program()
            root = parent._root
            descriptors = [root._database, *[fd for _, fd in root._nodes]]
            real_close = os.close

            def fail_parent_database_close_once(fd):
                if fd == root._database:
                    raise OSError("injected parent descriptor close failure")
                real_close(fd)

            with mock.patch("sqwidix.nextgen_policy.os.close", new=fail_parent_database_close_once):
                with self.assertRaisesRegex(OSError, "injected parent descriptor close failure"):
                    parent.close()
            # The child root drained, but the parent's root still needs an
            # ordinary retry. Preserve its publication slot and own root until
            # the complete public close composition actually succeeds.
            self.assertTrue(program._closed)
            self.assertTrue(program._root._closed)
            self.assertIs(getattr(parent, "_program_store", None), program)
            self.assertFalse(parent._closed)
            self.assertFalse(root._closed)
            os.fstat(root._database)
            parent.close()
            self.assertTrue(parent._closed)
            for fd in descriptors:
                with self.assertRaises(OSError):
                    os.fstat(fd)
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_public_parent_retries_real_release_ebadf_and_untouched_roots(self):
        from sqwidix.nextgen_store import NextGenStore
        with TemporaryDirectory(prefix="nextgen-released-ebadf-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            parents = []
            stores = []
            for index in range(3):
                root_path = Path(directory).resolve() / f"parent-{index}"
                root_path.mkdir(mode=0o700)
                current = NextGenStore(root_path / "state")
                parents.append(current)
                stores.append(current.program())
            parent = parents[0]
            root = stores[0]._root
            victim = root._nodes[0][1]
            untouched = [(store, store._root._database, *(
                descriptor for _, descriptor in store._root._nodes)) for store in stores[1:]]
            original_close = os.close
            injected = []

            def release_program_directory_once(fd):
                if fd == victim and not injected:
                    injected.append(fd)
                    original_close(fd)
                    raise OSError(errno.EBADF, "release occurred before EBADF")
                return original_close(fd)

            with mock.patch("sqwidix.nextgen_policy.os.close", new=release_program_directory_once):
                with self.assertRaisesRegex(OSError, "release occurred before EBADF"):
                    parent.close()
            self.assertEqual(len(injected), 1)
            self.assertFalse(parent._closed)
            self.assertIsNotNone(parent._program_store)
            self.assertFalse(stores[0]._closed)
            self.assertFalse(root._closed)
            self.assertEqual(root._nodes, [])
            with self.assertRaises(OSError) as released:
                os.fstat(victim)
            self.assertEqual(released.exception.errno, errno.EBADF)
            for current_parent, (store, *descriptors) in zip(parents[1:], untouched):
                self.assertFalse(store._closed)
                for descriptor in descriptors:
                    os.fstat(descriptor)
            # Ordinary public retries: no direct fd close, no fabricated failure
            # result, and no replacing a pinned-program slot to lose ownership.
            for current_parent in parents:
                current_parent.close()
            self.assertTrue(all(current_parent._closed for current_parent in parents))
            self.assertTrue(all(store._closed for store in stores))
            self.assertEqual(self.descriptor_targets(), baseline)

    def test_directory_close_releases_only_measured_already_closed_fd(self):
        with TemporaryDirectory(prefix="nextgen-closed-node-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            state = Path(directory).resolve() / "one" / "two"
            state.parent.mkdir(mode=0o700)
            root = PinnedStateDirectory(state)
            self.addCleanup(root.close)
            victim = root._nodes[0][1]
            before = list(root._nodes)
            actual_close = os.close

            # Simulate the documented Linux/wrapper ambiguity once: the real
            # release occurred, then a spurious EBADF was surfaced. fstat must
            # prove release before continuing, not retain a reusable raw fd.
            def released_with_ebadf(descriptor):
                if descriptor == victim:
                    actual_close(descriptor)
                    raise OSError(errno.EBADF, "reported after actual release")
                return actual_close(descriptor)

            with mock.patch("sqwidix.nextgen_policy.os.close", new=released_with_ebadf):
                with self.assertRaisesRegex(OSError, "reported after actual release"):
                    root.close()
            self.assertFalse(root._closed)
            self.assertFalse(root._nodes)
            root.close()
            self.assertTrue(root._closed)
            self.assertEqual(self.descriptor_targets(), baseline)
            for _relative, descriptor in before:
                with self.assertRaises(OSError) as failure:
                    os.fstat(descriptor)
                self.assertEqual(failure.exception.errno, errno.EBADF)

    def test_directory_close_live_eio_retains_remaining_ancestors(self):
        with TemporaryDirectory(prefix="nextgen-node-eio-", dir="/tmp") as directory:
            baseline = self.descriptor_targets()
            state = Path(directory).resolve() / "one" / "two"
            state.parent.mkdir(mode=0o700)
            root = PinnedStateDirectory(state)
            self.addCleanup(root.close)
            victim = root._nodes[0][1]
            before = list(root._nodes)
            actual_close = os.close
            failed = []

            # Unlike the preceding case, this is an actual I/O failure on a
            # still-live descriptor. It must never be converted into success.
            def live_eio(descriptor):
                if descriptor == victim and not failed:
                    failed.append(descriptor)
                    os.fstat(descriptor)
                    raise OSError(errno.EIO, "intentional live close failure")
                return actual_close(descriptor)

            with mock.patch("sqwidix.nextgen_policy.os.close", new=live_eio):
                with self.assertRaises(OSError) as failure:
                    root.close()
                self.assertEqual(failure.exception.errno, errno.EIO)
                self.assertFalse(root._closed)
                self.assertEqual(root._nodes, before)
                os.fstat(victim)
                root.close()
            self.assertTrue(root._closed)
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
            self.assertEqual(str(errors[0].__cause__), "state:private_path")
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
