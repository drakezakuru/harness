"""CLI `server status|worker|check|clean` and doctor against the A3 operations API (stage 09), through the REAL HttpSwarmdeckClient.

Only the final socket hop is replaced (the stateful `OpsServer` below speaks the operation contract: accepted -> queued ->
running -> completed|failed|unknown, observed service state, coalescing, preview digest). The real backend, real processes and real
files are exercised by `backend/tests/integration/test_harness_operations_pg.py`.
"""

from __future__ import annotations

import io
import json
import uuid

import pytest
from test_cli_server_wiring import (
    COOKIE, CSRF, NODE, PASSWORD, FakeOwnerServer, Stdin, Transport, make_owner, run_cli, wire_error, write_cfg,
)

from harness import cli
from harness.client_session import EXIT_AUTH, EXIT_OK, EXIT_PARTIAL, EXIT_UNAVAILABLE, EXIT_UNKNOWN, EXIT_USAGE
from harness.owner_client import HttpSwarmdeckClient, OwnerClientError, UnsupportedOwnerOperation

DIGEST = "d" * 64
REVISION = "rev-" + "a" * 32 + "-g1"


class OpsServer(FakeOwnerServer):
    """Owner API stand-in with operation semantics. `settle` decides what a polled operation becomes."""

    def __init__(self, *, worker=True, checks=True, cleanup=True, worker_state="active"):
        super().__init__()
        self.caps = {"worker": worker, "checks": checks, "cleanup": cleanup}
        self.worker_state = worker_state
        self.ops: dict[str, dict] = {}
        self.polls_until_done = 2
        self.outcome = {"state": "completed"}
        self.previews = 0
        self.executed: list[dict] = []
        self.items = [{"kind": "staging", "ref": "stg-1", "path": "staging/o/n/stg-1",
                       "fingerprint": {"dev": 1, "ino": 2, "files": 3, "bytes": 30, "tree": "e" * 64}}]

    def _view(self, task_id):  # keep FakeOwnerServer behaviour for tasks
        return super()._view(task_id)

    def operation_view(self, kind, state="queued", **extra):
        op_id = str(uuid.uuid4())
        view = {"operation_id": op_id, "server_id": NODE, "kind": kind, "state": state, "revision": "1",
                "workspace_revision": None, "input_digest": None, "cwd_ref": None, "argv": [], "deadline_s": None,
                "observation": {}, "stdout_ref": None, "stderr_ref": None, "artifacts": [], "exit_status": None,
                "error_code": None, "attempts": 0, "retry_evidence": [], "preview_id": None,
                "queued_at": "2026-10-24T00:00:00.000000Z", "started_at": None, "finished_at": None, "coalesced": False, **extra}
        self.ops[op_id] = {"view": view, "polls": 0}
        return view

    def handle(self, method, path, headers, body):
        route = path.split("?")[0]
        if method == "GET" and route.startswith("/api/harness/"):
            self.calls.append((method, path, None))
        if route.startswith("/api/harness/servers/") and route.endswith("/operations") and method == "GET":
            if not self._authed(headers):
                return 401, wire_error("unauthenticated"), []
            worker = ({"supported": True, "state": self.worker_state, "observed_at": "2026-10-24T00:00:01.000000Z", "detail": None}
                      if self.caps["worker"] else {"supported": False, "state": "unavailable", "observed_at": None,
                                                   "detail": "no_control_capability"})
            return 200, {"schema_version": "0.2", "data": {
                "server_id": NODE, "measured_at": "2026-10-24T00:00:02.000000Z", "worker": worker,
                "checks": {"supported": self.caps["checks"], "reason": None if self.caps["checks"] else "no_runs_dir"},
                "presets": ["pytest"] if self.caps["checks"] else [],
                "cleanup": {"supported": self.caps["cleanup"], "reason": None}}}, []
        if route.startswith("/api/harness/operations/") and method == "GET":
            op = self.ops.get(route.rsplit("/", 1)[1])
            if op is None:
                return 404, wire_error("not_found"), []
            op["polls"] += 1
            if op["polls"] >= self.polls_until_done and op["view"]["state"] in ("queued", "running"):
                op["view"].update(self.outcome)
            elif op["view"]["state"] == "queued":
                op["view"]["state"] = "running"
            return 200, {"schema_version": "0.2", "data": op["view"]}, []
        if method == "POST" and route.startswith("/api/harness/"):
            data = json.loads(body) if body else {}
            self.calls.append((method, path, data))
            if headers.get("cookie") != f"swarm_session={COOKIE}":
                return 401, wire_error("unauthenticated"), []
            if headers.get("x-csrf-token") != CSRF:
                return 403, wire_error("forbidden"), []
            return self._command(route, data)
        return super().handle(method, path, headers, body)

    def _authed(self, headers):
        return headers.get("cookie") == f"swarm_session={COOKIE}"

    def _receipt(self, view, data, status="accepted", code=202):
        return code, {"schema_version": "0.2", "command_id": data["command_id"], "status": status,
                      "entity_ref": {"type": "harness_operation", "id": view["operation_id"]}, "revision": view["revision"],
                      "operation_id": view["operation_id"], "replayed": False, "result": view}, []

    def _command(self, route, data):
        payload = data["payload"]
        if route.endswith("/worker"):
            return self._receipt(self.operation_view(f"worker.{payload['action']}", observation={"action": payload["action"]}), data)
        if route.endswith("/checks"):
            return self._receipt(self.operation_view(
                f"check.{payload['preset']}", workspace_revision=payload.get("workspace_revision") or REVISION,
                input_digest=DIGEST, cwd_ref="operations/x/work", deadline_s=payload["deadline_s"]), data)
        if route.endswith("/cleanup/preview"):
            self.previews += 1
            view = self.operation_view("cleanup.preview", state="completed", observation={
                "digest": DIGEST, "keep": payload["keep"], "items": self.items})
            return self._receipt(view, data, "completed", 200)
        if route.endswith("/cleanup"):
            if payload["preview_digest"] != DIGEST or data["expected_revision"] != "1":
                return 409, wire_error("state_conflict"), []
            self.executed.append(payload)
            return self._receipt(self.operation_view("cleanup.execute", preview_id=route.split("/")[-2]), data)
        raise AssertionError(route)


def posts(server):
    """Operation commands only (the login POST is not one)."""
    return [c for c in server.calls if c[0] == "POST" and c[1].startswith("/api/harness/")]


def run(argv, server, **kw):
    return run_cli(argv, server, **kw)


def cfg_of(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    return cfg


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(HttpSwarmdeckClient, "poll_interval", 0.0)
    monkeypatch.setattr(HttpSwarmdeckClient, "_sleep", staticmethod(lambda _s: None))


def test_worker_restart_waits_for_the_operation_and_exit_follows_the_observed_evidence(tmp_path):
    server = OpsServer()
    server.outcome = {"state": "completed", "observation": {"after": {"state": "active", "pid": 4242, "observed_at": "2026-10-24T00:00:03.000000Z"}}}
    code, out, err = run(["server", "worker", "restart", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK and "состояние=completed" in out and "наблюдаемо: active (pid=4242" in out, (out, err)
    post = posts(server)
    assert len(post) == 1 and post[0][2]["payload"] == {"action": "restart"} and post[0][2]["expected_revision"] is None
    uuid.UUID(post[0][2]["command_id"])
    assert ("GET", f"/api/harness/servers/{NODE}/operations", None) in server.calls  # capability probed first


@pytest.mark.parametrize("outcome,expected,needle", [
    ({"state": "failed", "error_code": "goal_not_observed"}, EXIT_PARTIAL, "причина=goal_not_observed"),
    ({"state": "unknown", "error_code": "control_timeout"}, EXIT_UNKNOWN, "исход не установлен"),
])
def test_worker_failed_and_unknown_are_never_reported_as_success(tmp_path, outcome, expected, needle):
    server = OpsServer()
    server.outcome = outcome
    code, out, err = run(["server", "worker", "stop", "--config", cfg_of(tmp_path)], server)
    assert code == expected and needle in out + err


def test_no_wait_shows_an_accepted_operation_as_not_completed_with_unknown_exit(tmp_path):
    server = OpsServer()
    server.polls_until_done = 99
    code, out, err = run(["server", "worker", "start", "--no-wait", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_UNKNOWN and "состояние=queued" in out and "не завершена" in err
    assert not [c for c in server.calls if c[0] == "GET" and "/api/harness/operations/" in c[1]]


def test_worker_without_capability_is_unsupported_and_no_command_is_sent(tmp_path):
    server = OpsServer(worker=False)
    code, out, err = run(["server", "worker", "restart", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_UNAVAILABLE and "unsupported_by_server" in err
    assert posts(server) == []
    # The same CLI starts working the moment the server reports the capability: no client-side switch.
    server.caps["worker"] = True
    code, *_ = run(["server", "worker", "restart", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK and len(posts(server)) == 1


def test_check_preset_reports_exit_stdout_stderr_and_artifacts_from_the_operation(tmp_path):
    server = OpsServer()
    server.outcome = {"state": "completed", "exit_status": 0, "stdout_ref": "operations/o/stdout.txt",
                      "stderr_ref": "operations/o/stderr.txt",
                      "artifacts": [{"path": "report.txt", "size": 8, "sha256": "a" * 64, "ref": "operations/o/artifacts/report.txt"}]}
    code, out, _ = run(["server", "check", "pytest", "--deadline", "30", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK and "exit=0" in out and "stdout=operations/o/stdout.txt" in out and "report.txt" in out
    sent = posts(server)[0][2]["payload"]
    assert sent == {"preset": "pytest", "deadline_s": 30}  # no revision: the server chooses the newest active one


def test_failing_check_keeps_exit_status_and_exits_partial(tmp_path):
    server = OpsServer()
    server.outcome = {"state": "failed", "error_code": "exit_nonzero", "exit_status": 1, "stdout_ref": "operations/o/stdout.txt"}
    code, out, _ = run(["server", "check", "pytest", "--revision", REVISION, "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_PARTIAL and "exit=1" in out and "причина=exit_nonzero" in out
    assert posts(server)[0][2]["payload"]["workspace_revision"] == REVISION
    server.outcome = {"state": "failed", "error_code": "unavailable_no_tests"}
    code, out, _ = run(["server", "check", "pytest", "--json", "--config", cfg_of(tmp_path)], server)
    event = json.loads(out)
    assert code == EXIT_PARTIAL and event["type"] == "server.check" and event["operation"]["error_code"] == "unavailable_no_tests"


def test_clean_is_preview_only_by_default_and_execute_runs_exactly_that_preview(tmp_path):
    server = OpsServer()
    code, out, err = run(["server", "clean", "--keep", "2", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK and f"digest={DIGEST}" in out and "staging/o/n/stg-1" in out and "ничего не удалено" in err
    assert server.executed == []
    server.outcome = {"state": "completed", "observation": {
        "counts": {"completed": 1, "conflict": 0, "unknown": 0}, "items": [{"status": "completed", "path": "staging/o/n/stg-1"}]}}
    code, out, err = run(["server", "clean", "--execute", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK and "выполнено=1 конфликтов=0" in out
    assert server.executed == [{"preview_digest": DIGEST}]
    exec_call = [c for c in server.calls if c[0] == "POST" and c[1].endswith("/cleanup")][0]
    assert exec_call[2]["expected_revision"] == "1"  # the preview's own revision is the guard


def test_clean_execute_with_a_conflicting_item_is_not_a_clean_success(tmp_path):
    server = OpsServer()
    server.outcome = {"state": "completed", "observation": {
        "counts": {"completed": 0, "conflict": 1, "unknown": 0},
        "items": [{"status": "conflict", "path": "staging/o/n/stg-1", "reason": "changed_since_preview"}]}}
    code, out, err = run(["server", "clean", "--execute", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_PARTIAL and "conflict: staging/o/n/stg-1 (changed_since_preview)" in err


def test_stale_preview_digest_is_a_conflict_exit(tmp_path):
    server = OpsServer()
    client = make_owner(server)
    preview = client.cleanup_preview(NODE, 1)
    preview["observation"] = {**preview["observation"], "digest": "0" * 64}
    with pytest.raises(OwnerClientError) as caught:
        client.cleanup_execute(preview)
    assert caught.value.code == "state_conflict" and caught.value.outcome_unknown is False


def test_client_never_sends_a_command_for_a_bad_action_or_a_label_and_validates_receipts():
    server = OpsServer()
    client = make_owner(server)
    with pytest.raises(ValueError):
        client.worker_control(NODE, "reboot")
    with pytest.raises(ValueError):
        client.run_check_preset("srv-1", "pytest")
    assert posts(server) == []
    original = server._receipt
    server._receipt = lambda view, data, status="accepted", code=202: (200, {"schema_version": "0.2", "status": "rejected"}, [])
    with pytest.raises(OwnerClientError) as caught:
        client.worker_control(NODE, "stop")
    assert caught.value.code == "invalid_command_receipt" and caught.value.outcome_unknown is True
    server._receipt = original


def test_doctor_shows_worker_unavailable_apart_from_stopped_with_the_servers_own_times(tmp_path):
    cfg, key, _ = write_cfg(tmp_path)
    cases = {
        "active": ("ok", "observed_at=2026-10-24T00:00:01.000000Z"),
        "inactive": ("fail", "служба inactive"),
        "unavailable": ("warn", "не наблюдаемо (unavailable, это не stopped)"),
    }
    for state, (status, needle) in cases.items():
        server = OpsServer(worker_state=state)
        code, out, _ = run(["doctor", "--json", "--config", cfg, "--key-file", str(key)], server)
        check = json.loads(out)["checks"]["server.worker"]
        assert check["status"] == status and needle in check["detail"] and "measured_at=2026-10-24T00:00:02.000000Z" in check["detail"], check
    unsupported = OpsServer(worker=False, checks=False)
    _, out, _ = run(["doctor", "--json", "--config", cfg, "--key-file", str(key)], unsupported)
    checks = json.loads(out)["checks"]
    assert checks["server.worker"]["status"] == "warn" and "unavailable" in checks["server.worker"]["detail"]
    assert checks["server.checks"]["status"] == "warn" and checks["server.cleanup"]["status"] == "ok"
    assert checks["server.model"]["status"] == "warn" and checks["server.jev"]["status"] == "warn"  # readiness sources stay separate


def test_doctor_against_a_server_without_the_operations_api_is_a_warning_not_a_failure(tmp_path):
    cfg, key, _ = write_cfg(tmp_path)
    _, out, _ = run(["doctor", "--json", "--config", cfg, "--key-file", str(key)], FakeOwnerServer())
    check = json.loads(out)["checks"]["server.worker"]
    assert check["status"] == "warn" and "unsupported" in check["detail"]


def test_server_status_still_shows_the_node_profile_and_is_not_readiness(tmp_path):
    server = OpsServer()
    code, out, err = run(["server", "status", "--config", cfg_of(tmp_path)], server)
    assert code == EXIT_OK and "approval=active" in out and "не готовность модели" in err


def test_offline_adapter_keeps_its_local_behaviour_without_any_server_call(tmp_path):
    cfg = cfg_of(tmp_path)
    out, err = io.StringIO(), io.StringIO()
    assert cli.main(["server", "check", "pytest", "--config", cfg, "--offline"], stdout=out, stderr=err) == EXIT_OK
    assert "queued" in out.getvalue()
