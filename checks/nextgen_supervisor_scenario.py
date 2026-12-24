#!/usr/bin/env python3
"""Experimental NextGen fixture: actual kill/restart, not service activation.

This standalone verification owns one private temporary Git fixture. It never
uses normal Harness/provider configuration or performs integration. The held
executor waits on a bounded gate; its supervisor is really killed before it
can report any candidate. Recovery must then execute a distinct, reviewed
attempt. There is no LLM or autonomous worker in this check.
"""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / "harness" / "src"))

from sqwidix.nextgen_policy import FIXTURE_MODE, NextGenPolicy, bind_fixture_root, load_fixture_config
from sqwidix.nextgen_store import NextGenStore
from sqwidix.nextgen_supervisor import (
    DeterministicFixtureExecutor, DeterministicFixtureReviewer,
    ProcessIdentityPort, ProgramRunner, reconcile_outbox,
)
from sqwidix.nextgen_work import (
    AttemptBudget, AttemptLease, ExecutionResult, OwnerGrant, ProcessIdentity,
    RetryPolicy, StopSemantics, TaskStatus, WorkIntent, canonical_json,
)



def fixture(root: Path) -> tuple[Path, dict]:
    """Seed an explicitly marked root, with exactly one human fixture owner."""
    root.mkdir(mode=0o700)
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(root), *args], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={"PATH": os.environ["PATH"], "HOME": os.devnull,
                 "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
            timeout=15).stdout.strip()
    git("init", "-q")
    git("checkout", "-q", "-b", "impl/nextgen-fixture-scenario")
    git("config", "user.name", "NextGen temporary fixture")
    git("config", "user.email", "fixture.invalid@localhost")
    (root / "README.md").write_text("Private bounded NextGen fixture.\n", encoding="utf-8")
    git("add", "--", "README.md")
    git("commit", "-qm", "Private fixture base")
    bound_root = str(root.resolve())
    (root / ".nextgen-fixture-root.json").write_text(canonical_json({
        "schema_version": 1, "program_id": "fixture-scenario", "fixture": True,
        "root": bound_root}), encoding="utf-8")
    selected = {"target": "scenario/result.txt", "content": "observed second attempt\n",
                "outcomes": ["candidate_ready", "candidate_ready"]}
    grant = OwnerGrant("fixture-scenario", "fixture-grant", 1,
        "fixture:out-of-band-owner-approval", ("fixture.process",),
        ("deterministic-fixture",), ("scenario/result.txt",))
    task = WorkIntent(program_id="fixture-scenario", task_id="scenario-task",
        stable_task_key="scenario-task", title="Held real process and restart",
        source_ref="fixture:scenario", parent_id=None, parent_attempt_id=None,
        branch="impl/nextgen-fixture-scenario", worktree=".", session_id="scenario-session",
        grant=grant, owner_id="human:scenario", selected_action="fixture.process",
        selected_input_json=canonical_json(selected), owned_paths=("scenario/result.txt",),
        tools=("deterministic-fixture",), parent_base_sha=git("rev-parse", "HEAD"),
        evidence_paths=("scenario/result.txt",), budget=AttemptBudget(120, 8, 8),
        retry=RetryPolicy(2, 0), stop=StopSemantics(), accepted_intent=True, fixture=True)
    return root / "scenario.fixture.json", {
        "schema_version": 1, "mode": FIXTURE_MODE, "fixture": True,
        "program_id": "fixture-scenario", "grant": grant.to_dict(),
        "tasks": [task.to_dict()]}


_CHILD = r'''
import os
from pathlib import Path
import subprocess
import sys
import time
sys.path.insert(0, sys.argv[3])
from sqwidix.nextgen_policy import load_fixture_config, bind_fixture_root
from sqwidix.nextgen_store import NextGenStore
from sqwidix.nextgen_supervisor import DeterministicFixtureExecutor, DeterministicFixtureReviewer, ProgramRunner

# Child discovery is explicitly this checkout's source, never ambient config.
class HeldWaiter:
    def __init__(self, child): self.child = child
    def communicate(self, data, timeout):
        end = time.monotonic() + 45
        while time.monotonic() < end:
            time.sleep(0.02)
        raise subprocess.TimeoutExpired(self.child.args, timeout)

config = load_fixture_config(Path(sys.argv[1]), bind_fixture_root(Path(sys.argv[2]) / "root"))
root = Path(sys.argv[2])
with NextGenStore(root / "state") as store:
    runner = ProgramRunner(config.binding, config.policy, config.tasks,
        config.config_digest, executor=DeterministicFixtureExecutor(
            environ={"PATH": os.environ["PATH"]}, waiter_factory=HeldWaiter),
        reviewer=DeterministicFixtureReviewer(), store=store)
    result = runner.run_bounds(8)
    print(result)
'''


class _LoopbackHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > 65536:
            self.send_error(400)
            return
        payload = json.loads(self.rfile.read(length))
        body = canonical_json({"idempotency_key": payload.get("idempotency_key")}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_args):
        pass


class LoopbackRecipient:
    def __init__(self, server):
        self.port = server.server_address[1]
        self.calls = 0
    def delivery_acknowledged(self, _delivery):
        return False
    def deliver(self, delivery, *, port):
        # No provider data: this loopback serves only deterministic outbox bytes.
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            connection.request("POST", "/fixture-outbox", body=canonical_json({
                "delivery_id": delivery.delivery_id,
                "idempotency_key": delivery.idempotency_key,
                "payload": delivery.payload}).encode(),
                headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            body = response.read(4097)
            if response.status == 200 and len(body) <= 4096:
                ack = json.loads(body)
                if ack == {"idempotency_key": delivery.idempotency_key}:
                    self.calls += 1
                    return "acknowledged"
            return "unknown"
        finally:
            connection.close()


def waiting_worker(store: NextGenStore, task_id: str, child: subprocess.Popen):
    end = time.monotonic() + 20
    while time.monotonic() < end:
        attempts = store.attempts(task_id)
        if attempts and attempts[-1].worker is not None:
            for attempt in attempts:
                print(canonical_json({"task": store.task(task_id).status.value,
                    "active": store.task(task_id).active_attempt_id,
                    "attempt": attempt.number, "phase": attempt.status.value,
                    "worker": attempt.worker.to_dict() if attempt.worker else None}), file=sys.stderr)
            return attempts[-1]
        if child.poll() is not None:
            raise AssertionError("early bounded fixture exit: " + child.stderr.read(4096))
        time.sleep(0.02)
    raise AssertionError("no persisted real worker PID/start_identity before timeout")


def main() -> int:
    isolated = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C.UTF-8"}
    with tempfile.TemporaryDirectory(prefix="nextgen-fixture-scenario-") as temporary:
        private = Path(temporary)
        private.chmod(0o700)
        home = private / "home"
        home.mkdir(mode=0o700)
        config_path, fixture_data = fixture(private / "root")
        config_path.write_text(canonical_json(fixture_data), encoding="utf-8")
        root = (private / "root").resolve()
        (root / "scenario").mkdir(mode=0o700)
        result_path = root / "scenario" / "result.txt"
        assert not result_path.exists(), "tool ran before the accepted-intent checkpoint"
        config_path.chmod(0o600)
        child_env = dict(isolated, HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
                         GIT_CONFIG_GLOBAL=os.devnull, PYTHONDONTWRITEBYTECODE="1",
                         PYTHONPATH=str(REPOSITORY / "harness" / "src"))
        child = None
        try:
            with NextGenStore(private / "state") as before:
                process = subprocess.Popen([sys.executable, "-I", "-c", _CHILD,
                    str(config_path), str(private), str(REPOSITORY / "harness" / "src")], cwd=str(root), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=child_env,
                    start_new_session=True)
                child = process
                held = waiting_worker(before, "scenario-task", child)
                registry = before.introspect()["run"]
                assert registry["run_id"] and registry["status"] == "active"
                assert held.worker is not None and ProcessIdentityPort().alive(held.worker)
                assert held.started_wall_seconds > 0
                old_lease = AttemptLease(held.task_id, held.attempt_id, held.lease_epoch,
                    held.run_id, held.run_epoch, held.task_revision)
                old_run_id, old_run_epoch = held.run_id, held.run_epoch
                worker_identity = held.worker
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)
                child.stderr.close()
                child = None
                deadline = time.monotonic() + 5
                while ProcessIdentityPort().alive(worker_identity):
                    assert time.monotonic() < deadline, "killed worker identity remained live beyond bounded reap interval"
                    time.sleep(0.01)
                assert not ProcessIdentityPort().alive(worker_identity), "fixture child survived process-group kill"
                assert not ProcessIdentityPort().alive(ProcessIdentity.from_dict(json.loads(registry["owner_json"])))
                assert not result_path.exists(), "the killed, blocked child cannot report a completion"

            with NextGenStore(private / "state") as store:
                try:
                    store.record_worker(old_lease, worker_identity)
                except Exception as exc:
                    assert str(exc).startswith("run:"), str(exc)
                else:
                    raise AssertionError("killed old run retained write authority")
                config = load_fixture_config(config_path, bind_fixture_root(root))
                runner = ProgramRunner(config.binding, config.policy, config.tasks,
                    config.config_digest,
                    executor=DeterministicFixtureExecutor(environ=isolated),
                    reviewer=DeterministicFixtureReviewer(), store=store)
                runner.start(resume=True)
                recovered_ids = [event for event in store.events() if event["kind"] == "task.backoff"
                    and (event["task_id"] == "scenario-task")]
                assert any(event["payload"]["reason"] == "recovery.interrupted" for event in recovered_ids)
                bounded = runner.run_bounds(4)
                task = store.task("scenario-task")
                attempts = store.attempts(task.task_id)
                assert task.status is TaskStatus.REVIEWED
                assert len(attempts) == 2 and attempts[-1].parent_attempt_id == attempts[0].attempt_id
                assert attempts[-1].run_id != old_run_id
                assert attempts[-1].run_epoch > old_run_epoch
                assert attempts[-1].worker and attempts[-1].worker.pid != worker_identity.pid
                assert result_path.read_text(encoding="utf-8") == "observed second attempt\n"
                observed = ExecutionResult.from_dict(json.loads(attempts[-1].result_json))
                assert observed.evidence is not None
                assert observed.evidence.waiter_observed_exit
                assert observed.evidence.exit_code == 0
                idle = runner.run_bounds(2)
                assert idle["selected"] == 0
                server = HTTPServer(("127.0.0.1", 0), _LoopbackHandler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    recipient = LoopbackRecipient(server)
                    deliveries = reconcile_outbox(store, recipient, limit=2, timeout_seconds=0)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)
                assert len(deliveries) == 1 and deliveries[0].status == "sent"
                assert recipient.calls == 1
                assert store.status()["integrated"] is False
                evidence = {
                    "schema_version": 1, "result": "pass",
                    "mode": "deterministic-fixture-only", "real_child_processes": True,
                    "killed_supervisor": True, "worker_terminated": True,
                    "old_run_fenced": True, "unknown_outcome": "recovery.interrupted",
                    "new_attempt": attempts[-1].attempt_id, "new_run": attempts[-1].run_id,
                    "attempt_count": len(attempts), "reviewed_not_integrated": True,
                    "file_sha256": observed.evidence.edits[0].after_sha256,
                    "outbox": "sent-once-loopback", "provider_calls": 0,
                    "selected_after_terminal": idle["selected"], "supervisor_cycles": bounded["cycles"],
                }
                print(canonical_json(evidence))
        finally:
            if child is not None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=5)
            if child is not None and child.stderr is not None:
                child.stderr.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
