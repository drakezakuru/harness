#!/usr/bin/env python3
"""Real public-CLI detached candidate and interrupted review recovery fixture.

This check creates only private Git fixtures and local deterministic model
routes. No provider credentials, shared checkout, service, or integration is
used. A reviewer is really stopped, its public CLI owner killed, and only its
recorded process group reaped. Recovery must preserve the detached commit while
starting two fresh reviewer processes; it must not rebuild or edit the parent.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / "harness" / "src"))

from sqwidix.nextgen_policy import FIXTURE_MARKER
from sqwidix.nextgen_program_store import CandidateRef, ComponentObservation, GenerationExecution, GenerationReview
from sqwidix.nextgen_store import NextGenStore, StoreError
from sqwidix.nextgen_supervisor import ProcessIdentityPort
from sqwidix.nextgen_work import (
    AttemptBudget, AttemptLease, OwnerGrant, RetryPolicy, StopSemantics,
    TaskStatus, WorkIntent, canonical_json, digest_json,
)


def git(root: Path, *args: str) -> str:
    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C.UTF-8",
                   "HOME": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_TERMINAL_PROMPT": "0"}
    result = subprocess.run(["git", "-C", str(root), *args], env=environment,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=15, check=False)
    assert result.returncode == 0, (args, result.stderr[-512:])
    return result.stdout.strip()


def private_fixture(parent: Path, suffix: str, environment: dict[str, str], *, steps: int = 4) -> dict[str, object]:
    root = parent / (suffix + " root")
    root.mkdir(mode=0o700)
    branch = "impl/nextgen-fixture-composition-" + suffix
    git(root, "init", "-q", "-b", branch)
    root.joinpath("docs").mkdir(mode=0o700)
    root.joinpath("README.md").write_text("Private detached composition CLI fixture.\n", encoding="utf-8")
    root.joinpath(FIXTURE_MARKER).write_text(canonical_json({"schema_version": 1,
        "program_id": "cli-composition-" + suffix, "root": str(root), "fixture": True}), encoding="utf-8")
    git(root, "add", "--", "README.md", FIXTURE_MARKER)
    git(root, "-c", "user.name=NextGen private CLI fixture", "-c", "user.email=fixture.invalid@localhost",
        "commit", "-qm", "Private composition base")
    base = git(root, "rev-parse", "HEAD")
    grant = OwnerGrant("cli-composition-" + suffix, "fixture-cli-grant", 1,
        "fixture:out-of-band-owner-approval", ("fixture.process",),
        ("deterministic-fixture",), ("docs/**", "fixtures/**", FIXTURE_MARKER))
    content = "detached fixture candidate\n"
    intent = WorkIntent(program_id=grant.program_id, task_id=suffix + "-task",
        stable_task_key=suffix + "-task", title="Real CLI detached composition",
        source_ref="fixture:bounded-cli", parent_id=None, parent_attempt_id=None,
        branch=branch, worktree=".", session_id="fixture-cli-" + suffix, grant=grant,
        owner_id="human:fixture-cli", selected_action="fixture.process",
        selected_input_json=canonical_json({"target": "docs/candidate.txt", "content": content}),
        owned_paths=("docs/candidate.txt",), tools=("deterministic-fixture",),
        parent_base_sha=base, evidence_paths=("docs/candidate.txt",),
        budget=AttemptBudget(45.0, steps, 2), retry=RetryPolicy(1, 0),
        stop=StopSemantics(cancel_grace_seconds=0.1, pause_between_attempts=False),
        accepted_intent=True, fixture=True)
    config = parent / (suffix + "-composition.json")
    config.write_text(canonical_json({"schema_version": 1,
        "mode": "deterministic-composition-v1", "fixture": True,
        "program_id": grant.program_id, "grant": grant.to_dict(), "tasks": [intent.to_dict()]}), encoding="utf-8")
    config.chmod(0o600)
    state = parent / (suffix + "-state")
    arguments = [sys.executable, "-m", "sqwidix.cli", "nextgen", "--fixture-root", str(root),
        "--state-dir", str(state), "--config", str(config)]
    return {"root": root, "base": base, "state": state, "task": intent.task_id,
            "config": config, "arguments": arguments, "environment": environment, "content": content}


def public_cli(fixture: dict[str, object], *extra: str, expect: int = 0) -> dict:
    arguments = [*fixture["arguments"], *extra]
    result = subprocess.run(arguments, cwd=REPOSITORY, env=fixture["environment"], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=75, check=False)
    assert result.returncode == expect, (result.returncode, result.stdout[-512:], result.stderr[-1024:])
    stream = result.stdout if expect == 0 else result.stderr
    payload = json.loads(stream)
    assert len(stream.splitlines()) == 1
    if expect == 0:
        assert result.stderr == "", result.stderr[-1024:]
    return payload


def lease_for(store: NextGenStore, task_id: str) -> AttemptLease:
    attempt = store.attempts(task_id)[-1]
    return AttemptLease(task_id, attempt.attempt_id, attempt.lease_epoch,
                        attempt.run_id, attempt.run_epoch, attempt.task_revision)


def saved_evidence(store: NextGenStore, task_id: str):
    lease = lease_for(store, task_id)
    records = store.program().records(lease)
    generated = [GenerationExecution.from_dict(item["record"]) for item in records if item["kind"] == "candidate"]
    review_rows = [item for item in records if item["kind"] == "reviewed"]
    reviewed = [GenerationReview.from_dict(item["record"]) for item in review_rows]
    assert len(generated) == len(reviewed) == len(review_rows) == 1
    # A restart retains the original attempt/builder identity but performs its
    # review under a newly fenced run. Use that committed lease, not the
    # original attempt's run columns, for the recovery lineage witness.
    committed_lease = AttemptLease(**review_rows[0]["lease"])
    assert (committed_lease.task_id, committed_lease.attempt_id) == (lease.task_id, lease.attempt_id)
    assert reviewed[0].review_spec["parent_correlation_id"] == digest_json({
        "attempt": committed_lease.attempt_id, "run": committed_lease.run_id,
        "epoch": committed_lease.epoch, "task": committed_lease.task_id})
    store._reopen_generation(generated[0])
    # Persisted accepted evidence is intentionally not a fresh parent grant.
    # Only an in-memory call-scoped admission can reach the positive handoff.
    try:
        store._reopen_review(committed_lease, reviewed[0])
    except StoreError as exc:
        assert str(exc) == "program:parent_admission_required"
    else:
        raise AssertionError("a persisted accepted receipt became positive authority")
    return committed_lease, records, generated[0], reviewed[0]


def assert_parent_unchanged(root: Path, base: str) -> None:
    assert git(root, "rev-parse", "HEAD") == base
    assert git(root, "status", "--porcelain") == ""
    assert not root.joinpath("docs", "candidate.txt").exists()


def successful_composition(private: Path, environment: dict[str, str]) -> dict:
    fixture = private_fixture(private, "accepted", environment)
    result = public_cli(fixture, "run-once", "--cycles", "1",
                        "--program-adapter", "local-deterministic-program")
    root, state, task = fixture["root"], fixture["state"], fixture["task"]
    assert result["command"] == "run-once" and result["mode"] == "deterministic-composition-v1"
    assert result["selected"] == 1 and result["integrated"] is False
    assert result["tasks"][0]["status"] == TaskStatus.REVIEWED.value
    with NextGenStore(state) as store:
        lease, _records, generated, reviewed = saved_evidence(store, task)
        assert reviewed.verdict == "accepted"
        reviewed_result = json.loads(Path(reviewed.result_path).read_bytes())
        sessions = {role: reviewed_result["attempts"][-1][role]["session_id"] for role in ("technical", "client")}
        assert len(set(sessions.values())) == 2
        components = {item.observation.component for item in generated.processes}
        assert components == {"builder"}
        roles = [item["record"]["observation"]["component"] for item in _records
                 if item["kind"] == "process" and "observation" in item["record"]]
        assert roles.count("technical") == roles.count("client") == 1
        identities = store.component_processes(lease.attempt_id)
        assert len(identities) == 3
        assert not any(ProcessIdentityPort().alive(identity) for identity in identities)
        assert store.outbox()[0].payload["integration"] == "pending-separate-integrator"
        before = canonical_json(store.outbox()[0].payload)
    assert_parent_unchanged(root, fixture["base"])
    terminal = public_cli(fixture, "run-once", "--cycles", "1",
                          "--program-adapter", "local-deterministic-program")
    assert terminal["selected"] == 0 and terminal["tasks"][0]["status"] == TaskStatus.REVIEWED.value
    with NextGenStore(state) as store:
        after = canonical_json(store.outbox()[0].payload)
        assert after == before and len(store.outbox()) == 1
    # Configuration and an explicitly requested adapter do not create root
    # authority. These failures must precede executor construction or dispatch.
    raw_arguments = [sys.executable, "-m", "sqwidix.cli", "nextgen", "--root", str(root),
        "--state-dir", str(private / "raw-root-state"), "--config", str(fixture["config"]),
        "run-once", "--program-adapter", "local-deterministic-program"]
    raw = subprocess.run(raw_arguments, cwd=REPOSITORY, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15, check=False)
    assert raw.returncode == 2 and json.loads(raw.stderr) == {"error": "root:prebound_adapter_required"}
    assert not (private / "raw-root-state").exists()
    no_adapter = private / "without-explicit-adapter-state"
    no_adapter_arguments = [sys.executable, "-m", "sqwidix.cli", "nextgen", "--fixture-root", str(root),
        "--state-dir", str(no_adapter), "--config", str(fixture["config"]), "run-once"]
    refused = subprocess.run(no_adapter_arguments, cwd=REPOSITORY, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15, check=False)
    assert refused.returncode == 2 and json.loads(refused.stderr) == {"error": "program:explicit_adapter_required"}
    assert not no_adapter.exists()
    assert_parent_unchanged(root, fixture["base"])
    return {"task": task, "attempt": lease.attempt_id, "candidate_sha": generated.candidate.candidate_sha,
            "review_sessions": sessions, "actual_children": len(identities), "terminal_replay_selected": 0,
            "raw_root_refused": True, "implicit_adapter_refused": True, "parent_head": fixture["base"],
            "integrated": False}


def _hold_interrupted_review(fixture: dict, environment: dict[str, str], disposition) -> dict:
    """Hold the real review, kill owner, then apply one explicit disposition.

    ``disposition`` runs before bounded fallback cleanup. Terminal public stop
    and interrupted-owner recovery intentionally use distinct fixtures.
    Every observed identity remains limited to its recorded process group.
    """
    root, state, task = fixture["root"], fixture["state"], fixture["task"]
    arguments = [*fixture["arguments"], "run-once", "--cycles", "1",
                 "--program-adapter", "local-deterministic-program"]
    child = subprocess.Popen(arguments, cwd=REPOSITORY, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    identities = []
    original_review_sessions = set()
    original_review_correlation = None
    original_sha = None
    held = None
    try:
        with NextGenStore(state) as observer:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                attempts = observer.attempts(task)
                if attempts and observer.task(task).status is TaskStatus.REVIEW_WAIT:
                    lease = lease_for(observer, task)
                    records = observer.program().records(lease)
                    candidates = [item["record"]["candidate"] for item in records if item["kind"] == "candidate"]
                    observations = [ComponentObservation.from_dict(item["record"])
                                    for item in records if item["kind"] == "process" and "identity" in item["record"]]
                    reviewers = [item for item in observations if item.component in {"technical", "client"}]
                    identities = observer.component_processes(attempts[-1].attempt_id)
                    if candidates and reviewers:
                        original_review_sessions = {item.request_id for item in reviewers}
                        original_review_correlation = reviewers[-1].correlation_id
                        original_sha = candidates[0]["candidate_sha"]
                        held = reviewers[-1].identity
                        assert ProcessIdentityPort().alive(held)
                        # Stop only the durable review identity. Then kill the
                        # CLI parent; no ordinary daemon-child completion can
                        # race this into a false restart claim.
                        os.kill(held.pid, signal.SIGSTOP)
                        break
                if child.poll() is not None:
                    raise AssertionError("public CLI finished before its review could be held: " + child.stderr.read(1024))
                time.sleep(0.002)
            assert held is not None and original_sha is not None, "no durable reviewer before bounded fixture timeout"
            assert not (root / "docs" / "candidate.txt").exists()
            os.kill(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
            assert child.returncode == -signal.SIGKILL
            assert observer.task(task).status is TaskStatus.REVIEW_WAIT
            assert observer.task(task).candidate_digest
            assert CandidateRef.from_dict(candidates[0]).parent_base_sha == fixture["base"]
        outcome = disposition({"fixture": fixture, "original_sha": original_sha,
                               "original_review_sessions": original_review_sessions,
                               "original_review_correlation": original_review_correlation,
                               "identities": identities})
        assert not any(ProcessIdentityPort().alive(identity) for identity in identities)
    finally:
        if child.poll() is None:
            os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        if identities and any(ProcessIdentityPort().alive(identity) for identity in identities):
            ProcessIdentityPort().cleanup({"owner": None, "workers": identities}, timeout_seconds=2.0)
        child.stdout.close()
        child.stderr.close()
    assert_parent_unchanged(root, fixture["base"])
    return {"killed_owner_exit": child.returncode, "outcome": outcome,
            "original_sha": original_sha, "original_review_sessions": original_review_sessions,
            "original_review_correlation": original_review_correlation}
def recovered_composition(private: Path, environment: dict[str, str]) -> dict:
    # This experiment recovers an interrupted owner, not a deliberate stop.
    # Two builder steps plus the interrupted pair and mandatory fresh pair.
    # The second pair must consume its own durable two-step reservation.
    fixture = private_fixture(private, "recovered", environment, steps=6)
    state, task = fixture["state"], fixture["task"]
    observed = _hold_interrupted_review(fixture, environment, lambda frame:
        ProcessIdentityPort().cleanup({"owner": None, "workers": frame["identities"]}, timeout_seconds=2.0))
    assert observed["outcome"] is True
    original_sha = observed["original_sha"]
    original_review_sessions = observed["original_review_sessions"]
    original_review_correlation = observed["original_review_correlation"]
    recovered = public_cli(fixture, "run-once", "--resume", "--cycles", "1",
                           "--program-adapter", "local-deterministic-program")
    assert recovered["selected"] == 1 and recovered["integrated"] is False
    assert recovered["tasks"][0]["status"] == TaskStatus.REVIEWED.value
    with NextGenStore(state) as store:
        lease, records, generated, reviewed = saved_evidence(store, task)
        expected_correlation = digest_json({"attempt": lease.attempt_id, "run": lease.run_id,
                                           "epoch": lease.epoch, "task": lease.task_id})
        assert reviewed.candidate.candidate_sha == original_sha
        assert reviewed.candidate.run_id != lease.run_id, "restart reused killed builder authority"
        result = json.loads(Path(reviewed.result_path).read_bytes())
        sessions = {item["session_id"] for item in
                    (result["attempts"][-1]["technical"], result["attempts"][-1]["client"])}
        assert len(sessions) == 2
        review_processes = [ComponentObservation.from_dict(item["record"]["observation"])
                            for item in records if item["kind"] == "process" and "observation" in item["record"]
                            and item["record"]["observation"]["component"] in {"technical", "client"}]
        assert len(review_processes) > len(original_review_sessions)
        assert original_review_sessions.isdisjoint(sessions), "a killed review session was reused"
        assert len([item for item in records if item["kind"] == "candidate"]) == 1, "restart rebuilt the candidate"
        reservations = [item["record"] for item in records if item["kind"] == "review_reserved"]
        assert len(reservations) == len({item["request_id"] for item in reservations}) == 2
        assert {item["correlation_id"] for item in reservations} == {
            original_review_correlation, expected_correlation}
        assert all(item["steps"] == 2 for item in reservations)
        generation_result = store._reopen_generation(generated)[1]
        assert generation_result["budget"]["steps_reported"] == 2
        assert store._composition_step_usage(lease, generated, generation_result) == 6
        assert len(store.outbox()) == 1
    assert original_review_correlation != expected_correlation
    assert_parent_unchanged(fixture["root"], fixture["base"])
    return {"task": task, "killed_owner_exit": observed["killed_owner_exit"], "same_candidate": True,
            "candidate_sha": original_sha, "candidate_records": 1, "fresh_review_sessions": True,
            "old_processes_reaped": True, "stopped_via_public_cli": False,
            "parent_head": fixture["base"], "integrated": False}


def stopped_composition(private: Path, environment: dict[str, str]) -> dict:
    # Deliberate stop is terminal for this fixture. Never require a fresh
    # review from this stopped state; the separate recovery fixture retains
    # the original resume and same-candidate proof.
    fixture = private_fixture(private, "stopped", environment)

    def public_stop(frame: dict) -> dict:
        stopped = public_cli(fixture, "stop", "--program-adapter", "local-deterministic-program")
        assert stopped["stop_requested"] is True
        assert stopped["stopped"] is True
        assert stopped["cleanup"] == "confirmed"
        program = stopped["status"]["program"]
        assert program["status"] == "stopped"
        assert program["control_command_id"] == "cli.stop"
        task = stopped["status"]["tasks"][0]
        assert task["status"] == TaskStatus.REVIEW_WAIT.value
        assert task["reason"] == "control.interrupted"
        return stopped

    observed = _hold_interrupted_review(fixture, environment, public_stop)
    return {"task": fixture["task"], "killed_owner_exit": observed["killed_owner_exit"],
            "candidate_sha": observed["original_sha"], "old_processes_reaped": True,
            "stopped_via_public_cli": True, "terminal_fixture": True,
            "program_status": "stopped", "control_command_id": "cli.stop",
            "review_wait_reason": "control.interrupted", "parent_head": fixture["base"],
            "integrated": False}



def main() -> int:
    with tempfile.TemporaryDirectory(prefix="nextgen-program-cli-") as temporary:
        private = Path(temporary)
        private.chmod(0o700)
        home, tmp = private / "home", private / "tmp"
        home.mkdir(mode=0o700)
        tmp.mkdir(mode=0o700)
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C.UTF-8",
            "HOME": str(home), "TMPDIR": str(tmp), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(REPOSITORY / "harness" / "src")}
        evidence = {"schema_version": 1, "result": "pass", "mode": "deterministic-composition-v1",
                    "public_entry": "python -m sqwidix.cli nextgen", "provider_calls": 0,
                    "accepted": successful_composition(private, environment),
                    "recovered": recovered_composition(private, environment),
                    "public_stop": stopped_composition(private, environment)}
        print(canonical_json(evidence), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
