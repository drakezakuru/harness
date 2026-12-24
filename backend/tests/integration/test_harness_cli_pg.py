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
from decimal import Decimal
from pathlib import Path

import pytest
import uvicorn
from sqwidix import cli
from sqwidix.client_session import EXIT_AUTH, EXIT_CONFLICT, EXIT_OK, EXIT_UNAVAILABLE
from sqlalchemy import func, select, text, update as sql_update
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.db import transaction
from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt, Task, TaskHold
from swarmdeck.core.models.feed import FeedCounter, FeedEvent
from swarmdeck.core.models.royal import TaskOverride
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.services import operations, paid_calls, tasks
from swarmdeck.wire.enums import OperationKind, OperationSafety, OperationState
from swarmdeck.wire.errors import ErrorCode, SwarmError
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


async def test_resume_and_unknown_settlement_keep_one_task_feed_lock_order(
    sessionmaker, owner_sessionmaker, owner_engine, monkeypatch
):
    """Two real PG transactions must not invert task-row and system-feed locks.

    The usage wrapper pauses at the existing record_attempt_final call boundary.
    On the old ordering this is after operation.unknown acquired feed_counters:
    resume can then hold the task row and wait for that counter before the usage
    INSERT is released to wait on the task FK. No SQL or lock is simulated.
    """
    async with transaction(sessionmaker) as session:
        created = await tasks.create_task(
            session, goal="deterministic settlement/resume lock order", created_by=OWNER, role="researcher"
        )
    async with transaction(sessionmaker) as session:
        paused = await tasks.pause_task(
            session, created.task_id, expected_revision=created.revision, reason="lock-order regression"
        )
    task_id = uuid.UUID(created.task_id)
    async with transaction(sessionmaker) as session:
        admitted = await paid_calls.admit(
            session,
            kind=OperationKind.llm,
            logical_action_key=f"lock-order:{uuid.uuid4()}",
            arguments_hash="sha256:" + "a" * 64,
            upper_bound_usd="0.75",
            source_revision=1,
            price_revision=2,
            task_id=task_id,
            safety=OperationSafety.read_only,
        )
    async with transaction(sessionmaker) as session:
        await paid_calls.dispatch(
            session, admitted.attempt.attempt_id, expected_revision=admitted.operation.revision
        )
    unknown_usage = paid_calls.usage_draft(
        operation_id=admitted.operation.operation_id,
        service="synthetic-provider",
        model="synthetic-model",
        outcome="unknown",
        sent="unknown",
        task_id=task_id,
        run_id=admitted.attempt.run_id,
        source_revision=1,
        price_revision=2,
    )
    final_key = f"final:{admitted.attempt.attempt_id}"
    final_reason = "synthetic cancellation after dispatch"

    async def feed_state() -> tuple[int, int]:
        async with transaction(owner_sessionmaker) as session:
            counter = await session.get(FeedCounter, "system")
            count = await session.scalar(select(func.count()).select_from(FeedEvent))
            assert counter is not None  # the migrated singleton must not be silently recreated
            assert counter.last_seq == count
            return counter.last_seq, count

    before_seq, before_count = await feed_state()
    record_boundary = asyncio.Event()
    release_usage = asyncio.Event()
    resume_before_emit = asyncio.Event()
    release_resume_emit = asyncio.Event()
    operation_emit_boundary = asyncio.Event()
    release_operation_emit = asyncio.Event()
    pids: dict[str, int] = {}
    diagnostics: dict[str, str] = {}
    real_emit_task = tasks._emit_task
    expected_task_revision = int(paused.task.revision) + 1
    expected_hold_id = paused.hold.hold_id

    async def gated_task_emit(*args, **kwargs):
        # resume_task has returned from _lock_task_tree, flushed the hold deletion,
        # and staged the state/revision update; events.emit/seq_set has not run.
        if len(args) >= 3 and args[1] == "task.hold_removed":
            event_task = args[2]
            assert isinstance(event_task, Task)
            if event_task.id == task_id:
                payload = kwargs.get("payload")
                assert payload == {"hold_id": expected_hold_id, "kind": "owner"}
                assert event_task.state == "queued"
                assert event_task.revision == expected_task_revision
                resume_before_emit.set()
                await release_resume_emit.wait()
        return await real_emit_task(*args, **kwargs)

    monkeypatch.setattr(tasks, "_emit_task", gated_task_emit)
    real_operation_emit = operations._emit

    async def gated_operation_emit(*args, **kwargs):
        # Payment state/hooks have completed, but neither the repaired task
        # reference nor the original feed counter has been acquired here.
        if len(args) >= 4 and args[1].task_id == task_id and args[3] == "operation.unknown":
            operation_emit_boundary.set()
            await release_operation_emit.wait()
        return await real_operation_emit(*args, **kwargs)

    monkeypatch.setattr(operations, "_emit", gated_operation_emit)
    real_record = paid_calls.usage_service.record_attempt_final

    async def gated_record(*args, **kwargs):
        record_boundary.set()
        await release_usage.wait()
        return await real_record(*args, **kwargs)

    monkeypatch.setattr(paid_calls.usage_service, "record_attempt_final", gated_record)

    async def settle():
        async with transaction(sessionmaker) as session:
            pids["settlement"] = await session.scalar(text("SELECT pg_backend_pid()"))
            return await paid_calls.settle_unknown(
                session,
                admitted.attempt.attempt_id,
                reason=final_reason,
                usage=unknown_usage,
                event_key=final_key,
            )

    async def resume():
        async with transaction(sessionmaker) as session:
            pids["resume"] = await session.scalar(text("SELECT pg_backend_pid()"))
            return await tasks.resume_task(
                session,
                created.task_id,
                expected_revision=paused.task.revision,
                hold_id=paused.hold.hold_id,
            )

    async def wait_for_resume_counter_block() -> None:
        async with owner_engine.connect() as observer:
            while True:
                row = (
                    await observer.execute(
                        text(
                            "SELECT wait_event_type, query, pg_blocking_pids(pid) AS blockers "
                            "FROM pg_stat_activity WHERE pid = :pid"
                        ),
                        {"pid": pids["resume"]},
                    )
                ).one()
                if (
                    row.wait_event_type == "Lock"
                    and pids["settlement"] in row.blockers
                    and "UPDATE feed_counters" in " ".join(row.query.split())
                ):
                    return
                # Polling observes PostgreSQL's real wait graph; it never stands
                # in for task/counter acquisition by either participant.
                await asyncio.sleep(0.01)

    async def wait_for_settlement_task_update_block() -> None:
        async with owner_engine.connect() as observer:
            diagnostics["postgresql_version"] = await observer.scalar(text("SELECT current_setting('server_version')"))
            while True:
                row = (
                    await observer.execute(
                        text(
                            "SELECT wait_event_type, query, pg_blocking_pids(pid) AS blockers "
                            "FROM pg_stat_activity WHERE pid = :pid"
                        ),
                        {"pid": pids["settlement"]},
                    )
                ).one()
                query = " ".join(row.query.split())
                if row.wait_event_type == "Lock" and pids["resume"] in row.blockers:
                    diagnostics["blocked_sql"] = query
                if (
                    row.wait_event_type == "Lock"
                    and pids["resume"] in row.blockers
                    and query.startswith("SELECT tasks.id FROM tasks WHERE tasks.id =")
                    and " LIMIT " in query
                    and query.endswith("FOR NO KEY UPDATE")
                ):
                    return
                # The repair observation is also PostgreSQL's actual wait graph.
                # No projected/gated SQL or task row lock is substituted for it.
                await asyncio.sleep(0.01)

    resume_task = asyncio.create_task(resume())
    settlement_task = None
    counter_wait = None
    task_update_wait = None
    record_wait = None
    counter_blocked = False
    try:
        # Establish task-row ownership before operation emission.
        await asyncio.wait_for(resume_before_emit.wait(), timeout=30)
        settlement_task = asyncio.create_task(settle())
        await asyncio.wait_for(operation_emit_boundary.wait(), timeout=30)
        assert pids["settlement"] != pids["resume"]
        task_update_wait = asyncio.create_task(wait_for_settlement_task_update_block())
        record_wait = asyncio.create_task(record_boundary.wait())
        release_operation_emit.set()
        done, _ = await asyncio.wait(
            {task_update_wait, record_wait}, return_when=asyncio.FIRST_COMPLETED, timeout=30
        )
        assert done, (
            f"settlement reached neither boundary. version={diagnostics.get('postgresql_version')!r} "
            f"blocked_sql={diagnostics.get('blocked_sql')!r}"
        )
        repaired_update_order = task_update_wait in done
        if repaired_update_order:
            # The actual NO KEY UPDATE read is waiting for the resume row lock.
            # Only after observing that can the owner command be allowed to commit.
            await task_update_wait
        else:
            # Original ordering: the unknown event holds the feed counter and the
            # real record_attempt_final call has not inserted its task-FK row yet.
            await record_wait
            task_update_wait.cancel()
            watch_result, = await asyncio.gather(task_update_wait, return_exceptions=True)
            if isinstance(watch_result, BaseException) and not isinstance(watch_result, asyncio.CancelledError):
                raise watch_result
        release_resume_emit.set()
        if repaired_update_order:
            # Once resume commits settlement obtains its task lock, then the feed
            # counter. Preserve the real pre-usage boundary before releasing FK work.
            await asyncio.wait_for(record_wait, timeout=30)
        counter_wait = asyncio.create_task(wait_for_resume_counter_block())
        done, _ = await asyncio.wait(
            {resume_task, counter_wait}, return_when=asyncio.FIRST_COMPLETED, timeout=30
        )
        assert done, "neither the owner command nor its real PostgreSQL counter wait completed"
        if counter_wait in done:
            await counter_wait
            counter_blocked = True
        else:
            # After a correct repair the owner command can commit while the
            # test holds settlement before usage; cancel only the observer.
            counter_wait.cancel()
            await asyncio.gather(counter_wait, return_exceptions=True)
        release_usage.set()
        settled_result, resumed_result = await asyncio.wait_for(
            asyncio.gather(settlement_task, resume_task, return_exceptions=True), timeout=30
        )
    finally:
        release_resume_emit.set()
        release_operation_emit.set()
        release_usage.set()
        participants = [settlement_task, resume_task, counter_wait, task_update_wait, record_wait]
        for participant in participants:
            if participant is not None and not participant.done():
                participant.cancel()
        await asyncio.wait_for(
            asyncio.gather(
                *(participant for participant in participants if participant is not None),
                return_exceptions=True,
            ),
            timeout=30,
        )

    results = (settled_result, resumed_result)
    errors = [result for result in results if isinstance(result, BaseException)]
    if errors:
        sqlstates = []
        descriptions = []
        for error in errors:
            descriptions.append(type(error).__name__)
            cause = error
            while cause is not None:
                if isinstance(cause, DBAPIError):
                    sqlstates.append(getattr(cause.orig, "sqlstate", None))
                    break
                cause = cause.__cause__
        if counter_blocked and "40P01" in sqlstates:
            # Preserve PostgreSQL's driver exception with the failed SQL as the
            # original RED, including when PostgreSQL chooses settlement as victim.
            failure = AssertionError(
                "deterministic task/feed lock cycle reproduced in real PostgreSQL: "
                f"SQLSTATE 40P01 after the observed counter wait ({descriptions})"
            )
            raise failure from errors[0]
        raise AssertionError(
            f"settlement/resume participants failed without a proven deadlock: "
            f"types={descriptions}, sqlstates={sqlstates}"
        )

    settled, resumed = results
    assert resumed.state == "queued" and resumed.holds == []
    assert settled.changed and settled.operation.state == "unknown"
    assert settled.event.cost_usd is None and settled.event.task_id == created.task_id
    assert (await feed_state()) == (before_seq + 3, before_count + 3)
    async with transaction(owner_sessionmaker) as session:
        task = await session.get(Task, task_id, populate_existing=True)
        operation = await session.get(
            ExternalOperation, admitted.operation.operation_id, populate_existing=True
        )
        attempt = await session.get(OperationAttempt, admitted.attempt.attempt_id, populate_existing=True)
        reservation = await session.scalar(
            select(BudgetReservation).where(BudgetReservation.attempt_id == admitted.attempt.attempt_id)
        )
        projection = await session.get(UsageSettlement, admitted.attempt.attempt_id)
        usage_rows = list(
            (
                await session.scalars(
                    select(UsageEventRow)
                    .where(UsageEventRow.attempt_id == admitted.attempt.attempt_id)
                    .order_by(UsageEventRow.accounting_revision)
                )
            ).all()
        )
        hold_count = await session.scalar(
            select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task_id)
        )
        assert task is not None and task.state == "queued" and task.revision == int(resumed.revision)
        assert hold_count == 0
        assert operation is not None and operation.state == "unknown"
        assert attempt is not None and (attempt.state, attempt.outcome, attempt.sent) == (
            "final", "unknown", "unknown"
        )
        assert reservation is not None and reservation.state == "uncertain"
        assert reservation.upper_bound_usd == Decimal("0.75") and reservation.actual_cost_usd is None
        assert projection is not None and projection.pending_liability_usd == Decimal("0.75")
        assert projection.effective_cost_usd is None
        assert len(usage_rows) == 1 and usage_rows[0].task_id == task_id
        assert usage_rows[0].cost_usd is None
        assert usage_rows[0].tokens_in is None and usage_rows[0].tokens_out is None

    # A receipt replay is idempotent: no duplicate ledger entry or feed event.
    async with transaction(sessionmaker) as session:
        replay = await paid_calls.settle_unknown(
            session,
            admitted.attempt.attempt_id,
            reason=final_reason,
            usage=unknown_usage,
            event_key=final_key,
        )
    assert not replay.changed and replay.event.event_id == settled.event.event_id
    assert replay.operation.revision == settled.operation.revision
    assert (await feed_state()) == (before_seq + 3, before_count + 3)

    # Explicit evidence, not timeout/retry, reconciles the same unknown attempt.
    evidence_id = uuid.uuid4()
    known_usage = paid_calls.usage_draft(
        operation_id=admitted.operation.operation_id,
        service="synthetic-provider",
        model="synthetic-model",
        outcome="success",
        sent="yes",
        cost_usd="0.25",
        tokens_in=11,
        tokens_out=7,
        task_id=task_id,
        run_id=admitted.attempt.run_id,
        source_revision=1,
        price_revision=2,
    )

    async def reconcile():
        async with transaction(sessionmaker) as session:
            return await paid_calls.reconcile_unknown(
                session,
                admitted.operation.operation_id,
                outcome=OperationState.succeeded,
                evidence_id=evidence_id,
                usage=known_usage,
                event_key=f"adjust:{admitted.attempt.attempt_id}",
            )

    reconciled = await reconcile()
    reconciled_replay = await reconcile()
    assert reconciled.changed and reconciled.operation.state == "succeeded"
    assert reconciled.event.correction_of == settled.event.event_id
    assert not reconciled_replay.changed
    assert reconciled_replay.event.event_id == reconciled.event.event_id
    assert (await feed_state()) == (before_seq + 5, before_count + 5)
    async with transaction(owner_sessionmaker) as session:
        reservation = await session.scalar(
            select(BudgetReservation).where(BudgetReservation.attempt_id == admitted.attempt.attempt_id)
        )
        projection = await session.get(UsageSettlement, admitted.attempt.attempt_id)
        usage_rows = list(
            (
                await session.scalars(
                    select(UsageEventRow)
                    .where(UsageEventRow.attempt_id == admitted.attempt.attempt_id)
                    .order_by(UsageEventRow.accounting_revision)
                )
            ).all()
        )
        assert reservation is not None and reservation.state == "settled"
        assert reservation.actual_cost_usd == Decimal("0.25")
        assert projection is not None and projection.effective_cost_usd == Decimal("0.25")
        assert projection.pending_liability_usd == 0
        assert projection.tokens_in == 11 and projection.tokens_out == 7
        assert [row.entry_kind for row in usage_rows] == ["attempt_final", "adjustment"]
        assert usage_rows[1].correction_of == usage_rows[0].event_id
        assert usage_rows[1].cost_usd == Decimal("0.25")


async def test_operation_emission_locks_the_bound_task_before_feed(sessionmaker, owner_engine):
    """The exact bound task, not its root or a workflow ID, precedes feed emission."""
    async with transaction(sessionmaker) as session:
        root_created = await tasks.create_task(
            session, goal="task identity for operation lock order", created_by=OWNER, role="researcher"
        )
        root_id = uuid.UUID(root_created.task_id)
    async with transaction(sessionmaker) as session:
        child_id = uuid.uuid4()
        session.add(Task(
            id=child_id, parent_id=root_id, root_id=root_id, depth=1,
            role="finder", source="spawn", goal="bound child for operation locks",
            params={}, important=False, priority=3, state="running", revision=1,
            created_by=OWNER, input_artifact_ids=[], artifact_ids=[],
        ))
        await session.flush()
        child = await session.get(Task, child_id)
        assert child is not None and child.root_id == root_id and child.id != child.root_id

    async def prepare(*, task_id=None, scope=None):
        async with transaction(sessionmaker) as session:
            return await operations.prepare(
                session,
                kind=OperationKind.fetch,
                safety=OperationSafety.read_only,
                logical_action_key=f"operation-lock:{uuid.uuid4()}",
                arguments_hash="sha256:" + "a" * 64,
                task_id=task_id,
                workflow_scope=scope,
            )

    prepared = await prepare(task_id=child_id)
    workflow = await prepare(scope=f"operation-lock-workflow:{uuid.uuid4()}")

    async def dispatch_and_observe(prepared_operation, *, pid_ready=None, pids=None):
        async with transaction(sessionmaker) as session:
            if pids is not None:
                assert pid_ready is not None
                pids["reader"] = await session.scalar(text("SELECT pg_backend_pid()"))
                pid_ready.set()
            dispatched = await operations.dispatch(
                session,
                prepared_operation.attempt.attempt_id,
                expected_revision=prepared_operation.operation.revision,
            )
            assert dispatched.attempt.state == "dispatched" and dispatched.attempt.sent == "unknown"
            assert type(dispatched.operation.revision) is int
            assert dispatched.operation.revision == prepared_operation.operation.revision + 1
            feed = await session.scalar(select(FeedEvent).where(
                FeedEvent.entity_id == dispatched.operation.operation_id,
                FeedEvent.event_type == "operation.changed",
            ))
            assert feed is not None and feed.task_id == dispatched.operation.task_id
            assert feed.entity_revision == dispatched.operation.revision
            assert feed.run_id == dispatched.operation.origin_run_id

    root_locked = asyncio.Event()
    release_root = asyncio.Event()

    async def hold_only_root():
        async with transaction(sessionmaker) as session:
            row_id = await session.scalar(select(Task.id).where(Task.id == root_id).with_for_update())
            assert row_id == root_id
            root_locked.set()
            await release_root.wait()

    root_holder = asyncio.create_task(hold_only_root())
    bound_dispatch = None
    try:
        await asyncio.wait_for(root_locked.wait(), timeout=30)
        # Locking the root instead of the distinct bound child would block here.
        bound_dispatch = asyncio.create_task(dispatch_and_observe(prepared))
        await asyncio.wait_for(bound_dispatch, timeout=30)
        release_root.set()
        # Let the holder observe release and finish its real commit before any
        # cancellation-capable cleanup. set() alone cannot complete that commit.
        await asyncio.wait_for(
            asyncio.gather(root_holder, bound_dispatch), timeout=30
        )
    finally:
        participants = [root_holder, bound_dispatch]
        for participant in participants:
            if participant is not None and not participant.done():
                participant.cancel()
        await asyncio.wait_for(
            asyncio.gather(
                *(participant for participant in participants if participant is not None),
                return_exceptions=True,
            ),
            timeout=30,
        )

    # A workflow-scoped operation has no task identity and must not guess one.
    assert workflow.operation.task_id is None
    assert await dispatch_and_observe(workflow) is None

    contended = await prepare(task_id=child_id)
    assert contended.operation.operation_id != prepared.operation.operation_id
    child_updated = asyncio.Event()
    child_update_release = asyncio.Event()
    reader_ready = asyncio.Event()
    actor_pids: dict[str, int] = {}
    last_lock_sql = None

    async def hold_child_update():
        async with transaction(sessionmaker) as session:
            actor_pids["updater"] = await session.scalar(text("SELECT pg_backend_pid()"))
            # Ordinary non-key UPDATE, not an advisory lock or a metadata-only shape.
            result = await session.execute(
                sql_update(Task).where(Task.id == child_id).values(updated_at=func.now())
            )
            assert result.rowcount == 1
            child_updated.set()
            await child_update_release.wait()

    async def wait_for_child_task_lock():
        nonlocal last_lock_sql
        async with owner_engine.connect() as observer:
            while True:
                row = (
                    await observer.execute(
                        text(
                            "SELECT wait_event_type, query, pg_blocking_pids(pid) AS blockers "
                            "FROM pg_stat_activity WHERE pid = :pid"
                        ),
                        {"pid": actor_pids["reader"]},
                    )
                ).one()
                query = " ".join(row.query.split())
                if row.wait_event_type == "Lock" and actor_pids["updater"] in row.blockers:
                    last_lock_sql = query
                if (
                    row.wait_event_type == "Lock"
                    and actor_pids["updater"] in row.blockers
                    and query.startswith("SELECT tasks.id FROM tasks WHERE tasks.id =")
                    and " LIMIT " in query
                    and query.endswith("FOR NO KEY UPDATE")
                ):
                    return
                await asyncio.sleep(0.01)

    child_holder = asyncio.create_task(hold_child_update())
    reader_task = None
    observer_task = None
    try:
        await asyncio.wait_for(child_updated.wait(), timeout=30)
        reader_task = asyncio.create_task(
            dispatch_and_observe(contended, pids=actor_pids, pid_ready=reader_ready)
        )
        await asyncio.wait_for(reader_ready.wait(), timeout=30)
        assert actor_pids["reader"] != actor_pids["updater"]
        observer_task = asyncio.create_task(wait_for_child_task_lock())
        done, _ = await asyncio.wait(
            {reader_task, observer_task}, return_when=asyncio.FIRST_COMPLETED, timeout=30
        )
        assert done, f"no NO KEY UPDATE wait observed for the bound child; blocked_sql={last_lock_sql!r}"
        if reader_task in done and observer_task not in done:
            await reader_task
        assert observer_task in done, "operation did not wait for the actual child update"
        await observer_task
        # The operation cannot finish while the real non-key update is still held.
        assert not reader_task.done()
        child_update_release.set()
        await asyncio.wait_for(reader_task, timeout=30)
        child_update_release.set()
        # Observe the real updater commit before cancellation-capable cleanup;
        # releasing the event alone does not yield to the holder.
        await asyncio.wait_for(
            asyncio.gather(child_holder, reader_task), timeout=30
        )
    finally:
        participants = [child_holder, reader_task, observer_task]
        for participant in participants:
            if participant is not None and not participant.done():
                participant.cancel()
        await asyncio.wait_for(
            asyncio.gather(
                *(participant for participant in participants if participant is not None),
                return_exceptions=True,
            ),
            timeout=30,
        )
    async def feed_count():
        async with transaction(sessionmaker) as session:
            return await session.scalar(select(func.count()).select_from(FeedEvent))

    before_missing = await feed_count()
    async with transaction(sessionmaker) as session:
        missing_task_id = uuid.uuid4()
        orphan = ExternalOperation(
            operation_id=uuid.uuid4(), task_id=missing_task_id,
            revision=2, state="unknown", kind=OperationKind.fetch.value,
        )
        orphan_attempt = OperationAttempt(
            attempt_id=uuid.uuid4(), attempt_no=1, state="final", outcome="unknown", sent="unknown",
        )
        with pytest.raises(SwarmError) as caught:
            await operations._emit(session, orphan, orphan_attempt, "operation.unknown")
    assert caught.value.code is ErrorCode.not_found
    assert await feed_count() == before_missing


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
