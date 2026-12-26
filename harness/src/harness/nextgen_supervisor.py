"""NextGen supervisor seam, with a clearly marked deterministic process fixture.

The parent supplies real execution, independent review, and integration.  This
module starts no service and installs no daemon.  Its fixture is one fixed Python
child with bounded input, not a model, shell, or autonomous development worker.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import signal
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol

from .cli_plugins import CliPlugin
from .nextgen_policy import (
    FixtureConfig, NextGenPolicy, PolicyError, RootBinding, FIXTURE_MODE, bind_fixture_root,
    load_fixture_config, safe_rooted_path,
)
from .nextgen_store import Claim, NextGenStore, StoreError
from .nextgen_work import (
    AttemptLease, ExecutionResult, FileEffect, OutboxDelivery, ProcessEvidence,
    ProcessIdentity, ReviewVerdict, RunLease, RunStatus, TaskStatus, WorkError,
    ReviewTransmission, WorkIntent, canonical_json, digest_json, evidence_tail_digest, load_json_object,
)


class SupervisorError(WorkError):
    """Lifecycle, configuration, or unavailable-component failure."""


@dataclass(frozen=True)
class ExecutionRequest:
    lease: AttemptLease
    attempt: object
    intent: WorkIntent
    root: RootBinding
    # Monotonic attempt identity and billable execution order are distinct.
    execution_number: int | None = None


@dataclass(frozen=True)
class ReviewRequest:
    lease: AttemptLease
    attempt: object
    intent: WorkIntent
    result: ExecutionResult
    candidate_digest: str
    root: RootBinding
    effects: Mapping[str, bytes]
    correlation_id: str


class Executor(Protocol):
    def execute(self, request: ExecutionRequest, *, port: "FileObservationPort") -> ExecutionResult: ...


class Reviewer(Protocol):
    def review(self, request: ReviewRequest) -> ReviewVerdict: ...


class DeliveryPort(Protocol):
    def deliver(self, item: OutboxDelivery, *, port: "BoundedWaitPort") -> str: ...


class ProcessWaiter(Protocol):
    def communicate(self, data: bytes, timeout: float) -> tuple[bytes, bytes]: ...


class BoundedWaitPort:
    """A condition wait always has a finite bound; a timeout is not success."""

    def __init__(self, store=None):
        self.store = store

    def wait(self, event_position: int, timeout_seconds: float) -> int:
        seconds = timeout_seconds
        if type(seconds) not in (int, float) or not 0 <= seconds <= 15:
            raise SupervisorError("wait:out_of_bounds")
        if type(event_position) is not int or event_position < 0:
            raise SupervisorError("wait:event_position")
        if self.store is not None:
            return self.store.changes(event_position, seconds)
        threading.Event().wait(seconds)
        return event_position


class ProcessIdentityPort:
    """Identity-checked process groups; a missing handle is never a success proof."""

    def __init__(self):
        self.children = {}

    def current(self):
        return ProcessIdentity(os.getpid(), _process_start(os.getpid()))

    def alive(self, identity):
        if not isinstance(identity, ProcessIdentity):
            return False
        try:
            return _process_start(identity.pid) == identity.start_identity
        except (OSError, SupervisorError, UnicodeError):
            return False

    def child(self, process):
        """Record only this fixture's dedicated-session child before I/O."""
        if not isinstance(process, subprocess.Popen):
            raise SupervisorError("process:typed_child_required")
        identity = ProcessIdentity(process.pid, _process_start(process.pid, allow_zombie=True))
        if _process_group(identity) != process.pid:
            raise SupervisorError("process:dedicated_group_required")
        self.children[process.pid] = (process, identity.start_identity)
        return identity

    def _reap(self, identity):
        handle = self.children.get(identity.pid)
        if handle is None or handle[1] != identity.start_identity:
            return None
        try:
            return handle[0].poll()
        except (OSError, subprocess.SubprocessError):
            return None

    def cleanup(self, record, *, ignore_owner=False, timeout_seconds=2.0):
        """Signal only verified dedicated groups and prove bounded exit/reaping.

        ``False`` is an explicit UNKNOWN result, including shared groups, PID
        replacement, surviving descendants, or a child that cannot be reaped.
        """
        if (not isinstance(record, Mapping) or type(ignore_owner) is not bool
                or type(timeout_seconds) not in (int, float)
                or not 0 <= timeout_seconds <= 30):
            return False
        owner = record.get("owner")
        workers = record.get("workers", ())
        if not isinstance(workers, (tuple, list)):
            return False
        if owner is not None and not isinstance(owner, ProcessIdentity):
            return False
        if any(not isinstance(worker, ProcessIdentity) for worker in workers):
            return False
        identities = list(dict.fromkeys([*workers] + ([] if ignore_owner or owner is None else [owner])))
        groups = {}
        unsafe = False
        try:
            for identity in identities:
                if identity.pid == os.getpid() or identity.pid == os.getpgrp():
                    # Never terminate the test runner, CLI adapter, or its group.
                    unsafe = True
                    continue
                if not _process_alive(identity):
                    self._reap(identity)
                    if _group_members(identity.pid):
                        # The old leader cannot be revalidated; its group may not
                        # safely be signalled on the basis of a PID alone.
                        unsafe = True
                    continue
                if _process_group(identity) != identity.pid:
                    unsafe = True
                    continue
                groups[identity.pid] = identity
            for sig, allowance in ((signal.SIGTERM, timeout_seconds), (signal.SIGKILL, 1.0)):
                for pid, identity in tuple(groups.items()):
                    if not _process_alive(identity):
                        self._reap(identity)
                        if _group_members(pid):
                            unsafe = True
                        continue
                    if not _group_members(pid):
                        continue
                    # Recheck the original start identity immediately before the
                    # group signal; never target our own or an inherited PGID.
                    if _process_group(identity) != pid or pid == os.getpgrp():
                        unsafe = True
                        continue
                    try:
                        os.killpg(pid, sig)
                    except ProcessLookupError:
                        pass
                deadline = time.monotonic() + allowance
                while groups and time.monotonic() <= deadline:
                    for pid, identity in tuple(groups.items()):
                        self._reap(identity)
                        if not _group_members(pid):
                            handle = self.children.get(pid)
                            if handle is None or handle[0].poll() is not None:
                                del groups[pid]
                    if not groups:
                        break
                    time.sleep(0.01)
                if not groups:
                    break
            return not unsafe and not groups
        except (OSError, SupervisorError, UnicodeError, ValueError, subprocess.SubprocessError):
            return False
def _process_group(identity):
    with open("/proc/" + str(identity.pid) + "/stat", "rb") as stream:
        raw = stream.read(8192)
    _prefix, _name, tail = raw.rpartition(b")")
    fields = tail.split()
    if len(fields) < 20 or fields[19].decode("ascii") != identity.start_identity:
        raise SupervisorError("process:identity_changed")
    group, session = int(fields[2]), int(fields[3])
    if group != identity.pid or session != identity.pid:
        return None
    return group


def _group_members(group):
    if type(group) is not int or group < 2:
        raise SupervisorError("process:group_identity")
    names = os.listdir("/proc")
    members = []
    for name in names:
        if not name.isdecimal():
            continue
        try:
            if os.stat("/proc/" + name).st_uid != os.getuid():
                continue
            with open("/proc/" + name + "/stat", "rb") as stream:
                raw = stream.read(8192)
            _prefix, _name, tail = raw.rpartition(b")")
            fields = tail.split()
            if len(fields) >= 4 and int(fields[2]) == group and fields[0] != b"Z":
                members.append(int(name))
        except (OSError, ValueError):
            continue
    return members


def _process_alive(identity):
    if not isinstance(identity, ProcessIdentity):
        return False
    try:
        return _process_start(identity.pid) == identity.start_identity
    except (OSError, SupervisorError, UnicodeError):
        return False


def _process_start(pid, *, allow_zombie=False):
    if type(pid) is not int or pid < 1:
        raise SupervisorError("process:identity")
    with open(f"/proc/{pid}/stat", "rb") as stream:
        raw = stream.read(8192)
    _prefix, _name, tail = raw.rpartition(b")")
    fields = tail.split()
    if len(fields) < 20 or fields[0] == b"Z" and not allow_zombie:
        raise SupervisorError("process:not_running")
    return fields[19].decode("ascii")


class FileObservationPort:
    """Read-sized, link-safe snapshots; hashing an edit is not proving its intent."""

    def __init__(self, binding: RootBinding, *, worker_observed=None, processes=None):
        self.binding = binding
        self.worker_observed = worker_observed
        if processes is not None and not isinstance(processes, ProcessIdentityPort):
            raise SupervisorError("process:identity_port_required")
        self.processes = ProcessIdentityPort() if processes is None else processes

    def snapshot(self, paths):
        self.binding.verify()
        result = {}
        for relative in paths:
            path = safe_rooted_path(self.binding, relative, allow_missing=True)
            result[relative] = None if not path.exists() else self._observation(path)[0]
        return result

    @staticmethod
    def _observation(path):
        before = path.lstat()
        if before.st_uid != os.getuid() or before.st_nlink != 1 or before.st_size > 2_000_000:
            raise SupervisorError("effect:unsafe_file")
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise SupervisorError("effect:closed_or_unsafe") from exc
        try:
            if (os.fstat(descriptor).st_dev, os.fstat(descriptor).st_ino) != (before.st_dev, before.st_ino):
                raise SupervisorError("effect:changed_during_read")
            data = b""
            while True:
                chunk = os.read(descriptor, min(65536, 2_000_001 - len(data)) )
                data += chunk
                if len(data) > 2_000_000:
                    raise SupervisorError("effect:size")
                if not chunk:
                    break
            after = path.lstat()
        finally:
            os.close(descriptor)
        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
            raise SupervisorError("effect:changed_during_read")
        return hashlib.sha256(data).hexdigest(), len(data), after.st_mode, after.st_nlink

    def observation(self, relative, _before=None):
        self.binding.verify()
        path = safe_rooted_path(self.binding, relative, allow_missing=True)
        if not path.exists():
            return None, None, 0, 0
        return self._observation(path)

    def bytes(self, relative):
        path = safe_rooted_path(self.binding, relative, must_exist=True)
        try:
            before = path.lstat()
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise SupervisorError("effect:closed") from exc
        try:
            actual = os.fstat(descriptor)
            if not before.st_nlink == actual.st_nlink == 1 or actual.st_uid != os.getuid() or actual.st_size > 2_000_000:
                raise SupervisorError("effect:unsafe_file")
            data = b""
            while True:
                chunk = os.read(descriptor, min(65536, 2_000_001 - len(data)))
                data += chunk
                if len(data) > 2_000_000:
                    raise SupervisorError("effect:size")
                if not chunk:
                    break
            after = path.lstat()
        finally:
            os.close(descriptor)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise SupervisorError("effect:changed_during_read")
        return data


# A fixed fixture parser/editor.  No user-selected executable, command or shell.
_FIXTURE_CHILD = r'''
import hashlib, json, os, sys
root, relative = sys.argv[1:]
request = json.loads(sys.stdin.read())
parts = relative.split("/")
for index in range(1, len(parts)):
    path = os.path.join(root, *parts[:index])
    info = os.lstat(path)
    if not os.path.isdir(path) or os.path.islink(path) or info.st_uid != os.getuid():
        raise SystemExit(40)
parent = os.path.join(root, *parts[:-1])
if not os.path.isdir(parent):
    raise SystemExit(40)
flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
if request["before"] is None:
    flags |= os.O_EXCL
fd = os.open(os.path.join(root, *parts), flags, 0o600)
try:
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_nlink != 1:
        raise SystemExit(41)
    old = os.read(fd, 65537)
    if request["before"] is None and old:
        raise SystemExit(42)
    if request["before"] is not None and hashlib.sha256(old).hexdigest() != request["before"]:
        raise SystemExit(42)
    os.lseek(fd, 0, os.SEEK_END if request["op"] == "append" else os.SEEK_SET)
    if request["op"] != "append":
        os.ftruncate(fd, 0)
    os.write(fd, request["content"].encode())
    os.fsync(fd)
finally:
    os.close(fd)
'''


class DeterministicFixtureExecutor:
    """One fixed, real Popen child; all inputs come from an accepted fixture."""

    def __init__(self, *, environ=None, waiter_factory=None):
        self.environ = {"PATH": "/usr/bin:/bin", "HOME": os.devnull, "LC_ALL": "C.UTF-8",
                        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                        "GIT_TERMINAL_PROMPT": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        if environ is not None:
            path = environ.get("PATH")
            if isinstance(path, str):
                self.environ["PATH"] = path
        self.waiter_factory = waiter_factory

    def execute(self, request, *, port):
        intent = request.intent
        if not intent.fixture or intent.selected_action != "fixture.process":
            raise SupervisorError("fixture:execution_is_fixture_only")
        if not callable(getattr(port, "worker_observed", None)):
            raise SupervisorError("fixture:worker_observation_required")
        inputs = load_json_object(intent.selected_input_json)
        if set(inputs) - {"target", "content", "outcomes", "op"}:
            raise SupervisorError("fixture:selected_input")
        target, text = inputs.get("target"), inputs.get("content")
        if target not in intent.evidence_paths or not isinstance(text, str) or len(text.encode()) > 65536:
            raise SupervisorError("fixture:input_or_size")
        operation = inputs.get("op", "replace")
        if operation not in {"create", "replace", "append"}:
            raise SupervisorError("fixture:operation")
        outcomes = inputs.get("outcomes", [])
        if (type(outcomes) is not list or len(outcomes) > intent.budget.cycles
                or any(value not in ("verification_required", "candidate_ready") for value in outcomes)):
            raise SupervisorError("fixture:outcomes")
        execution_number = request.attempt.number if request.execution_number is None else request.execution_number
        if type(execution_number) is not int or execution_number < 1:
            raise SupervisorError("fixture:execution_number")
        if outcomes and (execution_number > len(outcomes) or
                         outcomes[execution_number - 1] != "candidate_ready"):
            return _result(request, "verification_required", "fixture.verification_required",
                           digest_json({"target": target, "reason": "verification_required"}))
        before = port.snapshot(intent.evidence_paths)
        if before[target] is not None and operation == "create":
            raise SupervisorError("fixture:create_existing")
        arguments = [sys.executable, "-I", "-c", _FIXTURE_CHILD, str(request.root.path), target]
        payload = canonical_json({"op": operation, "before": before[target], "content": text}).encode()
        started_mono, started_wall = time.monotonic(), time.time()
        child = subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=dict(self.environ), shell=False, start_new_session=True)
        identity = None
        try:
            try:
                identity = port.processes.child(child)
                # The child is blocked on standard input: durable identity binding
                # precedes communication, exit-status consumption, or file effects.
                port.worker_observed(identity)
            except BaseException as exc:
                if identity is None:
                    try:
                        child.kill()
                        child.wait(timeout=2)
                    except (OSError, subprocess.SubprocessError):
                        pass
                elif not port.processes.cleanup({"owner": None, "workers": [identity]}):
                    raise SupervisorError("process:cleanup_unknown") from exc
                raise
            try:
                if self.waiter_factory is None:
                    child.communicate(payload, timeout=min(30, intent.budget.seconds))
                else:
                    waiter = self.waiter_factory(child)
                    if not hasattr(waiter, "communicate"):
                        raise TypeError("fixture waiter must supply communicate")
                    waiter.communicate(payload, min(30, intent.budget.seconds))
                    child.wait(timeout=min(2, intent.budget.seconds))
            except subprocess.TimeoutExpired as exc:
                if not port.processes.cleanup({"owner": None, "workers": [identity]}):
                    raise SupervisorError("process:cleanup_unknown") from exc
                return _result(request, "unknown", "process.seconds_exceeded",
                               digest_json({"target": target, "reason": "timeout"}))
            except (BrokenPipeError, OSError) as exc:
                if not port.processes.cleanup({"owner": None, "workers": [identity]}):
                    raise SupervisorError("process:cleanup_unknown") from exc
                return _result(request, "verification_required", "process.closed_or_unavailable",
                               digest_json({"target": target, "reason": "closed_pipe"}))
            except BaseException:
                port.processes.cleanup({"owner": None, "workers": [identity]})
                raise
            ended_mono, ended_wall = time.monotonic(), time.time()
            if child.returncode != 0:
                return _result(request, "verification_required", "fixture.child_failed:" + str(child.returncode),
                               digest_json({"target": target, "reason": "child_exit"}))
            effects = []
            for path in intent.evidence_paths:
                after, size, _mode, links = port.observation(path, before[path])
                if links != 1 or after == before[path]:
                    raise SupervisorError("effect:no_observable_change_or_unsafe")
                effects.append(FileEffect(path, before[path], after, size))
            argument_digest = digest_json({"arguments": arguments, "before": before,
                "selected_input_digest": intent.input_digest}).removeprefix("sha256:")
            evidence = ProcessEvidence(identity, argument_digest, started_wall, ended_wall,
                started_mono, ended_mono, child.returncode, True, tuple(effects))
            return ExecutionResult("candidate_ready", request.lease.attempt_id, request.lease.run_id,
                request.lease.epoch, 1, 1, evidence=evidence)
        finally:
            # Popen sets returncode only after wait/poll has reaped the direct
            # child. Unknown reaping stays UNKNOWN and its pipes stay owned by
            # the retained handle; no endpoint is closed beneath a live child.
            if child.returncode is not None:
                primary = sys.exc_info()[1]
                close_failure = None
                for stream in (child.stdin, child.stdout, child.stderr):
                    if stream is None:
                        continue
                    try:
                        stream.close()
                    except BaseException as exc:
                        if close_failure is None:
                            close_failure = exc
                if close_failure is not None and primary is None:
                    raise SupervisorError("process:stream_cleanup") from close_failure


def _result(request, status, reason, fingerprint):
    return ExecutionResult(status, request.lease.attempt_id, request.lease.run_id,
        request.lease.epoch, 1, 1, None, reason=reason, failure_fingerprint=fingerprint)


def _effects_digest(effects):
    return digest_json({path: body.hex() for path, body in effects.items()}).removeprefix("sha256:")


class DeterministicFixtureReviewer:
    """A separately injected content check, not an independent model review."""

    def review(self, request):
        expected = load_json_object(request.intent.selected_input_json)
        body = _effects_digest(request.effects)
        tail = evidence_tail_digest(request.attempt.attempt_id, request.candidate_digest,
            {path: hashlib.sha256(value).hexdigest() for path, value in request.effects.items()})
        if request.effects.get(expected["target"]) != expected["content"].encode():
            return ReviewVerdict("verification_required", request.candidate_digest, "fixture-reviewer",
                                 "deterministic-fixture", body, tail, "fixture.effect_mismatch")
        return ReviewVerdict("accepted", request.candidate_digest, "fixture-reviewer",
                             "deterministic-fixture", body, tail)


def _component_reason(prefix, exc):
    """Use a bounded stable code; arbitrary adapter text may contain secrets."""
    if isinstance(exc, (SupervisorError, PolicyError, StoreError)):
        text = str(exc)[:130]
        if text and all(char.islower() or char.isdigit() or char in "_.:-" for char in text):
            return (prefix + ":" + text)[:160]
    return (prefix + ":typed_component_unavailable")[:160]


class _Unavailable:
    def execute(self, request, *, port):
        return _result(request, "unknown", "executor.not_configured",
                       digest_json({"executor": "not_configured", "intent": request.intent.intent_digest}))


class ProgramRunner:
    """An explicitly configured program, never a service or implicit owner grant."""

    def __init__(self, binding, policy, intents, config_digest, *, executor=None, reviewer=None, store,
                 program_adapter=None):
        if not isinstance(binding, RootBinding) or not isinstance(policy, NextGenPolicy):
            raise SupervisorError("supervisor:prebound_root_required")
        if not isinstance(store, NextGenStore):
            raise SupervisorError("supervisor:durable_store_required")
        if program_adapter is not None:
            # A trusted constructor selects this concrete local adapter. No
            # import path, provider factory or authority comes from intake JSON.
            from .nextgen_program_adapter import NextGenProgramAdapter
            if type(program_adapter) is not NextGenProgramAdapter or executor is not None or reviewer is not None:
                raise SupervisorError("program:trusted_adapter_required")
        self.program_adapter = program_adapter
        self.binding, self.policy, self.intents, self.config_digest = binding, policy, intents, config_digest
        self.store, self.executor, self.reviewer = store, executor, reviewer
        self._run_group = None
        self._cleanup_state = None
        self.processes = ProcessIdentityPort()
        self._run = None

    @classmethod
    def trusted_fixture(cls, binding, policy, intents, config_digest, *, store):
        """One concrete fixture composition; no caller-supplied executable/factory."""
        if not isinstance(store, NextGenStore):
            raise SupervisorError("supervisor:durable_store_required")
        from .nextgen_program_adapter import NextGenProgramAdapter
        adapter = NextGenProgramAdapter(binding, state_root=store.directory / "composition")
        return cls(binding, policy, intents, config_digest, store=store, program_adapter=adapter)

    def start(self, *, resume=False):
        if type(resume) is not bool:
            raise SupervisorError("run:resume_type")
        self.binding.verify()
        intake_run = None
        if resume:
            try:
                intake_run = self.store.introspect()["run"]
            except StoreError as exc:
                if str(exc) != "store:unknown_program":
                    raise
        try:
            self.store.initialize(self.binding, self.policy, self.intents, self.config_digest)
        except StoreError as exc:
            # An explicit fresh owner may recover a generation that this intake
            # replay atomically fenced at expiry. Never bypass intake validation
            # or continue on an expected error without that exact durable proof.
            if (not resume or intake_run is None or str(exc) != "run:lease_expired"
                    or intake_run["status"] != RunStatus.ACTIVE.value):
                raise
            expiry = self.store._bounded(intake_run["expires"], 0)
            fenced = self.store.introspect()["run"]
            if (not expiry or self.store.clock() < expiry
                    or fenced["status"] != "fenced" or fenced["expires"] != 0
                    or (fenced["run_id"], fenced["epoch"]) != (intake_run["run_id"], intake_run["epoch"])
                    or fenced["owner_json"] != intake_run["owner_json"]):
                raise
            # Match only the generation whose deadline and fence were checked.
        registry = self.store.introspect()["run"]
        if registry["status"] == RunStatus.ACTIVE.value:
            identity = ProcessIdentity.from_dict(load_json_object(registry["owner_json"]))
            if identity == ProcessIdentityPort().current() and ProcessIdentityPort().alive(identity):
                self._run = RunLease(registry["run_id"], registry["epoch"], identity, registry["expires"])
                return self._run
            if self.store.pid_alive(identity):
                raise SupervisorError("run:already_active")
            if not resume:
                raise SupervisorError("run:recovery_required")
        if resume and registry["status"] != "empty":
            self.store.recover(expected=(registry["run_id"], registry["epoch"]))
            recovered_run = self.store.introspect()["run"]
            cleanup_generation = (recovered_run["run_id"], recovered_run["epoch"])
            confirmed = self.processes.cleanup(self.store.cleanup_targets())
            self._cleanup_state = self.store.record_cleanup(*cleanup_generation, confirmed=confirmed)
            if self.store.introspect()["status"] in ("stopped", "paused"):
                self.store.control(self.binding.program_id, "recover",
                                   command_id="recover-" + uuid.uuid4().hex)
        self._run = self.store.acquire_run("run-" + uuid.uuid4().hex,
            ProcessIdentityPort().current(), resume=resume,
            command_id="run-" + uuid.uuid4().hex if resume else None)
        return self._run

    def _review_candidate(self, claim, port):
        if self.program_adapter is not None:
            return self._review_generation(claim)
        task = self.store.task(claim.lease.task_id)
        attempt = self.store.attempts(claim.lease.task_id)[-1]
        if (task.status is not TaskStatus.REVIEW_WAIT or attempt.result_json is None
                or attempt.attempt_id != claim.lease.attempt_id
                or task.active_attempt_id != attempt.attempt_id):
            raise SupervisorError("review:no_candidate")
        result = ExecutionResult.from_dict(load_json_object(attempt.result_json))
        if result.status != "candidate_ready" or result.evidence is None:
            raise SupervisorError("review:invalid_execution_result")
        if (task.run_id, task.run_epoch) != (claim.lease.run_id, claim.lease.run_epoch):
            raise SupervisorError("review:run_lineage")
        transmission = self.store.review_pending(claim.lease)
        try:
            if isinstance(transmission.correlation_id, str) is False:
                raise SupervisorError("review:correlation_identity")
            if self.reviewer is None:
                raise SupervisorError("reviewer.unavailable")
            effects = {effect.path: port.bytes(effect.path) for effect in result.evidence.edits}
            for effect in result.evidence.edits:
                observed = port.observation(effect.path, effect.before_sha256)
                if observed[0] != effect.after_sha256 or observed[1] != effect.after_bytes:
                    raise SupervisorError("review:effect_changed")
            body = _effects_digest(effects)
            tail = evidence_tail_digest(attempt.attempt_id, task.candidate_digest,
                {path: hashlib.sha256(value).hexdigest() for path, value in effects.items()})
            request = ReviewRequest(claim.lease, attempt, claim.task.intent, result,
                                    task.candidate_digest, self.binding, effects,
                                    transmission.correlation_id)
            self.store.checkpoint(claim.lease)
            verdict = self.reviewer.review(request)
            if not isinstance(verdict, ReviewVerdict):
                raise SupervisorError("reviewer:typed_verdict_required")
            if verdict.reviewed_candidate_digest != task.candidate_digest:
                raise SupervisorError("review:candidate_mismatch")
            if verdict.status in ("accepted", "repair_required", "verification_required", "rejected") \
                    and (verdict.whole_body_sha256 != body or verdict.tail_sha256 != tail):
                raise SupervisorError("review:body_tail_mismatch")
            if verdict.status == "accepted":
                tail = self.store.observe_tail(claim.lease, {
                    effect.path: port.observation(effect.path, effect.before_sha256)
                    for effect in result.evidence.edits})
            self.store.record_review(claim.lease, verdict, tail_sha256=tail, whole_body_sha256=body)
        except Exception as exc:
            if isinstance(exc, StoreError):
                # Evidence may have changed under a reviewer. Stored-data,
                # fencing and lineage failures are terminal for this caller.
                if not str(exc).startswith("evidence:"):
                    raise
            current = self.store.task(claim.lease.task_id)
            if (current.status is not TaskStatus.REVIEW_WAIT
                    or current.active_attempt_id != claim.lease.attempt_id
                    or current.lease_epoch != claim.lease.epoch
                    or current.run_epoch != claim.lease.run_epoch):
                raise
            reason = _component_reason("review", exc)
            self._review_failure(claim, reason, digest_json({
                "review": reason, "candidate": current.candidate_digest}))

    def _review_generation(self, claim):
        """Continue only the fenced detached candidate; never manufacture parent edits."""
        from .nextgen_program_store import ProgramReview
        task = self.store.task(claim.lease.task_id)
        attempt = self.store.attempts(claim.lease.task_id)[-1]
        if (task.status is not TaskStatus.REVIEW_WAIT or attempt.attempt_id != claim.lease.attempt_id
                or task.active_attempt_id != attempt.attempt_id
                or (task.run_id, task.run_epoch) != (claim.lease.run_id, claim.lease.run_epoch)):
            raise SupervisorError("program:review_lineage")
        transmission = self.store.review_pending(claim.lease)
        try:
            candidate = self.store.generation_candidate(claim.lease)
            self.store.checkpoint(claim.lease)
            observed = self.program_adapter.review(self, claim, candidate,
                                                   correlation_id=transmission.correlation_id)
            if not isinstance(observed, ProgramReview):
                raise SupervisorError("program:typed_review_required")
            # The store admits only the one-use capability carried by this
            # invocation; persisted verdict text is not positive authority.
            self.store.record_generation_review(claim.lease, observed)
        except Exception as exc:
            if isinstance(exc, StoreError) and str(exc) == "program:run_stopping":
                raise
            if isinstance(exc, StoreError) and not str(exc).startswith(("program:", "evidence:")):
                raise
            current = self.store.task(claim.lease.task_id)
            if (current.status is not TaskStatus.REVIEW_WAIT
                    or current.active_attempt_id != claim.lease.attempt_id
                    or current.lease_epoch != claim.lease.epoch
                    or current.run_epoch != claim.lease.run_epoch):
                raise
            try:
                interrupted = self.program_adapter.interrupt()
            except (WorkError, OSError):
                interrupted = False
            reason = _component_reason("program.review_unavailable", exc)
            if not interrupted:
                reason = "program.process_cleanup_unknown"
            self.store.fail_generation_review(claim.lease, reason, fingerprint=digest_json({
                "review": reason, "candidate": current.candidate_digest}))

    def _review_failure(self, claim, reason, fingerprint):
        verdict = ReviewVerdict("inconclusive", self.store.task(claim.lease.task_id).candidate_digest,
            "review-transport", "unavailable", "sha256:" + "0" * 64,
            "sha256:" + "0" * 64, reason[:160])
        self.store.resolve_review_unavailable(claim.lease, verdict, fingerprint=fingerprint)

    def execute_once(self, run=None):
        self.binding.verify()
        if self._run is None:
            self.start()
        if run is not None and run != self._run:
            raise SupervisorError("run:argument_not_owned")
        run = self._run
        state = self.store.introspect()
        if state["status"] != "active" or state["control_action"] == "stop":
            return False
        claim = self.store.claim(run)
        if claim is None:
            return False
        port = FileObservationPort(self.binding, processes=self.processes,
            worker_observed=lambda identity: self.store.record_worker(claim.lease, identity))
        stage, before = "claim", {}
        if claim.task.status is TaskStatus.REVIEW_WAIT and (
                self.program_adapter is not None or claim.attempt.result_json is not None):
            stage = "review"
            self._review_candidate(claim, port)
            return True
        try:
            if self.store.introspect()["status"] != "active":
                return False
            self.policy.validate_intent(claim.task.intent)
            self.store.mark_intent_validated(claim.lease, claim.task.intent)
            before = port.snapshot(claim.task.intent.evidence_paths)
            self.store.prepare_execution(claim.lease, before)
            stage = "execute"
            request = ExecutionRequest(claim.lease, claim.attempt, claim.task.intent, self.binding,
                                       execution_number=claim.task.attempts)
            self.store.checkpoint(claim.lease)
            if self.program_adapter is not None:
                from .nextgen_program_store import GenerationExecution, GenerationNonpass
                execution = self.program_adapter.generate(self, claim)
                if isinstance(execution, GenerationNonpass):
                    self.store.record_generation_nonpass(claim.lease, execution)
                    return True
                if not isinstance(execution, GenerationExecution):
                    raise SupervisorError("program:typed_candidate_required")
                candidate = self.store.generation_candidate(claim.lease)
                if candidate != execution.candidate:
                    raise SupervisorError("program:candidate_observation_mismatch")
                result = None
            else:
                result = self.executor.execute(request, port=port) if self.executor is not None else _Unavailable().execute(request, port=port)
            if self.program_adapter is None:
                if not isinstance(result, ExecutionResult):
                    raise SupervisorError("executor:typed_result_required")
                if not self._cleanup_attempt(claim.lease):
                    raise SupervisorError("process:cleanup_unknown")
                if result.evidence is not None:
                    self.store.record_worker(claim.lease, result.evidence.identity)
                current = {effect.path: port.observation(effect.path, effect.before_sha256)
                           for effect in (result.evidence.edits if result.evidence else ())}
                self.store.observe_execution(claim.lease, result, before=before, current=current)
            stage = "review"
            if self.program_adapter is not None or result.status == "candidate_ready":
                self._review_candidate(claim, port)
        except StoreError as exc:
            if str(exc).startswith(("store:", "run:", "attempt:stale", "attempt:owner",
                                    "intent:", "review:", "tail:")):
                if stage == "execute" and not self._cleanup_attempt(claim.lease):
                    raise SupervisorError("process:cleanup_unknown") from exc
                raise
            try:
                self._execution_failure(claim, run, stage, before, exc)
            finally:
                if stage == "execute" and not self._cleanup_attempt(claim.lease):
                    raise SupervisorError("process:cleanup_unknown") from exc
        except (SupervisorError, PolicyError, WorkError, OSError, TypeError) as exc:
            try:
                interrupted = self.program_adapter.interrupt() if self.program_adapter is not None else True
                if not interrupted:
                    raise SupervisorError("program:process_cleanup_unknown")
                self._execution_failure(claim, run, stage, before, exc)
            finally:
                if stage == "execute" and not self._cleanup_attempt(claim.lease):
                    raise SupervisorError("process:cleanup_unknown") from exc
        return True

    def _execution_failure(self, claim, run, stage, before, exc):
        if stage == "review":
            raise exc
        reason = _component_reason("attempt.component_unavailable", exc)
        if self.program_adapter is not None:
            self.store.fail_generation(claim.lease, reason)
            return
        fingerprint = digest_json({"component": reason, "intent": claim.task.intent.intent_digest})
        attempt = self.store.attempts(claim.lease.task_id)[-1]
        if attempt.attempt_id != claim.lease.attempt_id:
            raise SupervisorError("attempt:stale_or_wrong_task")
        # Prior to dispatch there is no worker/tool outcome to claim or hide.
        # Once dispatch begins, even an adapter exception has UNKNOWN outcome.
        if stage == "claim" and attempt.worker is None:
            self.store.fail_before_tool(claim.lease, reason)
        else:
            result = ExecutionResult("unknown", claim.lease.attempt_id, run.run_id,
                claim.lease.epoch, 1, 1, evidence=None, reason=reason, failure_fingerprint=fingerprint)
            self.store.observe_execution(claim.lease, result, before=before, current={})

    def _cleanup_attempt(self, lease):
        """Cleanly stop a dispatched worker; never treat a stale fence as exit."""
        attempts = self.store.attempts(lease.task_id)
        attempt = next((item for item in attempts if item.attempt_id == lease.attempt_id), None)
        if attempt is None or attempt.worker is None:
            return True
        grace = WorkIntent.from_dict(load_json_object(attempt.intent_json)).stop.cancel_grace_seconds
        return self.processes.cleanup({"owner": None, "workers": [attempt.worker]},
                                      timeout_seconds=grace)

    def stop(self):
        targets = self.store.cleanup_targets()
        self.store.control(self.binding.program_id, "stop", command_id="cli.stop")
        if self.program_adapter is not None:
            # Wake the in-process owner as well as killing durably registered
            # child groups. A separate CLI stop uses the latter path.
            self.program_adapter.cancel.request("interrupt", reason="parent_stop")
        registry = self.store.introspect()["run"]
        # A live local owner is never signalled as part of this process's group;
        # without verified external ownership its disposition remains UNKNOWN.
        confirmed = self.processes.cleanup(targets, timeout_seconds=2.0)
        disposition = (self.store.record_cleanup(registry["run_id"], registry["epoch"], confirmed=confirmed)
                       if registry["run_id"] is not None else ("confirmed" if confirmed else "unknown"))
        return {"stop_requested": True, "stopped": disposition == "confirmed",
                "cleanup": disposition}

    def close(self):
        if self._run is not None:
            state = self.store.introspect()["run"]
            if state["run_id"] == self._run.run_id:
                self.store.registry(self._run, RunStatus.RELEASED)
            self._run = None

    def run_bounds(self, cycles=1, *, resume=False):
        if type(cycles) is not int or not 1 <= cycles <= 64:
            raise SupervisorError("cycles:out_of_bounds")
        results = []
        try:
            for _ in range(cycles):
                self._run = self.store.renew_run(self._run, seconds=3600) if self._run is not None else self.start(resume=resume)
                selected = self.execute_once()
                results.append(selected)
                if self.store.introspect()["status"] != "active":
                    break
                if not selected:
                    break
                tasks = self.store.tasks()
                pending = [task for task in tasks if task.status in
                           (TaskStatus.QUEUED, TaskStatus.RETRY_WAIT, TaskStatus.REVIEW_WAIT)]
                if not pending:
                    break
                delays = [max(0, task.not_before_wall_seconds - self.store.clock())
                          for task in pending if task.status is TaskStatus.RETRY_WAIT]
                delay = min(delays, default=0)
                BoundedWaitPort(self.store).wait(self.store.event_position(), min(1.0, delay))
        finally:
            self.close()
        result = {"cycles": sum(results), "iterations": len(results),
                "tasks": [task.to_dict() for task in self.store.tasks()],
                "selected": sum(results), "integrated": False}
        if self._cleanup_state is not None:
            result["recovered_cleanup"] = self._cleanup_state
        return result


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise SupervisorError("cli:" + message[:240])


def _parser(existing=None):
    parser = existing if existing is not None else Parser(prog="nextgen")
    parser.set_defaults(program_adapter=None)
    root = parser.add_mutually_exclusive_group(required=True)
    root.add_argument("--fixture-root")
    root.add_argument("--root")
    parser.add_argument("--state-dir")
    parser.add_argument("--config", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("start")
    commands.add_parser("status")
    investigate = commands.add_parser("investigate-once")
    investigate.add_argument(
        "--seconds", type=float, default=5.0,
        help="registered-child execution bound only; parent/Git verification and teardown use separate native bounds",
    )
    conformance = commands.add_parser(
        "conformance-once",
        help="measure serial vs ordered one/two-worker sealed-structure and digest conformance; no providers",
    )
    conformance.add_argument(
        "--workers", type=int, choices=(1, 2), default=2,
        help="maximum admitted comparison threads; serial baseline always uses one",
    )
    conformance.add_argument(
        "--seconds", type=float, default=5.0,
        help="absolute per-phase worker budget (0.05..30), including starts and bounded joins",
    )
    conformance.add_argument(
        "--verify",
        help="private evidence-relative prior canonical report; verifies offline and grants no provider authority",
    )
    stop = commands.add_parser("stop")
    stop.set_defaults(program_adapter=None)
    stop.add_argument("--program-adapter", choices=("local-deterministic-program",),
                      help="explicit local fixture; no provider discovery or root authority")
    run = commands.add_parser("run-once")
    run.set_defaults(program_adapter=None)
    run.add_argument("--cycles", type=int, default=1)
    run.add_argument("--resume", action="store_true")
    run.add_argument("--program-adapter", choices=("local-deterministic-program",),
                     help="explicit local fixture; no provider discovery or root authority")
    return parser


def register_nextgen(sub):
    _parser(sub.add_parser("nextgen", description="Explicitly configured bounded NextGen supervisor"))


def _flatten(args):
    argv = ["nextgen"]
    for key in ("fixture_root", "root", "state_dir", "config"):
        value = getattr(args, key, None)
        if value is not None:
            argv.extend(("--" + key.replace("_", "-"), value))
    argv.append(args.command)
    if args.command == "run-once":
        argv.extend(("--cycles", str(args.cycles)))
        if args.resume:
            argv.append("--resume")
    if args.command == "investigate-once":
        argv.extend(("--seconds", str(args.seconds)))
    if args.command == "conformance-once":
        argv.extend(("--workers", str(args.workers), "--seconds", str(args.seconds)))
        if args.verify is not None:
            argv.extend(("--verify", args.verify))
    if args.command in ("run-once", "stop") and args.program_adapter is not None:
        argv.extend(("--program-adapter", args.program_adapter))
    return argv


def handle_nextgen(args, ctx):
    return nextgen_cli(_flatten(args), environ=ctx.environ, stdout=ctx.stdout, stderr=ctx.stderr)


def _dispatch(args, environ):
    # An argv --root is never an authority grant. The trusted parent must use
    # the explicit RootBinding/ProgramRunner constructor for a real worktree.
    if args.root is not None:
        raise PolicyError("root:prebound_adapter_required")
    binding = bind_fixture_root(args.fixture_root, environ=environ)
    if args.command in ("investigate-once", "conformance-once"):
        manifest = Path(args.config)
        try:
            if manifest.is_absolute():
                if manifest.resolve(strict=False) != manifest:
                    raise PolicyError("investigation:manifest_root")
                manifest = manifest.relative_to(binding.path)
        except (ValueError, OSError) as exc:
            raise PolicyError("investigation:manifest_root") from exc
        if args.command == "investigate-once":
            from .nextgen_investigation import investigate_once
            try:
                return investigate_once(binding, manifest.as_posix(), seconds=args.seconds)
            except RecursionError:
                raise WorkError("investigation:depth_exceeded") from None
        from .nextgen_conformance import conformance_once
        verify = None if args.verify is None else Path(args.verify)
        try:
            if verify is not None and verify.is_absolute():
                if verify.resolve(strict=False) != verify:
                    raise PolicyError("conformance:report_root")
                verify = verify.relative_to(binding.path)
        except (ValueError, OSError) as exc:
            raise PolicyError("conformance:report_root") from exc
        try:
            return conformance_once(binding, manifest.as_posix(), workers=args.workers,
                                    seconds=args.seconds,
                                    verify_path=None if verify is None else verify.as_posix())
        except RecursionError:
            raise WorkError("conformance:depth_exceeded") from None
    config = load_fixture_config(args.config, binding)
    if args.program_adapter is None:
        if config.fixture_mode != FIXTURE_MODE:
            raise PolicyError("program:explicit_adapter_required")
    elif config.fixture_mode != "deterministic-composition-v1":
        raise PolicyError("program:explicit_fixture_mode_required")
    if args.state_dir is None:
        raise SupervisorError("cli:state_dir_required")
    state = Path(args.state_dir)
    if not state.is_absolute() or state.exists() and not state.is_dir():
        raise PolicyError("state:invalid_directory")
    with NextGenStore(state) as store:
        if args.command == "stop":
            try:
                store.initialize(binding, config.policy, config.tasks, config.config_digest)
            except StoreError as exc:
                # Replay fences an expired authority. Stopping remains necessary
                # to terminate its already-recorded processes, not to accept work.
                if str(exc) != "run:lease_expired":
                    raise
            store.control(binding.program_id, "stop", command_id="cli.stop")
            registry = store.introspect()["run"]
            confirmed = ProcessIdentityPort().cleanup(store.cleanup_targets())
            disposition = (store.record_cleanup(registry["run_id"], registry["epoch"], confirmed=confirmed)
                           if registry["run_id"] is not None else ("confirmed" if confirmed else "unknown"))
            return {"command": "stop", "stop_requested": True,
                    "stopped": disposition == "confirmed", "cleanup": disposition, "status": store.status()}
        if args.command == "status":
            return {"command": "status", "status": store.status()}
        if args.program_adapter is None:
            runner = ProgramRunner(binding, config.policy, config.tasks, config.config_digest,
                executor=DeterministicFixtureExecutor(environ=environ),
                reviewer=DeterministicFixtureReviewer(), store=store)
        else:
            runner = ProgramRunner.trusted_fixture(binding, config.policy, config.tasks,
                                                config.config_digest, store=store)
        # The runner owns intake replay so explicit resume alone can continue
        # after validating the exact durable expiry fence.
        if args.command == "start":
            runner.start()
            runner.close()
            return {"command": "start", "durable_started": True, "persistent_service": False,
                    "executor": "not-started", "status": store.status()}
        result = runner.run_bounds(args.cycles, resume=args.resume)
        return {"command": "run-once", "mode": config.fixture_mode, **result}



def nextgen_cli(argv, cwd=None, environ=None, stdout=None, stderr=None):
    """Direct seam for ``nextgen ARGS...``; no normal Harness/provider config.

    ``cwd``, ``environ`` and both streams are injectable for the parent/tests.
    Only a leading ``nextgen`` is accepted; no implicit run-once or raw dispatch.
    """
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        argv = tuple(argv)
        if not argv or not all(isinstance(value, str) for value in argv):
            raise SupervisorError("cli:invalid_argv")
        if cwd is not None:
            # Resolve only the supplied arguments. Never mutate process cwd.
            base = Path(cwd)
            if not base.is_absolute() or not base.is_dir() or base.is_symlink():
                raise SupervisorError("cli:cwd")
            base = base.resolve(strict=True)
            supplied = list(argv)
            for index, value in enumerate(supplied[:-1]):
                if value in ("--fixture-root", "--root", "--state-dir", "--config", "--verify"):
                    supplied[index + 1] = str((base / supplied[index + 1]).resolve(strict=False))
            argv = tuple(supplied)
        if argv[0] != "nextgen":
            raise SupervisorError("cli:leading_nextgen_required")
        args = _parser().parse_args(list(argv[1:]))
        print(canonical_json(_dispatch(args, os.environ if environ is None else environ)), file=stdout)
        return 0
    except (WorkError, OSError, ValueError, TypeError) as exc:
        print(canonical_json({"error": str(exc)[:300]}), file=stderr)
        return 2


def reconcile_outbox(store, port, *, wait=None, limit=8, timeout_seconds=1):
    """At-least-once delivery with explicit ACK/UNKNOWN reconciliation."""
    if type(limit) is not int or not 1 <= limit <= 32:
        raise SupervisorError("outbox:limit")
    if type(timeout_seconds) not in (int, float) or not 0 <= timeout_seconds <= 15:
        raise SupervisorError("outbox:wait_bound")
    results = []
    position = store.event_position()
    for initial in store.outbox()[:limit]:
        if store.clock() < initial.not_before_wall_seconds:
            continue
        if initial.status == "unknown" and hasattr(port, "delivery_acknowledged"):
            try:
                acknowledged = port.delivery_acknowledged(initial)
            except (OSError, TimeoutError):
                acknowledged = False
            if acknowledged is True:
                results.append(store.observe_delivery(initial.delivery_id, "acknowledged"))
                continue
            (wait if wait is not None else BoundedWaitPort(store)).wait(position, timeout_seconds)
        delivery = store.begin_delivery(initial.delivery_id)
        try:
            outcome = port.deliver(delivery, port=wait if wait is not None else BoundedWaitPort(store))
        except (OSError, TimeoutError):
            outcome = "unknown"
        if outcome not in ("acknowledged", "unknown", "duplicate_skip"):
            raise SupervisorError("outbox:typed_observation_required")
        results.append(store.observe_delivery(delivery.delivery_id, outcome))
        position = store.event_position()
    return results


PLUGINS = (CliPlugin(name="nextgen", register=register_nextgen, handler=handle_nextgen,
                     needs_config=False, internal=False,
                     help_text="owner-configured bounded NextGen experiment"),)

__all__ = ["BoundedWaitPort", "DeterministicFixtureExecutor", "DeterministicFixtureReviewer",
           "DeliveryPort", "ExecutionRequest", "Executor", "FileObservationPort", "PLUGINS",
           "ProcessIdentityPort", "ProgramRunner", "ReviewRequest", "Reviewer", "SupervisorError",
           "handle_nextgen", "nextgen_cli", "reconcile_outbox", "register_nextgen"]
