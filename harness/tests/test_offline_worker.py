"""Contract/worker acceptance: synthetic files only, no live PG or upstreams."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from uuid import uuid4

import pytest
from pydantic import ValidationError

from harness.config import Config, ModelConfig, WorkspaceConfig
from harness.offline_worker import Assignment, FakeRuntime, FakeTransport, OfflineWorker, WorkerError
from harness.profile import ServerProfile
from swarmdeck.wire.c02_commands import CreateTaskPayload


def uid():
    return str(uuid4())


def payload(**changes):
    return CreateTaskPayload.model_validate(dict(goal="offline fixture", role="coder", important=False,
        input_artifact_ids=[], template_id=None, template_revision=None, **changes))


@pytest.fixture
def setup(tmp_path):
    owner, server = uid(), uid()
    profile = ServerProfile(owner, server, "example.invalid", "worker", str(tmp_path / "server"),
                            "SHA256:" + "A" * 43, "unresolved-test-key")
    a = Assignment(owner, server, uid(), uid(), uid(), uid(), 1, 1, 100.0, payload())
    transport = FakeTransport(clock=lambda: 0.0)
    return profile, a, transport, FakeRuntime()


def auth(p):
    return dict(owner_id=p.owner_id, server_id=p.server_id)


def test_core_children_server_paths_events_and_reconnect(setup, tmp_path, monkeypatch):
    p, a, t, runtime = setup
    import socket
    import subprocess
    import harness.model
    import harness.notify
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("network"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("DNS"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("subprocess"))
    monkeypatch.setattr(harness.model.HttpModel, "complete", lambda *a, **k: pytest.fail("real model"))
    local = tmp_path / "client"
    cfg = Config(workspace=WorkspaceConfig(str(local)), model=ModelConfig(key_file="never-read"))
    state = OfflineWorker(t, p, runtime, limits_config=cfg).execute(a)
    assert state["run_status"] == "finished" and state["mode"] == "offline fake worker"
    assert not local.exists()
    work = runtime.configs[0].workspace.root
    from pathlib import Path
    assert Path(work).is_relative_to(p.workspace)
    assert (Path(work) / "offline-result.txt").read_text() == "synthetic"
    assert runtime.configs[0].model.key_file is None
    events = t.events(a, **auth(p))
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    starts = [e for e in events if e["kind"] == "agent_started"]
    assert [e["agent"] for e in starts] == ["root", "root.1"]
    assert starts[1]["parent"] == "root"
    assert all((e["task_id"], e["run_id"], e["session_id"]) ==
               (a.task_id, a.run_id, a.session_id) for e in events)
    assert t.events(a, since_seq=2, **auth(p)) == events[2:]
    # Lost reply / worker recreation uses same receipt and does not rerun core.
    assert OfflineWorker(t, p, runtime).execute(a) == state
    assert runtime.calls == 1
    events[0]["kind"] = "mutated"
    assert t.events(a, **auth(p))[0]["kind"] == "worker.started"


@pytest.mark.parametrize("field,value", [("task_id", "root.1"), ("run_epoch", True),
    ("attempt_no", 0), ("expires_at", float("nan")), ("session_id", "../escape")])
def test_invalid_assignment(setup, field, value):
    _, a, _, _ = setup
    with pytest.raises(WorkerError):
        replace(a, **{field: value})


@pytest.mark.parametrize("change", [{"goal": " "}, {"unknown": "x"}, {"role": "unknown"}])
def test_existing_wire_validation(change):
    raw = payload().model_dump()
    raw.update(change)
    with pytest.raises(ValidationError):
        CreateTaskPayload.model_validate(raw)


def test_unsupported_scope(setup):
    _, a, _, _ = setup
    raw = payload().model_dump()
    raw["role"] = "deployer"
    with pytest.raises(WorkerError, match="unsupported"):
        replace(a, task=CreateTaskPayload.model_validate(raw))


def test_owner_server_read_write_and_duplicate_isolation(setup):
    p, a, t, r = setup
    worker = OfflineWorker(t, p, r)
    foreign = replace(a, owner_id=uid())
    with pytest.raises(WorkerError):
        worker.execute(foreign)
    assert r.calls == 0
    worker.execute(a)
    for op in (t.snapshot, t.events, t.request_cancel, t.cancel_ack, t.exited):
        with pytest.raises(WorkerError):
            op(a, owner_id=uid(), server_id=p.server_id)
        with pytest.raises(WorkerError):
            op(a, owner_id=p.owner_id, server_id=uid())
    with pytest.raises(WorkerError):
        t.claim(a, owner_id=uid(), server_id=p.server_id)


def test_duplicate_conflict_fences_and_next_attempt(setup):
    p, a, t, r = setup
    worker = OfflineWorker(t, p, r)
    worker.execute(a)
    raw = a.task.model_dump()
    raw["goal"] = "different"
    for bad in (replace(a, task=CreateTaskPayload.model_validate(raw)),
                replace(a, lease_id=uid()), replace(a, run_epoch=2)):
        with pytest.raises(WorkerError):
            worker.execute(bad)
    with pytest.raises(WorkerError, match="stale attempt"):
        worker.execute(replace(a, run_id=uid(), lease_id=uid()))
    b = replace(a, run_id=uid(), lease_id=uid(), attempt_no=2, run_epoch=2, session_id=uid())
    worker.execute(b)
    assert r.calls == 2
    with pytest.raises(WorkerError):
        t.events(a, **auth(p))
    with pytest.raises(WorkerError):
        t.complete(a, success=True, **auth(p))
    assert t.snapshot(b, **auth(p))["run_status"] == "finished"


def test_expiry_is_lost_not_cancel_ack_or_automatic_retry(setup):
    p, a, t, _ = setup
    t.claim(a, **auth(p))
    t.clock = lambda: 101.0
    assert t.snapshot(a, **auth(p))["run_status"] == "lost"
    assert t.snapshot(a, **auth(p))["lease_state"] == "expired"
    for op in (t.cancel_ack, t.request_cancel):
        with pytest.raises(WorkerError):
            op(a, **auth(p))
    t.exited(a, **auth(p))
    with pytest.raises(WorkerError, match="reconciliation"):
        t.claim(replace(a, run_id=uid(), lease_id=uid(), attempt_no=2, run_epoch=2, expires_at=200), **auth(p))


def test_pending_cancel_ack_waits_for_exit_and_children(setup):
    p, a, t, _ = setup
    t.claim(a, **auth(p))
    t.inventory(a, {"root.1"}, **auth(p))
    t.request_cancel(a, **auth(p))
    t.request_cancel(a, **auth(p))
    assert sum(e["kind"] == "worker.cancel_requested" for e in t.events(a, **auth(p))) == 1
    with pytest.raises(WorkerError):
        t.cancel_ack(a, **auth(p))
    t.exited(a, **auth(p))
    with pytest.raises(WorkerError):
        t.cancel_ack(a, **auth(p))
    t.inventory(a, set(), **auth(p))
    t.cancel_ack(a, **auth(p))
    t.cancel_ack(a, **auth(p))
    assert t.snapshot(a, **auth(p))["run_status"] == "cancelled"
    with pytest.raises(WorkerError):
        t.complete(a, success=True, **auth(p))
    with pytest.raises(WorkerError):
        t.lifecycle(a, [{"kind": "report"}], **auth(p))


def test_cancel_during_core_does_not_ack_early(setup):
    p, a, t, _ = setup
    gate = Event()
    runtime = FakeRuntime(gate)
    worker = OfflineWorker(t, p, runtime)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker.execute, a)
        # The test gate blocks model steps; wait deterministically for receipt.
        import time
        deadline = time.monotonic() + 2
        while True:
            try:
                state = t.snapshot(a, **auth(p))
                break
            except WorkerError:
                if time.monotonic() >= deadline:
                    pytest.fail("worker did not start")
                Event().wait(0.001)
        assert state["executing"]
        t.request_cancel(a, **auth(p))
        with pytest.raises(WorkerError):
            t.cancel_ack(a, **auth(p))
        # Duplicate while executing cannot start a second worker or erase cancel.
        assert OfflineWorker(t, p, runtime).execute(a)["run_status"] == "stopping"
        gate.set()
        assert future.result(timeout=5)["run_status"] == "cancelled"
    assert runtime.calls == 1
    assert t.events(a, **auth(p))[-1]["kind"] == "worker.cancel_ack"


def test_paths_reject_symlink_no_local_fallback(setup, tmp_path):
    p, a, t, r = setup
    target = tmp_path / "client"
    target.mkdir()
    from pathlib import Path
    Path(p.workspace).symlink_to(target, target_is_directory=True)
    with pytest.raises(WorkerError, match="symlink"):
        OfflineWorker(t, p, r).execute(a)
    assert list(target.iterdir()) == [] and r.calls == 0


def test_reject_nonfake_runtime_and_bad_cursors(setup):
    p, a, t, r = setup
    with pytest.raises(WorkerError):
        OfflineWorker(t, p, object())
    OfflineWorker(t, p, r).execute(a)
    for cursor in (-1, True, 10000):
        with pytest.raises(WorkerError):
            t.events(a, since_seq=cursor, **auth(p))


def test_nested_payload_mutation_cannot_change_receipt(setup):
    p, a, t, r = setup
    OfflineWorker(t, p, r).execute(a)
    a.task.input_artifact_ids.append(uid())
    with pytest.raises(WorkerError, match="conflicting"):
        t.snapshot(a, **auth(p))


def test_model_construct_and_mutation_before_claim_rejected(setup):
    p, a, t, r = setup
    raw = a.task.model_dump()
    raw["goal"] = " "
    with pytest.raises(WorkerError, match="invalid WIRE"):
        replace(a, task=CreateTaskPayload.model_construct(**raw))
    a.task.input_artifact_ids.append(uid())
    with pytest.raises(WorkerError):
        OfflineWorker(t, p, r).execute(a)
    assert r.calls == 0


def test_expired_before_claim_and_reused_lease(setup):
    p, a, t, r = setup
    with pytest.raises(WorkerError, match="expired"):
        OfflineWorker(t, p, r).execute(replace(a, expires_at=0))
    OfflineWorker(t, p, r).execute(a)
    with pytest.raises(WorkerError, match="lease reuse"):
        OfflineWorker(t, p, r).execute(replace(a, run_id=uid(), run_epoch=2, attempt_no=2))


def test_runtime_failure_does_not_report_finished(setup, monkeypatch):
    p, a, t, r = setup
    import harness.offline_worker as module

    def fail(*args):
        raise RuntimeError("synthetic crash")

    monkeypatch.setattr(module, "run_task", fail)
    with pytest.raises(RuntimeError):
        OfflineWorker(t, p, r).execute(a)
    assert t.snapshot(a, **auth(p))["run_status"] == "failed"
    assert not t.snapshot(a, **auth(p))["executing"]
