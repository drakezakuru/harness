"""Handoff-контракт (harness-ux-handoff-review §3): терминальный статус обязателен даже при смерти агента."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_deps

from sqwidix import handoff
from sqwidix.cli import main
from sqwidix.handoff import (
    TERMINAL_LOG,
    TERMINAL_STATE,
    HandoffError,
    HandoffStore,
    Outcome,
    TerminalStatus,
    finalize_orphan,
    load_handoff,
    new_receipt,
)
from sqwidix.loop import resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.observability import agent_summaries
from sqwidix.session import Session


class Interrupt(BaseException):
    """Имитация смерти агента: BaseException не ловится штатным `except Exception`."""


class DyingModel:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def complete(self, messages):
        raise self.exc

    def check(self) -> bool:
        return True


def _dir(cfg, sid="s1") -> Path:
    return Path(cfg.session.dir) / sid


def _store(cfg, sid="s1") -> HandoffStore:
    return HandoffStore(_dir(cfg, sid))


def _records(cfg, sid="s1"):
    return [json.loads(line) for line in (_dir(cfg, sid) / "session.jsonl").read_text(encoding="utf-8").splitlines()]


def test_death_by_base_exception_writes_terminal_status(cfg):
    deps, _ = make_deps(DyingModel(Interrupt("dead")), FakeBridge())
    with pytest.raises(Interrupt):
        run_task(cfg, deps, "t", "s1")

    receipt = _store(cfg).load()
    assert receipt is not None
    assert receipt.status is TerminalStatus.died
    assert receipt.outcome is Outcome.unknown
    assert receipt.cause == "death:Interrupt"
    assert receipt.continuation["session_id"] == "s1"
    assert receipt.continuation["resume_command"] == "harness run --resume s1"
    assert receipt.continuation["reconcile_before_continue"] is True
    assert receipt.evidence["checkpoint_finished"] is False
    assert receipt.evidence["ack"] == {"method": "fsync+replace", "durable": True}
    assert json.loads((_dir(cfg) / TERMINAL_STATE).read_text(encoding="utf-8"))["status"] == "died"
    assert len((_dir(cfg) / TERMINAL_LOG).read_text(encoding="utf-8").splitlines()) == 1


def test_death_makes_terminal_status_visible_to_next_agent(cfg):
    with pytest.raises(Interrupt):
        run_task(cfg, make_deps(DyingModel(Interrupt("dead")), FakeBridge())[0], "t", "s1")

    records = _records(cfg)
    assert any(r.get("kind") == "report" and r.get("stop_reason") == "died" for r in records)
    summary = agent_summaries(records)
    assert summary and summary[-1]["phase"] == "reported" and summary[-1]["stop_reason"] == "died"
    assert json.loads((_dir(cfg) / "checkpoint.json").read_text(encoding="utf-8"))["finished"] is False


def test_normal_finish_writes_one_terminal_receipt(cfg):
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    result = run_task(cfg, deps, "t", "s1")

    assert result.stop_reason == "finish"
    receipt = _store(cfg).load()
    assert receipt.status is TerminalStatus.finished
    assert receipt.outcome is Outcome.completed
    assert receipt.cause == "report" and receipt.stop_reason == "finish"
    assert len(_store(cfg).history()) == 1
    assert json.loads((_dir(cfg) / "checkpoint.json").read_text(encoding="utf-8"))["finished"] is True


def test_partial_finish_is_partial_terminal(cfg):
    deps, _ = make_deps(FakeModel([act("finish", summary="часть", partial=True)]), FakeBridge())
    run_task(cfg, deps, "t", "s1")

    receipt = _store(cfg).load()
    assert receipt.status is TerminalStatus.partial
    assert receipt.outcome is Outcome.partial


def test_caught_crash_writes_observed_failure(cfg):
    deps, _ = make_deps(DyingModel(RuntimeError("boom")), FakeBridge())
    result = run_task(cfg, deps, "t", "s1")

    assert result.stop_reason == "crash"
    receipt = _store(cfg).load()
    assert receipt.status is TerminalStatus.crashed
    assert receipt.outcome is Outcome.failed
    assert receipt.cause == "report"


def test_resume_after_death_continues_with_new_terminal(cfg):
    with pytest.raises(Interrupt):
        run_task(cfg, make_deps(DyingModel(Interrupt("dead")), FakeBridge())[0], "t", "s1")
    store = _store(cfg)
    assert store.load().status is TerminalStatus.died

    deps2, _ = make_deps(FakeModel([act("finish", summary="допрошёл")]), FakeBridge())
    result = resume_task(cfg, deps2, "s1")
    assert result.stop_reason == "finish"

    history = store.history()
    assert [r.status for r in history] == [TerminalStatus.died, TerminalStatus.finished]
    assert store.load().status is TerminalStatus.finished
    assert store.load().continuation["from_step"] == result.steps


def test_emit_is_idempotent(tmp_path):
    store = HandoffStore(tmp_path)
    receipt = new_receipt(
        session_id="s", agent_id="root", status=TerminalStatus.died, stop_reason="died",
        summary="x", steps=0, usd=0.0, cause="test", continuation={}, evidence={},
        now=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert store.emit(receipt) is True
    assert store.emit(receipt) is False
    assert len(store.history()) == 1
    assert store.load().receipt_id == receipt.receipt_id
    assert not store.state_path.with_suffix(".tmp").exists()


def test_child_receipt_does_not_overwrite_session_terminal(tmp_path):
    store = HandoffStore(tmp_path)
    root = new_receipt(session_id="s", agent_id="root", status=TerminalStatus.finished,
                       stop_reason="finish", summary="root", steps=1, usd=0.0, cause="report")
    child = new_receipt(session_id="s", agent_id="root.1", status=TerminalStatus.died,
                        stop_reason="died", summary="child", steps=1, usd=0.0, cause="death:Interrupt")
    assert store.emit(root, primary=True) is True
    assert store.emit(child, primary=False) is True
    assert store.load().status is TerminalStatus.finished
    assert [r.agent_id for r in store.history()] == ["root", "root.1"]


def test_load_fails_closed_on_corrupt_or_unknown_state(tmp_path):
    store = HandoffStore(tmp_path)
    assert store.load() is None
    store.state_path.write_text("{не json", encoding="utf-8")
    with pytest.raises(HandoffError):
        store.load()
    store.state_path.write_text(json.dumps({"schema_version": 999}), encoding="utf-8")
    with pytest.raises(HandoffError):
        store.load()


@pytest.mark.parametrize("status,outcome", [
    (TerminalStatus.died, Outcome.completed),
    (TerminalStatus.died, Outcome.partial),
    (TerminalStatus.crashed, Outcome.completed),
    (TerminalStatus.finished, Outcome.unknown),
])
def test_receipt_rejects_inconsistent_terminal_outcome(status, outcome):
    """Смерть/сбой не могут быть записаны как успех — квитанция fail-closed."""
    with pytest.raises(HandoffError):
        new_receipt(session_id="s", agent_id="root", status=status, outcome=outcome,
                    stop_reason="x", summary="x", steps=0, usd=0.0, cause="test")


def test_forged_death_receipt_cannot_claim_completed_outcome(tmp_path):
    """Подменённый handoff.json со статусом died и исходом completed не читается преемником."""
    store = HandoffStore(tmp_path)
    receipt = new_receipt(
        session_id="s", agent_id="root", status=TerminalStatus.died, stop_reason="died",
        summary="dead", steps=2, usd=0.1, cause="death:Interrupt",
        continuation=handoff.continuation_for(tmp_path, "s", step=2, reason="died"),
        evidence={"ack": {"method": "fsync+replace", "durable": True}},
    )
    forged = receipt.to_dict()
    forged["outcome"] = "completed"
    store.state_path.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(HandoffError):
        store.load()
    with pytest.raises(HandoffError):
        load_handoff(tmp_path)


def test_receipt_summary_is_redacted_and_load_handoff_is_public(tmp_path):
    receipt = new_receipt(
        session_id="s", agent_id="root", status=TerminalStatus.died, stop_reason="died",
        summary="key sk-ABCDEFGHIJKLMNOPQRSTUVWX", steps=0, usd=0.0, cause="death:Interrupt",
    )
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWX" not in receipt.summary
    store = HandoffStore(tmp_path)
    store.emit(receipt)
    assert load_handoff(tmp_path).receipt_id == receipt.receipt_id


def test_handoff_write_failure_does_not_break_run(cfg, monkeypatch):
    def broken(self, receipt, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(HandoffStore, "emit", broken)
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    result = run_task(cfg, deps, "t", "s1")
    assert result.stop_reason == "finish"
    assert sum(1 for r in _records(cfg) if r.get("kind") == "report") == 1


def _cfg_file(cfg, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        f'[workspace]\nroot = "{cfg.workspace.root}"\n[session]\ndir = "{cfg.session.dir}"\n',
        encoding="utf-8",
    )
    return str(path)


def test_orphan_after_hard_kill_is_finalized_by_successor(cfg):
    session = Session(Path(cfg.session.dir), "dead-hard").create()
    session.append_step({"kind": "agent_started", "agent": "root", "role": "coder", "depth": 0})
    session.append_step({"agent": "root", "step": 3, "kind": "step_done", "action": "read"})

    receipt = finalize_orphan(session.dir, session_id=session.id)
    assert receipt is not None
    assert receipt.status is TerminalStatus.died and receipt.outcome is Outcome.unknown
    assert receipt.cause == "death:orphan_detected"
    assert receipt.continuation["from_step"] == 3
    assert load_handoff(session.dir).receipt_id == receipt.receipt_id
    assert finalize_orphan(session.dir, session_id=session.id) is None
    assert len(HandoffStore(session.dir).history()) == 1


def test_resume_finalizes_silent_death_before_continuing(cfg):
    deps, _ = make_deps(FakeModel([ModelError("обрыв")]), FakeBridge())
    run_task(cfg, deps, "t", "s1")
    store = _store(cfg)
    assert store.load().status is TerminalStatus.failed
    # Симуляция SIGKILL: журнал и чекпоинт есть, а терминальной квитанции нет.
    store.state_path.unlink()
    store.log_path.unlink()
    assert store.load() is None

    deps2, _ = make_deps(FakeModel([act("finish", summary="допрошёл")]), FakeBridge())
    result = resume_task(cfg, deps2, "s1")
    assert result.stop_reason == "finish"
    assert [r.status for r in store.history()] == [TerminalStatus.died, TerminalStatus.finished]
    assert store.history()[0].continuation["session_id"] == "s1"
    assert store.load().status is TerminalStatus.finished


def test_fresh_run_on_orphan_session_closes_previous_silent_death(cfg):
    session = Session(Path(cfg.session.dir), "s1").create()
    session.append_step({"kind": "agent_started", "agent": "root", "role": "coder", "depth": 0})
    session.append_step({"agent": "root", "step": 2, "kind": "step_done", "action": "read"})
    assert _store(cfg).load() is None

    deps, _ = make_deps(FakeModel([act("finish", summary="новый запуск")]), FakeBridge())
    result = run_task(cfg, deps, "t", "s1")
    assert result.stop_reason == "finish"
    history = _store(cfg).history()
    assert [r.status for r in history] == [TerminalStatus.died, TerminalStatus.finished]
    assert history[0].cause == "death:orphan_detected"
    assert history[0].continuation["from_step"] == 2
    assert _store(cfg).load().status is TerminalStatus.finished


def test_orphan_finalization_does_not_overwrite_a_real_terminal(cfg):
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    run_task(cfg, deps, "t", "s1")

    assert finalize_orphan(_dir(cfg), session_id="s1") is None
    assert _store(cfg).load().status is TerminalStatus.finished
    assert len(_store(cfg).history()) == 1


def test_orphan_finalization_ignores_session_without_start(cfg):
    empty = Path(cfg.session.dir) / "never-started"
    empty.mkdir(parents=True)
    assert finalize_orphan(empty, session_id="never-started") is None
    assert not (empty / TERMINAL_STATE).exists()


def test_cli_handoff_reads_terminal_status_after_death(cfg, tmp_path):
    with pytest.raises(Interrupt):
        run_task(cfg, make_deps(DyingModel(Interrupt("dead")), FakeBridge())[0], "t", "s1")

    out, err = io.StringIO(), io.StringIO()
    code = main(["handoff", "s1", "--config", _cfg_file(cfg, tmp_path), "--json"], stdout=out, stderr=err)
    assert code == 0 and err.getvalue() == ""
    frame = json.loads(out.getvalue())
    assert frame["status"] == "died" and frame["outcome"] == "unknown"
    assert frame["continuation"]["resume_command"] == "harness run --resume s1"


def test_cli_handoff_finalize_closes_hard_kill(cfg, tmp_path):
    session = Session(Path(cfg.session.dir), "dead-hard").create()
    session.append_step({"kind": "agent_started", "agent": "root", "role": "coder", "depth": 0})
    out, err = io.StringIO(), io.StringIO()
    code = main(["handoff", "dead-hard", "--config", _cfg_file(cfg, tmp_path), "--finalize", "--json"],
                stdout=out, stderr=err)
    assert code == 0 and err.getvalue() == ""
    assert json.loads(out.getvalue())["status"] == "died"
    assert _store(cfg, "dead-hard").load().outcome is Outcome.unknown


def test_cli_handoff_without_terminal_status_is_partial(cfg, tmp_path):
    out, err = io.StringIO(), io.StringIO()
    code = main(["handoff", "s1", "--config", _cfg_file(cfg, tmp_path)], stdout=out, stderr=err)
    assert code == 1
    assert "терминального статуса" in err.getvalue()


def test_handoff_projects_logged_receipt_after_interrupted_replace(cfg, monkeypatch):
    def broken(self, receipt):
        raise OSError("state replace failed")

    with monkeypatch.context() as patch:
        patch.setattr(HandoffStore, "_write_state", broken)
        deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
        report = run_task(cfg, deps, "t", "s1")
    assert report.exit_code == 1 and "не подтверждена" in report.limitations
    store = _store(cfg)
    assert store.load() is None
    (logged,) = store.history()
    assert finalize_orphan(_dir(cfg)) is None
    assert store.load().receipt_id == logged.receipt_id
    assert store.history() == (logged,)


def test_resume_when_killed_after_finished_checkpoint(cfg, monkeypatch):
    def interrupted(self, receipt, **kwargs):
        raise Interrupt("between checkpoint and terminal receipt")

    deps, _ = make_deps(FakeModel([act("finish", summary="not acknowledged")]), FakeBridge())
    with monkeypatch.context() as patch:
        patch.setattr(HandoffStore, "emit", interrupted)
        with pytest.raises(Interrupt):
            run_task(cfg, deps, "t", "s1")

    session = Session(Path(cfg.session.dir), "s1")
    assert session.read_checkpoint()["finished"] is True
    assert _store(cfg).load() is None
    receipt = load_handoff(session.dir)
    assert receipt.status is TerminalStatus.died
    assert receipt.outcome is Outcome.unknown
    assert receipt.continuation["reconcile_before_continue"] is True

    next_deps, _ = make_deps(FakeModel([act("finish", summary="resumed")]), FakeBridge())
    assert resume_task(cfg, next_deps, "s1").exit_code == 0
    assert [r.status for r in _store(cfg).history()] == [TerminalStatus.died, TerminalStatus.finished]


@pytest.mark.parametrize("after_replace", [False, True])
def test_read_requires_durable_ack_after_fsync_error(cfg, monkeypatch, after_replace):
    store = _store(cfg)
    sync = handoff._sync_dir

    def fail_after_write(path):
        written = store.state_path if after_replace else store.log_path
        if path == store.dir and written.exists():
            raise OSError("directory sync failed")
        sync(path)

    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    with monkeypatch.context() as patch:
        patch.setattr(handoff, "_sync_dir", fail_after_write)
        assert run_task(cfg, deps, "t", "s1").exit_code == 1
        assert store.state_path.exists() is after_replace
        with pytest.raises(HandoffError):
            load_handoff(store.dir)

    (logged,) = store.history()
    assert load_handoff(store.dir) == logged
    assert logged.status is TerminalStatus.finished
    assert store.history() == (logged,)


def test_legacy_terminal_report_is_not_mislabeled_as_death(cfg):
    session = Session(Path(cfg.session.dir), "s1").create()
    session.append_step({"kind": "agent_started", "agent": "root"})
    session.append_step({"kind": "report", "agent": "root", "stop_reason": "finish", "partial": False,
                         "steps": 4, "usd": 0.2, "summary": "confirmed by legacy report"})

    receipt = load_handoff(session.dir)
    assert (receipt.status, receipt.outcome, receipt.steps, receipt.usd) == (
        TerminalStatus.finished, Outcome.completed, 4, 0.2)
    assert load_handoff(session.dir).receipt_id == receipt.receipt_id


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="requires POSIX SIGKILL")
@pytest.mark.parametrize(("checkpoint_every", "expected_step", "checkpoint"), [
    (1, 1, "checkpoint.json"), (10, 1, "checkpoint.json"),
])
def test_cli_sigkill_recovers_latest_attempt_and_resumes(tmp_path, checkpoint_every, expected_step, checkpoint):
    in_call, release = threading.Event(), threading.Event()
    posts = []
    replies = iter([act("finish", summary="first"), act("read", path="input.txt"), None,
                    act("finish", summary="resumed")])

    class ModelEndpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            self.reply({})

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(request)
            posts.append(request)
            action = next(replies)
            if action is None:
                in_call.set()
                release.wait(20)
                return
            self.reply({"choices": [{"message": {"content": action}}]})

        def reply(self, data):
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cfg = tmp_path / "config.toml"
        cfg.write_text(f'[model]\nbase_url = "http://127.0.0.1:{server.server_port}/v1"\n'
                       f'[workspace]\nroot = "{tmp_path}"\n[session]\ndir = "{tmp_path / "sessions"}"\n'
                       f'checkpoint_every = {checkpoint_every}\n', encoding="utf-8")
        (tmp_path / "input.txt").write_text("fixture", encoding="utf-8")
        session = tmp_path / "sessions" / "existing"
        command = [sys.executable, "-m", "sqwidix.cli"]
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([
                str(Path(__file__).resolve().parents[1] / "src"),
                str(Path(__file__).resolve().parents[2] / "harness-remote" / "src"),
            ]),
        }

        def cli(*args):
            return subprocess.run([*command, *args, "--config", str(cfg)], env=env,
                                  capture_output=True, text=True, timeout=15)

        worker = [sys.executable, "-c", "import sys; from harness.cli import _default_deps; "
                  "from harness.config import load; from harness.loop import run_task; "
                  "cfg = load(sys.argv[1]); run_task(cfg, _default_deps(cfg), 'read a file', 'existing')", str(cfg)]
        try:
            subprocess.run(worker, env=env, check=True, timeout=15)
            with subprocess.Popen(worker, env=env) as proc:
                try:
                    assert in_call.wait(15)
                    busy = cli("handoff", "existing", "--finalize", "--json")
                    assert busy.returncode == 1 and "сессия уже выполняется другим запуском" in busy.stderr and not busy.stdout
                finally:
                    proc.kill()
                    assert proc.wait(timeout=15) == -signal.SIGKILL

            checkpoint_bytes = (session / "checkpoint.json").read_bytes() if (session / "checkpoint.json").exists() else None
            with (session / "session.jsonl").open("ab") as journal:
                journal.write(b'{"kind":')  # an incomplete event cannot replace a whole checkpoint
            recovered = cli("handoff", "existing", "--json")
            assert recovered.returncode == 0, recovered.stderr
            if checkpoint_bytes is not None:
                assert (session / "checkpoint.json").read_bytes() == checkpoint_bytes
            receipt = json.loads(recovered.stdout)
            assert (receipt["status"], receipt["outcome"], receipt["continuation"]["from_step"]) == (
                "died", "unknown", expected_step)
            assert receipt["continuation"]["checkpoint"] == str(session / checkpoint)
            assert receipt["evidence"]["ack"]["durable"] is True
            assert json.loads(cli("handoff", "existing", "--json").stdout)["receipt_id"] == receipt["receipt_id"]
            resumed = cli("run", "--resume", "existing", "--offline", "--mode", "ultra", "--json")
            assert resumed.returncode == 0, resumed.stderr
            assert len(posts) == 4
            assert any(m["role"] == "user" and "fixture" in m["content"] for m in posts[-1]["messages"])
            final_checkpoint = Session(session.parent, session.name).read_checkpoint()
            assert final_checkpoint["session_seq"] <= len((session / "session.jsonl").read_bytes().splitlines())
            history = [r.status for r in HandoffStore(session).history()]
            assert history == [TerminalStatus.finished, TerminalStatus.died, TerminalStatus.finished]
            print(f"SIGKILL={proc.returncode}; live CLI={busy.returncode}; recovery CLI={recovered.returncode}; "
                  f"{receipt['status']}/{receipt['outcome']} from_step={expected_step}; "
                  f"resume CLI={resumed.returncode}; history={list(map(str, history))}")
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=5)


def test_aborted_effect_fields_and_waiting_user_non_terminal():
    from sqwidix.cycle_protocol import TERMINAL_CYCLE_STATES
    from sqwidix.loop import Report

    assert "waiting_user" not in TERMINAL_CYCLE_STATES
    assert "waiting_user" not in {s.value for s in TerminalStatus}
    rep = Report("interrupted", True, "stopped", 2, 0.0, "s-ab", aborted=True, abort_effect="none", aborted_step=2)
    assert rep.aborted is True
    assert rep.abort_effect == "none"
    assert rep.aborted_step == 2
