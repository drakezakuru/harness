"""Stage 07 / G7 acceptance over the REAL HttpSwarmdeckClient: every preset as a managed operation, wait timeouts,
idempotent repeat (coalescing), concurrent operations and node metrics observation time.

Only the final socket hop is replaced (`OpsServer` speaks the operation contract). A check is never reported from the
POST receipt alone: the exit code and the evidence come from the polled operation. Real subprocess presets and the
real service control are exercised by `backend/tests/integration/test_harness_operations_pg.py`.
"""

from __future__ import annotations

import json
import uuid

import pytest
from harness.check_catalog import CHECK_PRESETS
from harness.client_session import EXIT_CONFLICT, EXIT_OK, EXIT_UNKNOWN, EXIT_USAGE
from harness.owner_client import HttpSwarmdeckClient, OwnerClientError
from harness.safety import APPROVAL_MODES as SAFETY_APPROVAL_MODES
from harness.tui import ALLOWED_PRESETS, APPROVAL_MODES
from test_cli_server_wiring import NODE, FakeOwnerServer, make_owner, wire_error
from test_server_operations_cli import DIGEST, REVISION, OpsServer, cfg_of, posts, run

PRESETS = ("pytest", "typecheck", "test", "build", "git-status", "git-diff")
RUN_ID = "00000000-0000-0000-0000-0000000000b7"


class CoalescingOpsServer(OpsServer):
    """Same command_id -> the SAME operation (replayed receipt); the effect is counted once."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.by_command: dict[str, str] = {}
        self.effects = 0

    def _command(self, route, data):
        cid = data["command_id"]
        if cid in self.by_command:
            view = self.ops[self.by_command[cid]]["view"]
            return 202, {"schema_version": "0.2", "command_id": cid, "status": "accepted",
                         "entity_ref": {"type": "harness_operation", "id": view["operation_id"]},
                         "revision": view["revision"], "operation_id": view["operation_id"],
                         "replayed": True, "result": view}, []
        code, body, headers = super()._command(route, data)
        if code in (200, 202) and isinstance(body, dict) and body.get("operation_id"):
            self.by_command[cid] = body["operation_id"]
            self.effects += 1
        return code, body, headers


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(HttpSwarmdeckClient, "poll_interval", 0.0)
    monkeypatch.setattr(HttpSwarmdeckClient, "_sleep", staticmethod(lambda _s: None))


def timed_polling(monkeypatch, *, wait_timeout=5.0, poll_interval=1.0):
    clock = FakeClock()
    monkeypatch.setattr(HttpSwarmdeckClient, "wait_timeout", wait_timeout)
    monkeypatch.setattr(HttpSwarmdeckClient, "poll_interval", poll_interval)
    monkeypatch.setattr(HttpSwarmdeckClient, "_clock", staticmethod(clock.clock))
    monkeypatch.setattr(HttpSwarmdeckClient, "_sleep", staticmethod(clock.sleep))
    return clock


def operation_polls(server):
    return [c for c in server.calls if c[0] == "GET" and "/api/harness/operations/" in c[1]]


# -- presets: all six run as managed operations with revision, output, exit status and artifacts ----------------------

@pytest.mark.parametrize("preset", PRESETS)
def test_every_preset_reports_the_polled_operation_evidence_not_the_receipt(tmp_path, preset):
    server = OpsServer()
    server.outcome = {"state": "completed", "exit_status": 0, "stdout_ref": "operations/o/stdout.txt",
                      "stderr_ref": "operations/o/stderr.txt",
                      "artifacts": [{"path": "report.txt", "size": 8, "sha256": "a" * 64, "ref": "operations/o/artifacts/report.txt"}]}
    code, out, err = run(["server", "check", preset, "--revision", REVISION, "--deadline", "45",
                          "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK, (out, err)
    assert "exit=0" in out and "stdout=operations/o/stdout.txt" in out and "stderr=operations/o/stderr.txt" in out
    assert "report.txt" in out and "operations/o/artifacts/report.txt" in out
    sent = posts(server)
    assert len(sent) == 1 and sent[0][2]["payload"] == {"preset": preset, "deadline_s": 45, "workspace_revision": REVISION}
    assert operation_polls(server), "the result must be read from the operation, not the POST receipt"
    assert len(server.ops) == 1
    view = next(iter(server.ops.values()))["view"]
    assert view["workspace_revision"] == REVISION and view["input_digest"] == DIGEST and view["cwd_ref"] == "operations/x/work"


@pytest.mark.parametrize("preset", ["git-status", "git-diff"])
def test_git_presets_send_the_run_overlay_and_the_client_validates_the_run_id(tmp_path, preset):
    server = OpsServer()
    server.outcome = {"state": "completed", "exit_status": 0, "observation": {"run_id": RUN_ID}}
    code, out, err = run(["server", "check", preset, "--revision", REVISION, "--run-id", RUN_ID,
                          "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK, (out, err)
    assert posts(server)[0][2]["payload"] == {"preset": preset, "deadline_s": 120,
                                              "workspace_revision": REVISION, "run_id": RUN_ID}
    client = make_owner(server)
    before = len(posts(server))
    with pytest.raises(ValueError):
        client.run_check_preset(NODE, preset, run_id="not-a-uuid")
    assert len(posts(server)) == before  # nothing was sent for a bad run id


def test_unknown_preset_is_a_usage_error_and_no_command_is_sent(tmp_path):
    server = OpsServer()
    with pytest.raises(SystemExit) as caught:
        run(["server", "check", "rm-rf", "--config", cfg_of(tmp_path)], server)
    assert caught.value.code == EXIT_USAGE
    assert posts(server) == []


@pytest.mark.parametrize("action,observed", [("start", "active"), ("stop", "inactive"), ("restart", "active")])
def test_worker_actions_confirm_the_observed_service_state(tmp_path, action, observed):
    server = OpsServer()
    server.outcome = {"state": "completed", "observation": {
        "after": {"state": observed, "pid": 4242 if observed == "active" else None,
                  "observed_at": "2026-10-24T00:00:03.000000Z"}}}
    code, out, err = run(["server", "worker", action, "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK and f"наблюдаемо: {observed}" in out and "состояние=completed" in out, (out, err)
    assert posts(server)[0][2]["payload"] == {"action": action}


# -- wait timeout: an open operation is never a success ---------------------------------------------------------------

@pytest.mark.parametrize("argv,needle", [
    (["server", "worker", "restart"], "не завершена"),
    (["server", "check", "pytest"], "не завершена"),
    (["server", "clean", "--execute"], "не считать удалённым"),
])
def test_wait_timeout_keeps_the_last_open_view_and_exits_unknown(tmp_path, monkeypatch, argv, needle):
    timed_polling(monkeypatch)
    server = OpsServer()
    server.polls_until_done = 99  # the operation never finishes inside the wait window
    code, out, err = run([*argv, "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_UNKNOWN and needle in err, (out, err)
    assert "состояние=running" in out or "состояние=queued" in out
    assert len(operation_polls(server)) == 5  # bounded by wait_timeout / poll_interval, not infinite


def test_check_unknown_outcome_is_not_a_passed_check(tmp_path):
    server = OpsServer()
    server.outcome = {"state": "unknown", "error_code": "deadline_exceeded"}
    code, out, err = run(["server", "check", "pytest", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_UNKNOWN and "исход не установлен" in err and "причина=deadline_exceeded" in out


def test_no_wait_check_is_explicitly_not_completed(tmp_path):
    server = OpsServer()
    server.polls_until_done = 99
    code, out, err = run(["server", "check", "pytest", "--no-wait", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_UNKNOWN and "состояние=queued" in out and "не завершена" in err
    assert operation_polls(server) == []


# -- repeat: the same command_id coalesces, the effect happens once ----------------------------------------------------

def test_worker_and_check_repeat_with_the_same_command_id_is_one_operation():
    server = CoalescingOpsServer()
    client = make_owner(server)
    cid = str(uuid.uuid4())
    first = client.worker_control(NODE, "restart", command_id=cid)
    again = client.worker_control(NODE, "restart", command_id=cid)
    assert first["operation_id"] == again["operation_id"] and server.effects == 1
    cid2 = str(uuid.uuid4())
    a = client.run_check_preset(NODE, "pytest", command_id=cid2)
    b = client.run_check_preset(NODE, "pytest", command_id=cid2)
    assert a["operation_id"] == b["operation_id"] and server.effects == 2
    assert len([c for c in posts(server) if c[2]["command_id"] == cid]) == 2  # both sends carried the SAME id


def test_cleanup_execute_repeat_after_unknown_does_not_delete_twice():
    server = CoalescingOpsServer()
    server.outcome = {"state": "unknown", "error_code": "control_timeout"}
    client = make_owner(server)
    preview = client.cleanup_preview(NODE, 2)
    cid = str(uuid.uuid4())
    first = client.cleanup_execute(preview, command_id=cid)
    again = client.cleanup_execute(preview, command_id=cid)
    assert first["state"] == "unknown" and first["operation_id"] == again["operation_id"]
    assert len(server.executed) == 1  # the destructive effect was accepted once; the repeat coalesced


def test_a_new_command_id_is_a_new_operation_not_a_replay():
    server = CoalescingOpsServer()
    client = make_owner(server)
    a = client.worker_control(NODE, "stop", command_id=str(uuid.uuid4()))
    b = client.worker_control(NODE, "stop", command_id=str(uuid.uuid4()))
    assert a["operation_id"] != b["operation_id"] and server.effects == 2


# -- concurrent operations: each wait follows its own operation --------------------------------------------------------

def test_concurrent_operations_finish_independently_and_views_never_mix():
    server = OpsServer()
    client = make_owner(server)
    a = client.run_check_preset(NODE, "pytest", wait=False)
    b = client.run_check_preset(NODE, "git-status", wait=False)
    assert a["operation_id"] != b["operation_id"] and a["status"] == b["status"] == "queued"
    server.ops[a["operation_id"]]["view"].update(state="completed", exit_status=0)
    server.ops[b["operation_id"]]["view"].update(state="failed", error_code="exit_nonzero", exit_status=1)
    done_a = client.wait_operation(a["operation"])
    done_b = client.wait_operation(b["operation"])
    assert done_a["operation_id"] == a["operation_id"] and done_a["state"] == "completed" and done_a["exit_status"] == 0
    assert done_b["operation_id"] == b["operation_id"] and done_b["state"] == "failed" and done_b["exit_status"] == 1


def test_operation_view_with_a_foreign_id_is_rejected_not_silently_used():
    server = OpsServer()
    client = make_owner(server)
    view = client.run_check_preset(NODE, "pytest", wait=False)["operation"]
    server.ops[view["operation_id"]]["view"]["operation_id"] = str(uuid.uuid4())  # forged/mixed response
    with pytest.raises(OwnerClientError) as caught:
        client.wait_operation(view)
    assert caught.value.code == "invalid_operation"


def test_cleanup_execute_with_a_changed_server_state_is_a_conflict_exit(tmp_path):
    class ChangedSincePreview(OpsServer):
        def _command(self, route, data):
            if route.endswith("/cleanup"):
                return 409, wire_error("state_conflict"), []
            return super()._command(route, data)

    server = ChangedSincePreview()
    code, out, err = run(["server", "clean", "--execute", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_CONFLICT and "state_conflict" in err, (out, err)
    assert server.executed == []


# -- node metrics: the snapshot carries its observation time -----------------------------------------------------------

def test_latest_metrics_returns_the_snapshot_with_its_observation_time():
    server = FakeOwnerServer()
    client = make_owner(server)
    metrics = client.latest_metrics(NODE)
    assert metrics == {"at": server.metrics_at, "load1": 0.1}


def test_latest_metrics_accepts_absence_but_rejects_a_broken_envelope():
    class NoMetrics(FakeOwnerServer):
        def handle(self, method, path, headers, body):
            if path.split("?")[0].endswith("/metrics/latest"):
                return 200, {"schema_version": "0.2", "metrics": None}, []
            return super().handle(method, path, headers, body)

    client = make_owner(NoMetrics())
    assert client.latest_metrics(NODE) is None

    class BrokenMetrics(FakeOwnerServer):
        def handle(self, method, path, headers, body):
            if path.split("?")[0].endswith("/metrics/latest"):
                return 200, {"schema_version": "0.2", "metrics": "not-a-dict"}, []
            return super().handle(method, path, headers, body)

    with pytest.raises(OwnerClientError) as caught:
        make_owner(BrokenMetrics()).latest_metrics(NODE)
    assert caught.value.code == "invalid_node_metrics"


def test_json_check_receipt_keeps_the_full_operation_evidence(tmp_path):
    server = OpsServer()
    server.outcome = {"state": "completed", "exit_status": 0, "stdout_ref": "operations/o/stdout.txt",
                      "artifacts": [{"path": "junit.xml", "size": 12, "sha256": "b" * 64, "ref": "operations/o/artifacts/junit.xml"}]}
    code, out, _ = run(["server", "check", "build", "--json", "--config", cfg_of(tmp_path)], server)
    event = json.loads(out)
    assert code == EXIT_OK and event["type"] == "server.check"
    op = event["operation"]
    assert op["state"] == "completed" and op["exit_status"] == 0 and op["stdout_ref"] == "operations/o/stdout.txt"
    assert op["artifacts"][0]["path"] == "junit.xml" and op["workspace_revision"] == REVISION


def test_check_evidence_line_exposes_the_managed_task_revision_and_working_copy(tmp_path):
    server = OpsServer()
    server.outcome = {"state": "completed", "exit_status": 0}
    code, out, err = run(["server", "check", "pytest", "--revision", REVISION, "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK, (out, err)
    assert f"ревизия={REVISION}" in out and "рабочая_копия=operations/x/work" in out
    assert "exit=0" in out


def test_metrics_without_an_observation_time_are_not_a_valid_snapshot():
    class NoObservationTime(FakeOwnerServer):
        def handle(self, method, path, headers, body):
            if path.split("?")[0].endswith("/metrics/latest"):
                return 200, {"schema_version": "0.2", "metrics": {"load1": 0.1}}, []
            return super().handle(method, path, headers, body)

    with pytest.raises(OwnerClientError) as caught:
        make_owner(NoObservationTime()).latest_metrics(NODE)
    assert caught.value.code == "invalid_node_metrics"


def test_invalid_preset_deadline_and_keep_are_refused_before_a_command_is_sent():
    server = OpsServer()
    client = make_owner(server)
    before = len(posts(server))
    for preset in ("rm-rf", "", None):
        with pytest.raises(ValueError):
            client.run_check_preset(NODE, preset)
    for deadline in (0, 601, True, 1.5):
        with pytest.raises(ValueError):
            client.run_check_preset(NODE, "pytest", deadline_s=deadline)
    for keep in (-1, 101, True, "3"):
        with pytest.raises(ValueError):
            client.cleanup_preview(NODE, keep)
    assert posts(server)[before:] == []


@pytest.mark.parametrize("deadline", [1, 600])
def test_deadline_bounds_are_forwarded_unchanged(deadline):
    server = OpsServer()
    server.outcome = {"state": "completed", "exit_status": 0}
    client = make_owner(server)
    client.run_check_preset(NODE, "pytest", deadline_s=deadline)
    assert posts(server)[-1][2]["payload"]["deadline_s"] == deadline


@pytest.mark.parametrize("keep", [0, 100])
def test_cleanup_keep_bounds_are_forwarded_unchanged(keep):
    server = OpsServer()
    client = make_owner(server)
    view = client.cleanup_preview(NODE, keep)
    assert view["observation"]["keep"] == keep
    assert posts(server)[-1][2]["payload"]["keep"] == keep


def test_run_id_is_refused_for_non_git_presets_before_a_command_is_sent():
    server = OpsServer()
    client = make_owner(server)
    before = len(posts(server))
    with pytest.raises(ValueError):
        client.run_check_preset(NODE, "pytest", run_id=RUN_ID)
    assert posts(server)[before:] == []


@pytest.mark.parametrize("preview", [
    None,
    "not-a-preview",
    {"revision": "1", "observation": {"digest": DIGEST}},
    {"operation_id": str(uuid.uuid4()), "revision": "abc", "observation": {"digest": DIGEST}},
    {"operation_id": str(uuid.uuid4()), "revision": "1"},
    {"operation_id": str(uuid.uuid4()), "revision": "1", "observation": {"digest": "D" * 64}},
    {"operation_id": str(uuid.uuid4()), "revision": "1", "observation": {"digest": "deadbeef"}},
])
def test_cleanup_execute_refuses_a_malformed_preview_before_any_command_is_sent(preview):
    server = OpsServer()
    client = make_owner(server)
    before = len(posts(server))
    with pytest.raises((TypeError, ValueError)):
        client.cleanup_execute(preview)
    assert posts(server)[before:] == []


def test_cleanup_execute_forwards_the_validated_preview_identity():
    server = OpsServer()
    client = make_owner(server)
    preview = client.cleanup_preview(NODE, 2)
    client.cleanup_execute(preview)
    last = posts(server)[-1]
    assert last[1].endswith(f"/api/harness/operations/{preview['operation_id']}/cleanup")
    assert last[2]["expected_revision"] == preview["revision"] == "1"
    assert last[2]["payload"]["preview_digest"] == DIGEST


def test_metrics_with_an_unparseable_observation_time_are_rejected():
    class BadObservationTime(FakeOwnerServer):
        def handle(self, method, path, headers, body):
            if path.split("?")[0].endswith("/metrics/latest"):
                return 200, {"schema_version": "0.2", "metrics": {"at": "not-a-timestamp", "load1": 0.1}}, []
            return super().handle(method, path, headers, body)

    with pytest.raises(OwnerClientError) as caught:
        make_owner(BadObservationTime()).latest_metrics(NODE)
    assert caught.value.code == "invalid_node_metrics"


@pytest.mark.parametrize("at", ["2026-11-27T12:00:00", "2026-11-27"])
def test_metrics_without_a_utc_offset_are_rejected(at):
    class NaiveObservationTime(FakeOwnerServer):
        def handle(self, method, path, headers, body):
            if path.split("?")[0].endswith("/metrics/latest"):
                return 200, {"schema_version": "0.2", "metrics": {"at": at, "load1": 0.1}}, []
            return super().handle(method, path, headers, body)

    with pytest.raises(OwnerClientError) as caught:
        make_owner(NaiveObservationTime()).latest_metrics(NODE)
    assert caught.value.code == "invalid_node_metrics"


def test_merged_presets_and_approval_modes_agree_on_both_sides():
    assert ALLOWED_PRESETS == CHECK_PRESETS
    assert APPROVAL_MODES == SAFETY_APPROVAL_MODES
    assert {"ultra", "careful"} <= APPROVAL_MODES
