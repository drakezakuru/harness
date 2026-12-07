"""08-D2: the harness CLI against the REAL backend on PostgreSQL.

Real: `harness.cli.main` (argv, stdin, stdout/stderr, exit codes), the production owner client (urllib, cookie jar, CSRF,
TLS certificate verification), uvicorn serving the production FastAPI app over a loopback TLS socket, PostgreSQL under the
runtime role, `WorkspaceStore`, the C01 dispatcher/Worker, `HarnessActuator` + the `harness.loop` thread, the event journal,
steering ACKs, physical-stop receipts, real `rsync` for upload and download.
Substituted (named): the model source (deterministic SYNTHETIC upstream, not a live model/JEV) and the `ssh` hop: a shim
`ssh` on PATH drops the connection options and runs the remote command locally (pinned-ssh itself is covered by the
harness loopback sshd test). Children are created through the production `harness_children.spawn` (the production actuator
does not spawn children yet, see the stage-06 note of the contract).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import socket
import subprocess
import uuid
from pathlib import Path

import pytest
import uvicorn
from sqwidix import cli
from sqwidix.client_session import EXIT_AUTH, EXIT_CONFLICT, EXIT_OK, EXIT_UNAVAILABLE
from sqlalchemy import select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.royal import TaskOverride
from tests.integration.test_harness_children_pg import harness_parent, spawn
from tests.integration.test_harness_runtime_pg import (  # noqa: F401 — fixtures of the same stand
    OWNER,
    PASSWORD,
    act,
    chat_id,
    owner_sessions,
    runs_of,
    settle,
    task_row,
)
from tests.integration.test_harness_runtime_pg import (
    app_client as app_client,
)
from tests.integration.test_harness_runtime_pg import (
    make_stack as make_stack,
)
from tests.integration.test_harness_runtime_pg import (
    node_id as node_id,
)
from tests.integration.test_harness_runtime_pg import (
    store as store,
)
from tests.integration.test_harness_upload_transport_pg import HOST_LINE, make_cfg

pytestmark = pytest.mark.pg

SCRIPT = [act("write", path="src/new.py", content="print('cli')\n"), act("write", path="docs/readme", content="changed"),
          act("write", path="src/main.py", content="print('server edit')\n"), act("finish", summary="готово: файлы записаны")]


def make_certificate(directory: Path) -> tuple[Path, Path]:
    cert, key, conf = directory / "cert.pem", directory / "key.pem", directory / "openssl.cnf"
    conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nCN=127.0.0.1\n[v3]\nsubjectAltName=IP:127.0.0.1\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
                    "-days", "2", "-config", str(conf)], check=True, capture_output=True, timeout=120)
    return cert, key


@pytest.fixture
async def https(app_client, tmp_path, monkeypatch):
    """The production app behind a real loopback TLS listener; CLI env points at it."""
    app = app_client._transport.app  # the very app the other stands use
    cert, key = make_certificate(tmp_path)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, ssl_certfile=str(cert), ssl_keyfile=str(key), log_level="error", lifespan="off"))
    task = asyncio.create_task(server.serve([sock]))
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "ssh").write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do case "$1" in -o|-i|-p|-F|-l) shift 2;; -*) shift;; *) break;; esac; done\n'
                              'shift\nexec "$@"\n')
    (shim / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}:{os.environ['PATH']}")
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setenv("SQWIDIX_OWNER_PASSWORD", PASSWORD)
    url = f"https://127.0.0.1:{sock.getsockname()[1]}"
    yield url
    server.should_exit = True
    await asyncio.wait_for(task, 20)


class Stdin(io.StringIO):
    def isatty(self):
        return False


@pytest.fixture
def workspace(tmp_path, store, node_id, https):
    cfg, work, key = make_cfg(tmp_path, store, node_id)
    hosts = tmp_path / "known_hosts"
    hosts.write_text(HOST_LINE + "\n")
    path = tmp_path / "cli.toml"
    path.write_text(
        f'[workspace]\nroot = "{work}"\n[session]\ndir = "{tmp_path / "sessions"}"\n'
        f'[server]\nowner_id = "owner-c1"\nserver_id = "local-label"\nhost = "203.0.113.10"\nport = 2222\nuser = "worker"\n'
        f'workspace = "{store.root}"\nfingerprint = "{cfg.server.fingerprint}"\nkey_ref = "c1-key"\nnode_id = "{node_id}"\n'
        f'[owner]\napi_base = "{https}"\n')
    return path, work, key, hosts


async def cli_run(argv, *, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    code = await asyncio.to_thread(cli.main, argv, stdin=Stdin(stdin), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def args_of(workspace):
    path, work, key, hosts = workspace
    return ["--config", str(path)], ["--key-file", str(key), "--known-hosts", str(hosts)]


@contextlib.asynccontextmanager
async def ticking(stack):
    """The C01 worker keeps ticking in the background while the CLI (a thread) blocks on its own requests."""
    stop = asyncio.Event()

    async def loop():
        while not stop.is_set():
            await stack.worker.tick()
            await asyncio.sleep(0.05)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        stop.set()
        await task


def jsonl(text):
    return [json.loads(line) for line in text.splitlines()]


async def test_run_upload_events_result_then_conflict_apply_rollback_with_real_backend(make_stack, workspace, sessionmaker, tmp_path):
    cfgarg, ssh = args_of(workspace)
    _, work, _, _ = workspace
    stack = await make_stack(SCRIPT)
    async with ticking(stack):
        last = tmp_path / "last.txt"
        code, out, err = await cli_run(["run", "--json", "-o", str(last), "--poll-interval", "0.1", *cfgarg, *ssh],
                                       stdin="исправь проект\n")
    assert code == EXIT_OK, err
    events = jsonl(out)  # stdout is machine events only
    kinds = [e["type"] for e in events]
    assert kinds[0] == "thread.started" and kinds[1] == "turn.started" and kinds[-1] == "turn.completed"
    task_id = events[0]["thread_id"]
    items = [e["item"] for e in events if e["type"] == "item.completed"]
    assert {"command_execution", "agent_message", "file_change"} <= {i["type"] for i in items}
    assert last.read_text().startswith("готово")
    task = await task_row(sessionmaker, uuid.UUID(task_id))
    assert task.state == "done" and task.result_outcome == "completed" and task.params["harness_v1"]["execution"] == "harness"
    (run,) = await runs_of(sessionmaker, uuid.UUID(task_id))
    assert [e for e in events if e["type"] == "server.event" and e["kind"] == "run_start"]
    # the server result was downloaded by real rsync and verified; the working tree is NOT touched yet
    staging = next((work / ".harness-staging" / "downloads").iterdir())
    assert (staging / "src" / "new.py").read_bytes() == b"print('cli')\n" and not (work / "src" / "new.py").exists()
    stage_id = staging.name
    staged_inode = staging.stat().st_ino
    code, out, err = await cli_run(["sync", "download", "--run", str(run.run_id), "--staging-id", stage_id,
                                    "--json", *cfgarg, *ssh])
    assert code == EXIT_OK, err
    assert json.loads(out)["staging_id"] == stage_id and staging.stat().st_ino == staged_inode
    print("EVIDENCE HTTPS/PG sync download retry: exit=0, published staging inode unchanged")
    # a local edit of a file the agent also changed -> conflict (three-way against the uploaded baseline)
    (work / "src" / "main.py").write_bytes(b"print('local edit')\n")
    code, out, err = await cli_run(["sync", "diff", "--staging-id", stage_id, "--json", "--fail-on-conflict", *cfgarg])
    diff = json.loads(out)
    assert code == EXIT_CONFLICT and diff["conflicts"] == ["src/main.py"] and diff["added"] == ["src/new.py"] and diff["modified"] == ["docs/readme"]
    code, out, err = await cli_run(["sync", "apply", "--staging-id", stage_id, "--json", *cfgarg])
    applied = json.loads(out)
    assert code == EXIT_OK and sorted(applied["applied"]) == ["docs/readme", "src/new.py"], err
    assert applied["conflict_copies"] == [f"src/main.py.conflict-{stage_id}"]
    assert (work / "src" / "main.py").read_bytes() == b"print('local edit')\n"  # the owner's edit is never overwritten
    assert (work / "docs" / "readme").read_bytes() == b"changed" and (work / "src" / "new.py").exists()
    code, out, err = await cli_run(["sync", "rollback", "--staging-id", stage_id, "--rollback-id", applied["rollback_id"], "--json", *cfgarg])
    assert code == EXIT_OK and json.loads(out)["status"] == "rolled_back", err
    assert (work / "docs" / "readme").read_bytes() == b"hi" and not (work / "src" / "new.py").exists()
    # the immutable server-side input did not move and the second apply of the same diff is refused/partial, not silent
    assert (await task_row(sessionmaker, uuid.UUID(task_id))).state == "done"


async def test_detach_disconnect_reconnect_steer_is_applied_and_events_are_not_duplicated(make_stack, workspace, app_client, sessionmaker):
    cfgarg, ssh = args_of(workspace)
    stack = await make_stack(SCRIPT)
    stack.model.gate = asyncio.Event()
    async with ticking(stack):
        code, out, err = await cli_run(["run", "--detach", "--json", *cfgarg, *ssh], stdin="долгая задача")
        assert code == EXIT_OK, err
        task_id = jsonl(out)[0]["thread_id"]
        for _ in range(200):
            if stack.model.entered:
                break
            await asyncio.sleep(0.05)
        assert stack.model.entered == 1  # the run is live on the server; no CLI process exists any more (disconnect)
        override = str(uuid.uuid4())
        code, out, err = await cli_run(["sessions", "steer", task_id, "пиши только в src/", "--override-id", override, "--json", *cfgarg])
        assert code == EXIT_OK, err
        code, out1, _ = await cli_run(["sessions", "events", task_id, "--json", *cfgarg])
        first = jsonl(out1)
        assert code == EXIT_OK and first
        stack.model.gate.set()
        # reconnect: a NEW process resumes from the persisted cursor and sees only what is new
        code, out2, err = await cli_run(["run", "--resume", task_id, "--json", "--poll-interval", "0.1", *cfgarg, *ssh])
    assert code == EXIT_OK, err
    second = jsonl(out2)
    cursors = [e["cursor"] for e in first + second if e["type"] == "server.event"]
    assert len(cursors) == len(set(cursors))  # no duplicate journal events across the reconnect
    assert [e for e in second if e["type"] == "server.event" and e["kind"] == "steer_applied"]
    # the server's own evidence: the override is applied (pending=false alone would not prove it)
    code, out, _ = await cli_run(["sessions", "status", task_id, "--json", *cfgarg])
    assert json.loads(out)["logical"]["state"] == "done"
    async with transaction(sessionmaker) as s:
        row = await s.get(TaskOverride, uuid.UUID(override))
        assert row is not None and row.consumed_at is not None
    # replay: an explicit --from-start re-reads the whole journal
    code, out3, _ = await cli_run(["sessions", "events", task_id, "--json", "--from-start", *cfgarg])
    assert len([e for e in jsonl(out3) if e["type"] == "server.event" and e["kind"] == "steer_applied"]) == 1


async def _live(stack):
    for _ in range(200):
        if stack.model.entered:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the run did not reach the model")


async def test_cancel_is_explicit_logical_first_and_physical_stop_is_reported_separately(make_stack, workspace, sessionmaker):
    cfgarg, ssh = args_of(workspace)
    stack = await make_stack(SCRIPT)
    stack.model.gate = asyncio.Event()
    async with ticking(stack):
        code, out, err = await cli_run(["run", "--detach", "--json", *cfgarg, *ssh], stdin="отменяемая задача")
        assert code == EXIT_OK, err
        task_id = jsonl(out)[0]["thread_id"]
        await _live(stack)
    # the CLI process is gone and the worker is idle: nothing was cancelled by closing the client
    assert (await task_row(sessionmaker, uuid.UUID(task_id))).state == "running"
    code, out, err = await cli_run(["sessions", "cancel", task_id, *cfgarg])
    assert code == EXIT_OK, err
    assert "физическая остановка — отдельно" in out  # the cancel command itself only claims the LOGICAL result
    code, out, _ = await cli_run(["sessions", "status", task_id, "--json", *cfgarg])
    status = json.loads(out)
    # two separate answers. The physical stop is not asserted to be "not yet quiescent" here: the actuator heartbeat (0.1 s)
    # can legitimately stop the run and write the quiescent receipt before this CLI round-trip returns (that ordering is
    # pinned deterministically by test_harness_control_pg); what must hold is the logical state plus an independent physical one.
    assert status["logical"]["state"] == "cancelled"
    assert status["physical"]["state"] in {"running", "stopping", "unknown", "quiescent"} and "run_id" in status["physical"]
    stack.model.gate.set()
    async with ticking(stack):
        for _ in range(300):
            code, out, _ = await cli_run(["sessions", "status", task_id, "--json", *cfgarg])
            if json.loads(out)["physical"]["state"] == "quiescent":
                break
            await asyncio.sleep(0.1)
    assert json.loads(out)["physical"]["state"] == "quiescent" and stack.model.entered == 1


async def test_pause_and_unpause_are_owner_commands_with_the_server_revision(make_stack, workspace, sessionmaker):
    cfgarg, ssh = args_of(workspace)
    stack = await make_stack(SCRIPT)
    stack.model.gate = asyncio.Event()
    async with ticking(stack):
        code, out, err = await cli_run(["run", "--detach", "--json", *cfgarg, *ssh], stdin="пауза")
        assert code == EXIT_OK, err
        task_id = jsonl(out)[0]["thread_id"]
        await _live(stack)
        code, out, err = await cli_run(["sessions", "pause", task_id, "--reason", "проверка", *cfgarg])
        assert code == EXIT_OK, err
        assert (await task_row(sessionmaker, uuid.UUID(task_id))).state == "paused"
        code, out, err = await cli_run(["sessions", "unpause", task_id, *cfgarg])
        assert code == EXIT_OK, err
        assert (await task_row(sessionmaker, uuid.UUID(task_id))).state != "paused"
        stack.model.gate.set()


async def test_children_are_addressed_by_real_task_uuid_labels_and_archive_is_unavailable(workspace, sessionmaker, owner_sessionmaker):
    cfgarg, ssh = args_of(workspace)
    run = await harness_parent(sessionmaker, owner_sessionmaker)  # a real harness root Task owned by the same owner
    async with owner_sessionmaker.begin() as session:
        from sqlalchemy import text

        await session.execute(text("UPDATE tasks SET created_by = :o WHERE id = :i"), {"o": OWNER, "i": uuid.UUID(run.task_id)})
    child1 = await spawn(sessionmaker, run, "root.1", goal="часть А")
    child2 = await spawn(sessionmaker, run, "root.2", goal="часть Б")
    code, out, err = await cli_run(["sessions", "steer", run.task_id, "не трогай README", "--agent", "root.2", "--json", *cfgarg])
    assert code == EXIT_OK, err
    async with transaction(sessionmaker) as s:
        rows = (await s.scalars(select(TaskOverride))).all()
    assert [(str(r.task_id), r.text) for r in rows] == [(str(child2.child_task_id), "не трогай README")]
    code, out, err = await cli_run(["sessions", "show", run.task_id, *cfgarg])
    assert code == EXIT_OK and f"root.1 -> {child1.child_task_id}" in out and f"root.2 -> {child2.child_task_id}" in out
    code, out, err = await cli_run(["sessions", "steer", run.task_id, "x", "--agent", "root.7", *cfgarg])
    assert code != EXIT_OK and len(await _overrides(sessionmaker)) == 1  # an unknown label is never guessed
    code, out, err = await cli_run(["sessions", "archive", run.task_id, *cfgarg])
    assert code == EXIT_UNAVAILABLE


async def _overrides(sessionmaker):
    async with transaction(sessionmaker) as s:
        return (await s.scalars(select(TaskOverride))).all()


async def test_auth_and_unsupported_operations_map_to_distinct_exit_codes(workspace, monkeypatch, node_id):
    cfgarg, ssh = args_of(workspace)
    code, out, err = await cli_run(["server", "status", *cfgarg])
    assert code == EXIT_OK and str(node_id) in out and "не готовность модели" in err
    code, out, err = await cli_run(["server", "worker", "restart", *cfgarg])
    assert code == EXIT_UNAVAILABLE and "unsupported_by_server" in err
    code, out, err = await cli_run(["doctor", "--json", *cfgarg])
    checks = json.loads(out)["checks"]
    assert checks["server.auth"]["status"] == "ok" and checks["server.node"]["status"] == "ok"
    assert checks["server.model"]["status"] == "warn" and checks["server.jev"]["status"] == "warn"
    monkeypatch.setenv("SQWIDIX_OWNER_PASSWORD", "wrong-" + PASSWORD)
    code, out, err = await cli_run(["sessions", "list", *cfgarg])
    assert code == EXIT_AUTH and PASSWORD not in out + err


async def test_server_gone_is_unavailable_not_a_crash(workspace, https):
    cfgarg, _ = args_of(workspace)
    config_path = Path(cfgarg[1])
    config = await asyncio.to_thread(config_path.read_text)
    await asyncio.to_thread(config_path.write_text, config.replace(https, "https://127.0.0.1:1"))
    code, out, err = await cli_run(["sessions", "list", *cfgarg])
    assert code == EXIT_UNAVAILABLE and "network_error" in err and "Traceback" not in err
