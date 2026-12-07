"""CLI wiring to the owner API (contract v1) through the REAL `HttpSwarmdeckClient` (cookie jar, CSRF, error mapping).

Only the final socket hop is replaced (urllib handler -> `FakeOwnerServer.handle`), the same technique as
`test_owner_http_client.py`. The real backend is exercised by `backend/tests/integration/test_harness_cli_pg.py`.
Documents the exit-code table, the codex-style JSONL (`run --json`), stdin prompts, `--output-last-message`,
sessions/doctor/sync surface, and that closing a watcher never cancels the server run.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import urllib.request
import uuid
from email.message import Message
from pathlib import Path
from urllib.response import addinfourl

import pytest

from sqwidix import cli, client_session, upload_client
from sqwidix.client_session import (
    EXIT_AUTH, EXIT_CODES, EXIT_CONFLICT, EXIT_OK, EXIT_PARTIAL, EXIT_UNAVAILABLE, EXIT_UNKNOWN, EXIT_USAGE, StateStore, classify,
)
from sqwidix.config import load
from sqwidix.owner_client import HttpSwarmdeckClient, OwnerClientError, UnsupportedOwnerOperation
from sqwidix.sync_transport import TransportError
from sqwidix.workspace_manifest import canonical_bytes, digest_of_bytes, make_entry

OWNER = "00000000-0000-0000-0000-000000000047"
NODE = "00000000-0000-0000-0000-000000000049"
ROOT = "00000000-0000-0000-0000-000000000103"
CHILD1 = "00000000-0000-0000-0000-000000000104"
CHILD2 = "00000000-0000-0000-0000-000000000105"
RUN = "00000000-0000-0000-0000-0000000000a1"
CHAT = "00000000-0000-0000-0000-000000000102"
PASSWORD = "synthetic-owner-password"
COOKIE = "synthetic-cookie"
CSRF = "synthetic-csrf"
REF = "rev-" + "a" * 32 + "-g1"
RESULT_FILE_MODE = 0o644
BLOB = b"synthetic-cli-host-key-blob"
HOST_LINE = "203.0.113.10 ssh-ed25519 " + base64.b64encode(BLOB).decode()
FP = "SHA256:" + base64.b64encode(hashlib.sha256(BLOB).digest()).decode().rstrip("=")


def wire_error(code, retryable=False):
    return {"schema_version": "0.2", "error": {"code": code, "retryable": retryable, "correlation_id": "corr-1"}}


class FakeOwnerServer:
    """Stateful owner API stand-in: login, tasks, events journal with persisted cursors, control, steer, results."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.tasks = {ROOT: self._task(ROOT, None), CHILD1: self._task(CHILD1, ROOT), CHILD2: self._task(CHILD2, ROOT)}
        self.events = [
            ("run_start", f"root: run_start", ROOT),
            ("step_done", "root шаг 1: write ok", ROOT),
            ("step_done", "root.1 шаг 1: read запрещено роли", CHILD1),
            ("steer_applied", "применено указаний владельца: 1", ROOT),
            ("agent_report", "root: finish: готово: файлы записаны", ROOT),
        ]
        self.visible = 2
        self.step = 2  # events revealed per poll
        self.state = "running"
        self.physical = "running"
        self.steers: list[dict] = []
        self.created: list[dict] = []
        self.fail_next: list[tuple[str, int, dict | bytes | None]] = []  # (path suffix, status, body)
        self.result_files = {"src/new.py": b"print('server')\n"}
        self.result_deleted: list[str] = []
        self.outcome = "completed"
        self.metrics_at = "2020-01-01T00:00:00+00:00"

    @staticmethod
    def _task(task_id, parent):
        return {"task_id": task_id, "revision": "3", "parent_task_id": parent, "root_task_id": ROOT, "role": "coder",
                "state": "running", "wait": None, "holds": [], "watchdog": {}, "active_run_id": RUN, "run_epoch": 1,
                "result_outcome": None, "artifact_ids": [], "updated_at": "2026-10-24T00:00:00Z",
                "goal_preview": "цель", "harness_v1": {"execution": "harness", "server_id": NODE,
                                                      "chat_session_id": CHAT, "workspace_revision": REF}}

    def result_manifest(self):
        entries = [make_entry(p, len(b), hashlib.sha256(b).hexdigest(), RESULT_FILE_MODE) for p, b in sorted(self.result_files.items())]
        digest = digest_of_bytes(canonical_bytes(entries))
        return {"run_id": RUN, "task_id": ROOT, "server_id": NODE, "input_revision": REF, "input_digest": "b" * 64,
                "result_digest": digest, "files_count": len(entries), "total_bytes": sum(e.size for e in entries),
                "files": [e.as_dict() for e in entries], "deleted": self.result_deleted,
                "download": {"version": 1, "node_id": NODE, "remote_path": f"results/{OWNER}/{NODE}/{RUN}/files"}}

    # -- one request ------------------------------------------------------------------------------------------------
    def handle(self, method, path, headers, body):
        data = json.loads(body) if body else None
        self.calls.append((method, path, data))
        for i, (suffix, status, payload) in enumerate(self.fail_next):
            if path.split("?")[0].endswith(suffix):
                del self.fail_next[i]
                return status, payload if payload is not None else wire_error("dependency_unavailable", True), []
        route = path.split("?")[0]
        if route == "/api/auth/login":
            if data.get("password") != PASSWORD:
                return 401, wire_error("unauthenticated"), []
            return 200, self._session(), [("Set-Cookie", f"swarm_session={COOKIE}; Secure; HttpOnly; Path=/")]
        if headers.get("cookie") != f"swarm_session={COOKIE}":
            return 401, wire_error("unauthenticated"), []
        if method != "GET" and headers.get("x-csrf-token") != CSRF:
            return 403, wire_error("forbidden"), []
        if route == "/api/auth/session":
            return 200, self._session(), []
        if route == "/api/v1/royal/sessions" and method == "POST":
            return 200, {"session_id": CHAT}, []
        if route == "/api/tasks" and method == "POST":
            self.created.append(data)
            return 201, {"schema_version": "0.2", "command_id": data["command_id"], "status": "completed",
                         "entity_ref": {"type": "task", "id": ROOT}, "replayed": len(self.created) > 1}, []
        if route == "/api/tasks" and method == "GET":
            return 200, {"schema_version": "0.2", "items": [self._view(ROOT)], "next_cursor": None}, []
        if route.startswith("/api/tasks/") and method == "GET" and route.count("/") == 3:
            return 200, {"schema_version": "0.2", "data": self._view(route.rsplit("/", 1)[1])}, []
        if route.endswith("/result") and route.startswith("/api/tasks/"):
            data_ = {"summary": "готово: файлы записаны", "reason": None, "limitations": [], "artifact_ids": [],
                     "test_result_ids": []} if self.state in ("done", "failed", "cancelled") else None
            return 200, {"schema_version": "0.2", "data": data_}, []
        if route.startswith("/api/tasks/") and route.endswith("/question"):
            return 200, {"schema_version": "0.2", "data": None}, []
        if route.startswith("/api/tasks/") and method == "POST":
            action = route.rsplit("/", 1)[1]
            self.calls[-1] = (method, path, data)
            if action == "cancel":
                self.state = "cancelled"
            return 200, {"schema_version": "0.2", "command_id": data["command_id"], "status": "completed",
                         "entity_ref": {"type": "task", "id": route.split("/")[3]}}, []
        if route.endswith("/events"):
            return 200, self._events(path), []
        if route.endswith("/control"):
            return 200, {"task_id": ROOT, "logical": {"state": self.state, "revision": "3"},
                         "physical": {"state": self.physical, "run_id": RUN, "attempt_no": 1}}, []
        if route.endswith("/tree"):
            return 200, {"root_id": ROOT, "total": 3, "total_cost_usd": 0.0, "tree": {
                "task_id": ROOT, "role": "coder", "state": self.state, "depth": 0, "goal": "g", "cost_usd": 0,
                "branch_cost_usd": 0, "children": [
                    {"task_id": CHILD1, "role": "coder", "state": "running", "depth": 1, "goal": "a", "children": []},
                    {"task_id": CHILD2, "role": "coder", "state": "running", "depth": 1, "goal": "b", "children": []}]}}, []
        if route.endswith("/steer") and method == "POST":
            rec = {"task": route.split("/")[5], **data}
            self.steers.append(rec)
            return 200, {"override_id": data.get("override_id") or str(uuid.uuid4()), "kind": data["kind"], "pending": True}, []
        if route.startswith("/api/harness/runs/") and route.endswith("/result"):
            return 200, {"schema_version": "0.2", "data": self.result_manifest()}, []
        if route.startswith("/api/harness/servers/") and route.endswith("/operations"):
            # A server without the operations API (stage 09 not deployed) knows no such route: capability absent -> unsupported.
            return 404, wire_error("not_found"), []
        if route.startswith("/api/roy/nodes/") and route.endswith("/metrics/latest"):
            return 200, {"schema_version": "0.2", "metrics": {"at": self.metrics_at, "load1": 0.1}}, []
        if route.startswith("/api/roy/nodes/"):
            return 200, {"schema_version": "0.2", "node": {"node_id": NODE, "host": "203.0.113.10", "enabled": True,
                                                            "approval_state": "active", "fingerprint": FP,
                                                            "last_seen_at": None, "metrics": {}}}, []
        raise AssertionError((method, path))

    def _session(self):
        return {"schema_version": "0.2", "owner_id": OWNER, "csrf_token": CSRF, "expires_at": "2099-01-01T00:00:00Z"}

    def _view(self, task_id):
        view = dict(self.tasks[task_id])
        if task_id == ROOT:
            view["state"] = self.state
            view["result_outcome"] = self.outcome if self.state in ("done", "failed") else None
        return view

    def _events(self, path):
        query = dict(p.split("=") for p in path.partition("?")[2].split("&") if p)
        after = int(query.get("cursor", 0))
        self.visible = min(len(self.events), self.visible + self.step)
        items = [{"cursor": str(i + 1), "event_id": f"e{i}", "task_id": t, "run_id": RUN, "source": "runtime",
                  "source_seq": i + 1, "seq": i + 1, "kind": k, "summary": s, "at": "2026-10-24T00:00:00+00:00"}
                 for i, (k, s, t) in enumerate(self.events[:self.visible]) if i + 1 > after]
        if self.visible >= len(self.events) and self.state == "running":
            self.state, self.physical = "done", "quiescent"
        return {"items": items, "next_cursor": str(self.visible), "last_cursor": str(len(self.events)), "low_watermark": "0",
                "has_more": False, "logical": {"state": self.state, "revision": "3"},
                "physical": {"state": self.physical}}


class Transport(urllib.request.BaseHandler):
    handler_order = 100

    def __init__(self, server):
        self.server = server

    def https_open(self, request):
        headers = {k.lower(): v for k, v in request.header_items()}
        status, body, extra = self.server.handle(request.get_method(), request.selector, headers, request.data)
        message = Message()
        for key, value in extra:
            message.add_header(key, value)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        out = addinfourl(io.BytesIO(raw), message, request.full_url, status)
        out.msg = "synthetic"
        return out


def make_owner(server):
    client = HttpSwarmdeckClient("https://owner.invalid")
    client._opener.add_handler(Transport(server))
    client.login(PASSWORD)
    return client


def write_cfg(tmp_path, *, owner=True, node=True):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    (work / "hello.py").write_text("print('local')\n")
    text = (f'[workspace]\nroot = "{work}"\n[session]\ndir = "{tmp_path / "sessions"}"\n'
            f'[server]\nowner_id = "owner-1"\nserver_id = "srv-1"\nhost = "203.0.113.10"\nport = 2222\nuser = "worker"\n'
            f'workspace = "/srv/project"\nfingerprint = "{FP}"\nkey_ref = "local-key"\n' + (f'node_id = "{NODE}"\n' if node else ""))
    if owner:
        text += '[owner]\napi_base = "https://owner.invalid"\n'
    path = tmp_path / "server.toml"
    path.write_text(text)
    key = tmp_path / "id_synthetic"
    key.write_text("synthetic\n")
    key.chmod(0o600)
    hosts = tmp_path / "known_hosts"
    hosts.write_text(HOST_LINE + "\n")
    return str(path), key, hosts


def fake_upload(monkeypatch, *, state="active", calls=None):
    def run_upload(cfg, client, **kw):
        if calls is not None:
            calls.append(kw)
        snapshot = kw.get("snapshot")
        return upload_client.UploadOutcome(state=state, upload_id=str(uuid.uuid4()), staging_id="stg", workspace_revision=REF,
                                           manifest_sha256=snapshot.manifest_sha256 if snapshot else "0" * 64,
                                           verified_manifest_sha256="0" * 64)

    monkeypatch.setattr(upload_client, "run_upload", run_upload)


def local_runner(server):
    def run(argv, **kw):
        dest = Path(argv[-1])
        for rel, data in server.result_files.items():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(RESULT_FILE_MODE)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return run


class Stdin(io.StringIO):
    def isatty(self):
        return False


def run_cli(argv, server, *, stdin="", **kw):
    out, err = io.StringIO(), io.StringIO()
    client = make_owner(server)
    code = cli.main(argv, owner_factory=lambda cfg: client, stdin=Stdin(stdin), stdout=out, stderr=err,
                    runner=kw.pop("runner", local_runner(server)), **kw)
    return code, out.getvalue(), err.getvalue()


def ssh_args(key, hosts):
    return ["--key-file", str(key), "--known-hosts", str(hosts)]


# ---- exit-code table ------------------------------------------------------------------------------------------------

def test_exit_code_table_is_stable_and_documented():
    assert EXIT_CODES == {"success": 0, "partial": 1, "usage": 2, "conflict": 3, "unavailable": 4, "auth": 5,
                          "unknown": 6, "interrupted": 130}
    assert len(set(EXIT_CODES.values())) == len(EXIT_CODES)


@pytest.mark.parametrize("exc,expected", [
    (OwnerClientError(status=401, code="unauthenticated", login_required=True), EXIT_AUTH),
    (OwnerClientError(status=403, code="forbidden", outcome_unknown=False), EXIT_AUTH),
    (OwnerClientError(status=409, code="stale_revision"), EXIT_CONFLICT),
    (OwnerClientError(status=410, code="cursor_expired"), EXIT_CONFLICT),
    (OwnerClientError(status=409, code="idempotency_conflict", outcome_unknown=True), EXIT_CONFLICT),
    (OwnerClientError(status=None, code="network_error", retryable=True), EXIT_UNAVAILABLE),
    (OwnerClientError(status=503, code="dependency_unavailable", retryable=True), EXIT_UNAVAILABLE),
    (OwnerClientError(status=None, code="network_error", outcome_unknown=True), EXIT_UNKNOWN),
    (OwnerClientError(status=502, code="http_error", outcome_unknown=True), EXIT_UNKNOWN),
    (OwnerClientError(status=404, code="not_found"), EXIT_USAGE),
    (UnsupportedOwnerOperation("x"), EXIT_UNAVAILABLE),
    (ValueError("x"), EXIT_USAGE),
    (RuntimeError("x"), EXIT_UNKNOWN),
])
def test_classify_maps_owner_errors_to_exit_codes(exc, expected):
    assert classify(exc)[0] == expected
    assert "synthetic" not in client_session.describe(exc)


# ---- run: server mode -----------------------------------------------------------------------------------------------

def test_server_run_json_stdout_is_only_jsonl_and_flow_is_upload_create_events_result(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server, uploads = FakeOwnerServer(), []
    fake_upload(monkeypatch, calls=uploads)
    last = tmp_path / "last.txt"
    code, out, err = run_cli(["run", "--json", "-o", str(last), "--config", cfg, *ssh_args(key, hosts)], server,
                             stdin="сделай задачу\n")
    assert code == EXIT_OK, err
    events = [json.loads(line) for line in out.splitlines()]  # EVERY stdout line is a JSON object
    kinds = [e["type"] for e in events]
    assert kinds[:2] == ["thread.started", "turn.started"] and kinds[-1] == "turn.completed"
    assert events[0]["thread_id"] == ROOT and events[0]["workspace_revision"] == REF
    assert {"item.started", "item.completed"} <= set(kinds)
    items = [e["item"] for e in events if e["type"] == "item.completed"]
    assert {"command_execution", "agent_message", "file_change"} <= {i["type"] for i in items}
    declined = [i for i in items if i["type"] == "command_execution" and i["status"] == "declined"]
    assert declined and declined[0]["agent"] == "root.1"
    assert any(e["type"] == "server.event" and e["kind"] == "steer_applied" for e in events)
    assert last.read_text() == "готово: файлы записаны"
    assert "загрузка рабочей папки" in err and "результат в staging" in err  # diagnostics only on stderr
    assert uploads and uploads[0]["snapshot"] is not None
    create = next(d for m, p, d in server.calls if (m, p) == ("POST", "/api/tasks"))
    assert create["expected_revision"] is None
    assert create["payload"]["execution"] == "harness" and create["payload"]["server_id"] == NODE
    assert create["payload"]["chat_session_id"] == CHAT and create["payload"]["workspace_revision"] == REF
    assert create["payload"]["goal"].strip() == "сделай задачу"
    order = [p.split("?")[0] for m, p, _ in server.calls]
    assert order.index("/api/v1/royal/sessions") < order.index("/api/tasks") < order.index(f"/api/v1/royal/tasks/{ROOT}/events")
    staging = tmp_path / "work" / ".harness-staging" / "downloads"
    assert [p.read_bytes() for p in staging.rglob("new.py")] == [b"print('server')\n"]


def test_server_run_dash_prompt_reads_stdin_and_plain_mode_prints_only_final_message(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    fake_upload(monkeypatch)
    code, out, err = run_cli(["run", "-", "--config", cfg, *ssh_args(key, hosts)], server, stdin="цель из stdin")
    assert code == EXIT_OK and out == "готово: файлы записаны\n"
    assert next(d for m, p, d in server.calls if p == "/api/tasks" and m == "POST")["payload"]["goal"] == "цель из stdin"


def test_server_run_requires_prompt_and_ssh_inputs(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    fake_upload(monkeypatch)
    with pytest.raises(SystemExit):
        run_cli(["run", "--config", cfg, *ssh_args(key, hosts)], server, stdin="  \n")
    code, out, err = run_cli(["run", "x", "--config", cfg], server)
    assert code == EXIT_USAGE and "--key-file" in err and not [c for c in server.calls if c[1] == "/api/tasks"]


def test_profile_without_owner_never_falls_back_to_local_model(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path, owner=False)
    monkeypatch.setattr(cli, "HttpModel", lambda *a: pytest.fail("model must not be constructed"))
    out, err = io.StringIO(), io.StringIO()
    assert cli.main(["run", "x", "--config", cfg], stdout=out, stderr=err, stdin=Stdin("")) == EXIT_USAGE
    assert "no local fallback" in err.getvalue() and out.getvalue() == ""


@pytest.mark.parametrize("argv", [["server", "status"], ["server", "worker", "restart"],
                                  ["server", "check", "pytest"], ["server", "clean"]])
def test_server_commands_with_profile_but_no_owner_refuse_without_fake_output(tmp_path, argv):
    cfg, key, hosts = write_cfg(tmp_path, owner=False)
    out, err = io.StringIO(), io.StringIO()
    code = cli.main([*argv, "--config", cfg], stdout=out, stderr=err, stdin=Stdin(""))
    assert code == EXIT_USAGE
    assert out.getvalue() == "" and "no local fallback" in err.getvalue() and "--offline" in err.getvalue()
    for fake in ("queued", "статус=running", "CPU", "RAM"):
        assert fake not in out.getvalue() + err.getvalue()
    # the explicit local mode stays available, and is labelled as such
    out, err = io.StringIO(), io.StringIO()
    assert cli.main([*argv, "--offline", "--config", cfg], stdout=out, stderr=err, stdin=Stdin("")) == 0
    assert "offline" in err.getvalue()


def test_unknown_create_outcome_is_not_replayed_and_prints_the_command_id(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    fake_upload(monkeypatch)
    server.fail_next.append(("/api/tasks", 502, b"<html>bad gateway</html>"))
    code, out, err = run_cli(["run", "x", "--json", "--config", cfg, *ssh_args(key, hosts)], server)
    assert code == EXIT_UNKNOWN
    assert sum(1 for m, p, _ in server.calls if (m, p) == ("POST", "/api/tasks")) == 1  # no silent replay
    command = next(d for m, p, d in server.calls if p == "/api/tasks")["command_id"]
    assert command in err and "--command-id" in err
    assert [json.loads(l)["type"] for l in out.splitlines()] == ["error"]
    # explicit repeat with the same id and goal reuses the stored upload and sends the SAME command
    code, out2, err2 = run_cli(["run", "x", "--command-id", command, "--detach", "--config", cfg, *ssh_args(key, hosts)], server)
    assert code == EXIT_OK
    posts = [d for m, p, d in server.calls if (m, p) == ("POST", "/api/tasks")]
    assert [d["command_id"] for d in posts] == [command, command] and posts[0]["payload"] == posts[1]["payload"]
    # same id with another goal is refused locally
    code, _, err3 = run_cli(["run", "different", "--command-id", command, "--detach", "--config", cfg, *ssh_args(key, hosts)], server)
    assert code == EXIT_CONFLICT and "другим запросом" in err3


def test_auth_failure_maps_to_exit_5_without_leaking_the_password(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    client = make_owner(server)
    client.close()  # session lost: every request is 401
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["sessions", "list", "--config", cfg], owner_factory=lambda c: client, stdout=out, stderr=err)
    assert code == EXIT_AUTH and PASSWORD not in err.getvalue() + out.getvalue() and "unauthenticated" in err.getvalue()


def test_detach_creates_the_task_and_does_not_watch_or_cancel(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    fake_upload(monkeypatch)
    code, out, err = run_cli(["run", "x", "--detach", "--json", "--config", cfg, *ssh_args(key, hosts)], server)
    assert code == EXIT_OK and [json.loads(l)["type"] for l in out.splitlines()] == ["thread.started", "turn.started", "turn.completed"]
    assert not [c for c in server.calls if c[1].endswith("/events") or c[1].endswith("/cancel")]


def test_watch_interrupt_leaves_the_server_run_alone(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    fake_upload(monkeypatch)
    client = make_owner(server)
    original = client.events

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    client.events = interrupted
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["run", "x", "--config", cfg, *ssh_args(key, hosts)], owner_factory=lambda c: client, stdin=Stdin(""),
                    stdout=out, stderr=err, runner=local_runner(server))
    assert code == 130 and "НЕ отменена" in err.getvalue() or "продолжается" in err.getvalue()
    assert not [c for c in server.calls if c[1].endswith("/cancel")] and server.state == "running"
    client.events = original


# ---- sessions ---------------------------------------------------------------------------------------------------------

def test_sessions_resume_last_status_events_and_replay_without_duplicates(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    server.step = 1
    code, out, _ = run_cli(["sessions", "list", "--json", "--config", cfg], server)
    assert code == EXIT_OK and json.loads(out)["items"][0]["task_id"] == ROOT
    code, out1, _ = run_cli(["sessions", "events", ROOT, "--json", "--config", cfg], server)
    first = [json.loads(l) for l in out1.splitlines()]
    code, out2, _ = run_cli(["sessions", "events", ROOT, "--json", "--config", cfg], server)  # new process: persisted cursor
    second = [json.loads(l) for l in out2.splitlines()]
    seen = [(e["type"], e.get("item", {}).get("id") or e.get("cursor")) for e in first + second]
    assert len(seen) == len(set(seen)) and first and second  # reconnect continues, no duplicate cursors
    code, out3, _ = run_cli(["sessions", "events", ROOT, "--json", "--from-start", "--config", cfg], server)
    assert len(out3.splitlines()) >= len(first)  # explicit replay
    code, out, _ = run_cli(["sessions", "status", ROOT, "--json", "--config", cfg], server)
    status = json.loads(out)
    assert status["logical"]["state"] in ("running", "done") and "physical" in status
    fake_upload(monkeypatch)
    code, out, err = run_cli(["sessions", "resume", "--last", "--json", "--config", cfg, *ssh_args(key, hosts)], server)
    assert code == EXIT_OK and json.loads(out.splitlines()[0]) == {"type": "thread.started", "thread_id": ROOT}


def test_sessions_steer_resolves_child_label_to_task_uuid_and_reuses_override_id(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    override = str(uuid.uuid4())
    code, out, _ = run_cli(["sessions", "steer", ROOT, "не трогай README", "--agent", "root.2", "--override-id", override,
                            "--json", "--config", cfg], server)
    assert code == EXIT_OK and server.steers[0]["task"] == CHILD2 and server.steers[0]["override_id"] == override
    code, _, err = run_cli(["sessions", "steer", ROOT, "x", "--agent", "root.9", "--config", cfg], server)
    assert code == EXIT_USAGE and len(server.steers) == 1  # unknown labels are never guessed
    run_cli(["sessions", "steer", ROOT, "x", "--agent", CHILD1, "--config", cfg], server)
    assert server.steers[1]["task"] == CHILD1


def test_cancel_pause_are_explicit_commands_with_expected_revision(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, _ = run_cli(["sessions", "pause", ROOT, "--config", cfg, "--reason", "нужна пауза"], server)
    assert code == EXIT_OK
    pause = next(d for m, p, d in server.calls if p.endswith("/pause"))
    assert pause["expected_revision"] == "3" and pause["payload"] == {"reason": "нужна пауза"}
    code, _, _ = run_cli(["sessions", "cancel", ROOT, "--tree", "--config", cfg], server)
    cancel = next(d for m, p, d in server.calls if p.endswith("/cancel"))
    assert code == EXIT_OK and cancel["payload"] == {"subtree": True} and server.state == "cancelled"


@pytest.mark.parametrize("cmd", ["archive", "unarchive"])
def test_archive_is_unavailable_not_emulated(tmp_path, cmd):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, err = run_cli(["sessions", cmd, ROOT, "--config", cfg], server)
    assert code == EXIT_UNAVAILABLE and "недоступно" in err and not [c for c in server.calls if c[0] == "POST" and c[1] != "/api/auth/login"]


def test_fork_creates_new_task_over_same_immutable_revision(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, _ = run_cli(["sessions", "fork", ROOT, "новая цель", "--config", cfg], server)
    assert code == EXIT_OK and out.strip() == ROOT
    payload = server.created[0]["payload"]
    assert payload["workspace_revision"] == REF and payload["goal"] == "новая цель" and payload["execution"] == "harness"


def test_local_sessions_fork_and_cancel_are_unavailable_without_server(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[workspace]\nroot = "{work}"\n[session]\ndir = "{tmp_path / "s"}"\n')
    for argv in (["sessions", "fork", "x", "p"], ["sessions", "cancel", "x"], ["sessions", "archive", "x"]):
        out, err = io.StringIO(), io.StringIO()
        assert cli.main([*argv, "--config", str(cfg)], stdout=out, stderr=err) == EXIT_UNAVAILABLE and "недоступно" in err.getvalue()


# ---- server commands, doctor, sync -----------------------------------------------------------------------------------

def test_server_worker_check_clean_are_unavailable_and_status_is_the_node_profile(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    for argv in (["server", "worker", "restart"], ["server", "check", "pytest"], ["server", "clean"]):
        code, out, err = run_cli([*argv, "--config", cfg], server)
        assert code == EXIT_UNAVAILABLE and "unsupported_by_server" in err
    # Only the capability probe (GET) went out; no operation command was ever sent to a server without the capability.
    assert [c for c in server.calls if c[0] == "POST" and "/api/harness/" in c[1]] == []
    code, out, err = run_cli(["server", "status", "--config", cfg], server)
    assert code == EXIT_OK and "approval=active" in out and "не готовность модели" in err
    assert ("GET", f"/api/roy/nodes/{NODE}", None) in server.calls


def test_doctor_json_is_stable_dictionary_and_metrics_are_not_model_readiness(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, _ = run_cli(["doctor", "--json", "--config", cfg, "--key-file", str(key)], server)
    report = json.loads(out)
    assert report["schema"] == "harness.doctor.v1" and code == EXIT_OK
    checks = report["checks"]
    assert checks["server.auth"]["status"] == "ok" and checks["server.node"]["status"] == "ok"
    assert checks["server.metrics"]["status"] == "warn" and "stale" in checks["server.metrics"]["detail"]
    assert checks["server.model"]["status"] == "warn" and "unverified" in checks["server.model"]["detail"]
    assert checks["server.jev"]["status"] == "warn" and "workspace_boundary" in checks
    server.metrics_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    _, fresh, _ = run_cli(["doctor", "--json", "--config", cfg], server)
    assert json.loads(fresh)["checks"]["server.metrics"]["status"] == "ok" and "не готовность модели/JEV" in json.loads(fresh)["checks"]["server.metrics"]["detail"]
    code, summary, _ = run_cli(["doctor", "--summary", "--config", cfg], server)
    assert "[WARN] server.model" in summary and "workspace_boundary" not in summary


def test_doctor_non_ok_check_changes_exit_code(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path, node=False)
    server = FakeOwnerServer()
    code, out, _ = run_cli(["doctor", "--json", "--config", cfg], server)
    assert code == EXIT_PARTIAL and json.loads(out)["checks"]["server.node"]["status"] == "fail"
    client = make_owner(server)
    client.close()
    out_, err_ = io.StringIO(), io.StringIO()
    code = cli.main(["doctor", "--json", "--config", cfg], owner_factory=lambda c: client, stdout=out_, stderr=err_)
    assert code == EXIT_AUTH and json.loads(out_.getvalue())["checks"]["server.auth"]["status"] == "fail"


def test_sync_download_run_diff_conflict_apply_and_rollback(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    server.result_files = {"hello.py": b"print('server')\n", "added.py": b"new\n"}
    ssh = ssh_args(key, hosts)
    code, out, err = run_cli(["sync", "download", "--run", RUN, "--staging-id", "dl1", "--json", "--config", cfg, *ssh], server)
    assert code == EXIT_OK and json.loads(out)["files"] == ["added.py", "hello.py"]
    code, out, _ = run_cli(["sync", "diff", "--staging-id", "dl1", "--json", "--fail-on-conflict", "--config", cfg], server)
    assert code == EXIT_CONFLICT and json.loads(out)["conflicts"] == ["hello.py"]  # no baseline: both sides differ
    code, out, err = run_cli(["sync", "apply", "--staging-id", "dl1", "--json", "--config", cfg], server)
    applied = json.loads(out)
    assert code == EXIT_OK and applied["applied"] == ["added.py"] and applied["conflict_copies"] == ["hello.py.conflict-dl1"]
    assert (tmp_path / "work" / "hello.py").read_text() == "print('local')\n"  # local edit never overwritten
    code, out, err = run_cli(["sync", "rollback", "--staging-id", "dl1", "--rollback-id", applied["rollback_id"],
                              "--json", "--config", cfg], server)
    assert code == EXIT_OK and json.loads(out)["status"] == "rolled_back" and not (tmp_path / "work" / "added.py").exists()


def test_sync_download_run_retry_uses_matching_input_revision_for_diff(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    work = tmp_path / "work"
    server = FakeOwnerServer()
    server.result_files = {"blob.bin": b"\x00new", "hello.py": b"server\n"}
    server.result_deleted = ["old.txt"]
    (work / "blob.bin").write_bytes(b"\x00old")
    (work / "old.txt").write_bytes(b"to delete")
    StateStore(load(cfg)).update(ROOT, workspace_revision=REF, base_hashes={
        name: hashlib.sha256(data).hexdigest() for name, data in {
            "blob.bin": b"\x00old", "old.txt": b"to delete", "hello.py": b"base\n",
        }.items()
    })
    args = ["--config", cfg, "--staging-id", "dl-retry", "--json"]

    def stage_download(*, runner=None):
        result = make_owner(server).run_result(RUN)
        return client_session.stage_run_output(
            load(cfg), result, staging_id="dl-retry",
            key_resolver=lambda _ref: key, known_hosts_lines=hosts.read_text().splitlines(),
            runner=runner or local_runner(server),
        )

    first = stage_download()
    receipt = work / ".harness-staging" / "revisions" / "dl-retry.json"
    first_receipt = receipt.read_bytes()

    def no_transfer(*args, **kwargs):
        raise AssertionError("matching staged result must be verified without rsync")

    retried = stage_download(runner=no_transfer)
    assert retried.download.file_hashes == first.download.file_hashes
    assert receipt.read_bytes() == first_receipt
    code, out, _ = run_cli(["sync", "diff", *args, "--fail-on-conflict"], server)
    assert code == EXIT_CONFLICT
    entries = {entry["path"]: entry for entry in json.loads(out)["entries"]}
    assert {p: e["status"] for p, e in entries.items()} == {
        "blob.bin": "modified", "old.txt": "deleted", "hello.py": "conflict",
    }
    assert "Binary file" in entries["blob.bin"]["unified_diff"]
    code, out, err = run_cli(["sync", "apply", *args, "--files", "blob.bin", "old.txt", "hello.py"], server)
    assert code == EXIT_OK, err
    applied = json.loads(out)
    assert (work / "blob.bin").read_bytes() == b"\x00new" and not (work / "old.txt").exists()
    assert (work / "hello.py").read_bytes() == b"print('local')\n"
    assert (work / "hello.py.conflict-dl-retry").read_bytes() == b"server\n"
    code, out, err = run_cli(["sync", "rollback", *args, "--rollback-id", applied["rollback_id"]], server)
    assert code == EXIT_OK, err
    assert (work / "blob.bin").read_bytes() == b"\x00old" and (work / "old.txt").read_bytes() == b"to delete"
    assert not (work / "hello.py.conflict-dl-retry").exists()
    staged = work / ".harness-staging" / "downloads" / "dl-retry" / "blob.bin"
    staged.write_bytes(b"tampered")
    with pytest.raises(TransportError, match="does not match the server manifest"):
        stage_download(runner=no_transfer)
    assert staged.read_bytes() == b"tampered"
    code, _, err = run_cli(["sync", "diff", *args], server)
    assert code != EXIT_OK and "does not match the saved server manifest" in err


def test_password_comes_from_environment_or_0600_file_only(tmp_path):
    cfg_path, _, _ = write_cfg(tmp_path)
    from sqwidix.config import ConfigError, load

    cfg = load(cfg_path)
    assert client_session.read_password(cfg, {"SQWIDIX_OWNER_PASSWORD": "from-env"}) == "from-env"
    with pytest.raises(ConfigError):
        client_session.read_password(cfg, {})
    secret = tmp_path / "owner.key"
    secret.write_text("OWNER_PASSWORD=from-file\n")
    secret.chmod(0o644)
    text = Path(cfg_path).read_text().replace('api_base = "https://owner.invalid"', f'api_base = "https://owner.invalid"\npassword_file = "{secret}"')
    Path(cfg_path).write_text(text)
    with pytest.raises(ConfigError):
        client_session.read_password(load(cfg_path), {})  # group/other readable: refused
    secret.chmod(0o600)
    assert client_session.read_password(load(cfg_path), {}) == "from-file"
    assert "from-file" not in repr(load(cfg_path))


def test_http_origin_is_refused_for_the_owner_client(tmp_path):
    cfg_path, _, _ = write_cfg(tmp_path)
    text = Path(cfg_path).read_text().replace("https://owner.invalid", "http://owner.invalid")
    Path(cfg_path).write_text(text)
    from sqwidix.config import ConfigError, load

    with pytest.raises(ConfigError):
        client_session.open_owner_client(load(cfg_path), environ={"SQWIDIX_OWNER_PASSWORD": "x"})


# ---- offline mode stays separate and explicit -------------------------------------------------------------------------

def test_offline_run_json_emits_jsonl_and_offline_flag_is_required_with_a_server_profile(tmp_path):
    from conftest import FakeBridge, FakeModel, act, make_deps

    cfg, _, _ = write_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([act("write", path="a.txt", content="x"), act("finish", summary="локально готово")]), FakeBridge())
    out, err = io.StringIO(), io.StringIO()
    last = tmp_path / "last.md"
    code = cli.main(["run", "--offline", "--mode", "ultra", "--json", "-o", str(last), "-", "--config", cfg], deps, stdin=Stdin("локальная цель"),
                    stdout=out, stderr=err)
    events = [json.loads(l) for l in out.getvalue().splitlines()]
    assert code == 0 and events[0]["type"] == "thread.started" and events[-1]["type"] == "turn.completed"
    assert any(e["type"] == "item.completed" and e["item"]["type"] == "agent_message" and e["item"]["text"] == "локально готово"
              for e in events)
    assert last.read_text() == "локально готово"
    assert "шаг" in err.getvalue() or err.getvalue() != ""  # diagnostics are on stderr, never stdout
    assert "шаг 1" not in out.getvalue()


# ---- review fixes: server group errors, export cursor, resume/fork --last PROMPT ----------------------------------------

def _failing_owner(exc):
    def factory(cfg):
        raise exc
    return factory


@pytest.mark.parametrize("argv", [["server", "status"], ["server", "worker", "restart"], ["server", "check", "pytest"], ["server", "clean"]])
def test_server_group_maps_login_and_network_failures_to_exit_codes_without_traceback(tmp_path, argv):
    cfg, _, _ = write_cfg(tmp_path)
    cases = [
        (OwnerClientError(status=401, code="invalid_credentials", login_required=True), EXIT_AUTH),
        (OwnerClientError(status=None, code="network_error", retryable=True), EXIT_UNAVAILABLE),
        (cli.ConfigError("нет пароля владельца"), EXIT_USAGE),
    ]
    for exc, expected in cases:
        out, err = io.StringIO(), io.StringIO()
        code = cli.main([*argv, "--config", cfg], owner_factory=_failing_owner(exc), stdout=out, stderr=err)
        assert code == expected and PASSWORD not in out.getvalue() + err.getvalue()
        assert "Traceback" not in err.getvalue()


def test_server_status_without_owner_password_is_a_usage_error(tmp_path, monkeypatch):
    cfg, _, _ = write_cfg(tmp_path)
    monkeypatch.delenv("SQWIDIX_OWNER_PASSWORD", raising=False)
    monkeypatch.delenv("SQWIDIX_OWNER_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("HARNESS_OWNER_PASSWORD", raising=False)
    monkeypatch.delenv("HARNESS_OWNER_PASSWORD_FILE", raising=False)
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["server", "status", "--config", cfg], stdout=out, stderr=err)
    assert code in (EXIT_USAGE, EXIT_AUTH) and "Traceback" not in err.getvalue()


def test_sessions_export_is_repeatable_and_does_not_consume_the_shared_event_cursor(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    server.step = 100
    code, md1, _ = run_cli(["sessions", "export", ROOT, "--config", cfg], server)
    code2, md2, _ = run_cli(["sessions", "export", ROOT, "--config", cfg], server)
    assert code == code2 == EXIT_OK and md1 == md2 and md1.count("\n- ") >= 3
    code, out, _ = run_cli(["sessions", "events", ROOT, "--json", "--config", cfg], server)
    assert code == EXIT_OK and len(out.splitlines()) >= 3  # export did not advance the persisted cursor


def test_resume_and_fork_last_take_the_positional_as_the_prompt(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    server.step = 100
    fake_upload(monkeypatch)
    code, out, err = run_cli(["sessions", "resume", "--last", "добавь тесты", "--json", "--config", cfg, *ssh_args(key, hosts)], server)
    assert code == EXIT_OK and len(server.steers) == 1 and "добавь тесты" in json.dumps(server.steers, ensure_ascii=False)
    server2 = FakeOwnerServer()
    code, out, err = run_cli(["sessions", "fork", "--last", "новая цель", "--config", cfg], server2)
    assert code == EXIT_OK and server2.created[0]["payload"]["goal"] == "новая цель"
    # ambiguous: id AND prompt together with --last
    code, _, err = run_cli(["sessions", "resume", "--last", ROOT, "x", "--config", cfg], FakeOwnerServer())
    assert code == EXIT_USAGE


@pytest.mark.parametrize("exc,expected", [
    (OwnerClientError(status=401, code="invalid_credentials", login_required=True), EXIT_AUTH),
    (OwnerClientError(status=403, code="forbidden"), EXIT_AUTH),
    (OwnerClientError(status=None, code="network_error", retryable=True), EXIT_UNAVAILABLE),
    (OwnerClientError(status=503, code="unavailable", retryable=True), EXIT_UNAVAILABLE),
    (cli.ConfigError("нет пароля владельца"), EXIT_USAGE),
])
def test_doctor_login_failure_exit_code_keeps_its_class(tmp_path, exc, expected):
    cfg, _, _ = write_cfg(tmp_path)
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["doctor", "--json", "--config", cfg], owner_factory=_failing_owner(exc), stdout=out, stderr=err)
    report = json.loads(out.getvalue())
    assert code == expected and report["checks"]["server.auth"]["status"] == "fail" and PASSWORD not in out.getvalue() + err.getvalue()


@pytest.mark.parametrize("exc,expected", [
    (OwnerClientError(status=None, code="network_error", retryable=True), EXIT_UNAVAILABLE),
    (OwnerClientError(status=401, code="unauthenticated", login_required=True), EXIT_AUTH),
])
def test_doctor_session_check_failure_exit_code_keeps_its_class(tmp_path, exc, expected):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    client = make_owner(server)

    def broken_session():
        raise exc

    client.session = broken_session
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["doctor", "--json", "--config", cfg], owner_factory=lambda c: client, stdout=out, stderr=err)
    assert code == expected and json.loads(out.getvalue())["checks"]["server.auth"]["status"] == "fail"


@pytest.mark.parametrize("cmd", ["pause", "unpause", "cancel"])
def test_sessions_control_json_stdout_is_only_machine_output(tmp_path, cmd):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    if cmd == "unpause":
        assert run_cli(["sessions", "pause", ROOT, "--config", cfg], server)[0] == EXIT_OK
        server.tasks[ROOT]["holds"] = [{"kind": "owner", "hold_id": "00000000-0000-0000-0000-0000000000b1"}]
    code, out, err = run_cli(["sessions", cmd, ROOT, "--json", "--config", cfg], server)
    assert code == EXIT_OK
    lines = [json.loads(line) for line in out.splitlines()]
    assert len(lines) == 1 and lines[0]["type"] == f"session.{cmd}" and lines[0]["task_id"] == ROOT and lines[0]["accepted"] is True
    assert "принято сервером" in err and "принято сервером" not in out


def test_sessions_unpause_without_owner_pause_json_reports_error_object(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, err = run_cli(["sessions", "unpause", ROOT, "--json", "--config", cfg], server)
    assert code == EXIT_CONFLICT and "нет паузы" in err
    assert [json.loads(line)["type"] for line in out.splitlines()] == ["error"]


def test_sessions_show_json_carries_the_task_tree_for_child_selection(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, err = run_cli(["sessions", "show", ROOT, "--json", "--config", cfg], server)
    assert code == EXIT_OK, err
    view = json.loads(out)
    assert [child["task_id"] for child in view["tree"]["tree"]["children"]] == [CHILD1, CHILD2]
    assert view["tree"]["total"] == 3 and view["logical"]["state"] == "running"
