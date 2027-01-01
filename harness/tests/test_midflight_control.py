"""P015: correlate accepted/applied IDs across the real sidecar safe boundary."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.loop import resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.session import Session
from sqwidix.steer_store import LocalSteerTransport, SteerStore
from test_sidecar_http_subprocess import _launch


def test_side_question_is_ephemeral_and_steer_is_acknowledged_once_after_boundary(tmp_path):
    workspace, home, state = (tmp_path / name for name in ("workspace", "home", "state"))
    workspace.mkdir()
    home.mkdir()
    (workspace / "input.txt").write_text("local fixture\n")
    in_call, release = threading.Event(), threading.Event()
    main_requests, side_requests = [], []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def reply(self, content):
            body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            body = b'{"data":[]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(request)
            if any("[/btw side-question" in str(message.get("content", "")) for message in request["messages"]):
                side_requests.append(request)
                self.reply("The existing read is still running; the goal is unchanged.")
                return
            main_requests.append(request)
            if len(main_requests) == 2:
                in_call.set()
                assert release.wait(15)
            self.reply(act("read", path="input.txt") if len(main_requests) <= 2 else act("finish", summary="inspected"))

    config = tmp_path / "config.toml"
    session_id, cycle_id = "steer-session", "steer-cycle"
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        serving = threading.Thread(target=provider.serve_forever, daemon=True)
        serving.start()
        config.write_text(
            f'[model]\nbase_url = "http://127.0.0.1:{provider.server_port}/v1"\nmodel = "fixture"\ntimeout = 10\n'
            f'[workspace]\nroot = {json.dumps(str(workspace))}\n'
            f'[session]\ndir = {json.dumps(str(state))}\n'
            '[cycle]\nprofile = "simple"\n'
        )
        try:
            with _launch(config, workspace, home) as sidecar:
                sidecar.event("ready")
                sidecar.command("start", cycle=cycle_id, session=session_id, resume=False, workspace=str(workspace),
                                goal="Read the local fixture", role="lead", permission="read_only", network="denied",
                                deadline={"kind": "minutes", "minutes": 1}, limits={"steps": 6, "seconds": 60})
                assert in_call.wait(10)
                checkpoint = state / session_id / "checkpoint.json"
                before = checkpoint.read_bytes()
                assert json.loads(before)["goal"] == "Read the local fixture"
                assert sidecar.command("status")["cycle"] == cycle_id
                answer = sidecar.command("btw", text="What is the current progress?")
                assert answer["ephemeral"] is True and answer["steps"] == 1
                assert "goal is unchanged" in answer["answer"]
                assert checkpoint.read_bytes() == before
                for ident, kind, text in (("owner-note", "note", "Leave README unchanged"),
                                          ("owner-goal", "goal", "Inspect the local fixture only")):
                    for _ in range(2):
                        receipt = sidecar.command("steer", request_id=ident, kind=kind, text=text)
                        assert receipt["request_id"] == ident
                frames_before_boundary = [event for event in sidecar.events if event.get("event") == "steer.applied"]
                assert frames_before_boundary == []
                assert checkpoint.read_bytes() == before
                release.set()
                done = sidecar.event("finished")
                assert done["partial"] is False and done["stop_reason"] == "finish"
                sidecar.command("shutdown")
                assert sidecar.process.wait(timeout=8) == 0
        finally:
            release.set()
            provider.shutdown()
            serving.join(timeout=2)
    assert len(main_requests) == 3 and len(side_requests) == 1
    final_context = json.dumps(main_requests[-1]["messages"], ensure_ascii=False)
    assert final_context.count("Leave README unchanged") == 1
    assert final_context.count("Inspect the local fixture only") == 1
    assert "What is the current progress?" not in final_context
    applied = [event for event in sidecar.events if event.get("event") == "steer.applied"]
    assert [event["request_id"] for event in applied] == ["owner-note", "owner-goal"]
    accepted = [event for event in sidecar.events if event.get("event") == "steer.accepted"]
    assert all(any(a["request_id"] == e["request_id"] and a["seq"] < e["seq"] for a in accepted) for e in applied)
    saved = json.loads(checkpoint.read_bytes())
    assert saved["goal"] == "Inspect the local fixture only"
    assert saved["applied_steers"] == ["owner-note", "owner-goal"]
    rows = [json.loads(line) for line in (checkpoint.parent / "steer.jsonl").read_text().splitlines()]
    assert [r["override_id"] for r in rows if r["op"] == "submit"] == ["owner-note", "owner-goal"]
    assert [r["override_ids"] for r in rows if r["op"] == "ack"] == [["owner-note", "owner-goal"]]


def test_steer_received_during_finish_supersedes_only_the_stale_finish(tmp_path):
    cfg = make_config(tmp_path)
    store = SteerStore(Path(cfg.session.dir) / "finish-boundary")
    notifications = []

    def stale_finish(messages):
        if any("Inspect once more" in str(message.get("content", "")) for message in messages):
            return act("finish", summary="updated response")
        store.submit("late-note", "note", "Inspect once more")
        return act("finish", summary="old response")

    model = FakeModel(stale_finish)
    deps, _ = make_deps(model, FakeBridge(),
                        steer=LocalSteerTransport(store, on_applied=lambda ids: notifications.extend(ids)))
    report = run_task(cfg, deps, "original goal", "finish-boundary")
    assert report.summary == "updated response" and len(model.calls) == 2
    assert json.dumps(model.calls[-1]).count("Inspect once more") == 1
    assert notifications == ["late-note"] and store.pending() == []


@pytest.mark.parametrize("kind", ["note", "goal"])
def test_new_directive_requires_fresh_goal_evidence_and_keeps_checks(tmp_path, trusted_tmp_workspace, kind):
    from sqwidix.goal import GoalSpec, parse_checks

    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir()
    (root / "evidence.txt").write_text("verified marker")
    store = SteerStore(Path(cfg.session.dir) / "fresh-goal")

    def after_read(_seq, event, summary):
        if event == "step_done" and "шаг 1: read" in summary:
            store.submit("revision", kind, "Inspect again before finishing")

    transport = LocalSteerTransport(store)
    model = FakeModel([act("read", path="evidence.txt"), act("finish", summary="try old proof"),
                       act("read", path="evidence.txt", start_line=1, end_line=1),
                       act("finish", summary="freshly checked")])
    deps, _ = make_deps(model, FakeBridge(), steer=transport, observer=after_read,
                        goal=GoalSpec("initial objective", parse_checks(["contains:verified marker"])))
    report = run_task(cfg, deps, "initial objective", "fresh-goal")
    assert report.stop_reason == "finish" and report.goal_verified is True
    assert len(model.calls) == 4
    saved = Session(Path(cfg.session.dir), "fresh-goal").read_checkpoint()
    assert saved["goal_spec"]["checks"] == ["contains:verified marker"]
    expected = "Inspect again before finishing" if kind == "goal" else "initial objective"
    assert saved["goal"] == saved["goal_spec"]["objective"] == expected
    assert store.pending() == []


def test_ack_failure_keeps_notification_pending_and_resume_does_not_reinsert_instruction(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    store = SteerStore(Path(cfg.session.dir) / "ack-failure")
    store.submit("owner-note", "note", "Do not edit README")
    emitted = []
    append = store._append_record

    def refuse_ack(row):
        if row["op"] == "ack":
            raise OSError("synthetic ACK refusal")
        append(row)

    monkeypatch.setattr(store, "_append_record", refuse_ack)
    transport = LocalSteerTransport(store, on_applied=lambda ids: emitted.extend(ids))
    first = FakeModel([ModelError("pause")])
    deps, _ = make_deps(first, FakeBridge(), steer=transport)
    assert run_task(cfg, deps, "unchanged goal", "ack-failure").partial
    session = Session(Path(cfg.session.dir), "ack-failure")
    saved = session.read_checkpoint()
    assert saved["applied_steers"] == saved["unacked_steers"] == ["owner-note"]
    assert emitted == [] and store.pending()
    monkeypatch.setattr(store, "_append_record", append)

    def notify(ids):
        assert session.read_checkpoint()["applied_steers"] == list(ids)
        disk = [json.loads(line) for line in store.path.read_text().splitlines()]
        assert disk[-1]["op"] == "ack" and disk[-1]["override_ids"] == list(ids)
        emitted.extend(ids)

    again = FakeModel([act("finish", summary="done")])
    resumed, _ = make_deps(again, FakeBridge(), steer=LocalSteerTransport(store, on_applied=notify))
    assert resume_task(cfg, resumed, session.id).stop_reason == "finish"
    assert json.dumps(again.calls[0]).count("Do not edit README") == 1
    assert session.read_checkpoint()["goal"] == "unchanged goal"
    assert emitted == ["owner-note"] and store.pending() == []


def test_checkpoint_failure_does_not_ack_or_apply_to_model(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    store = SteerStore(Path(cfg.session.dir) / "checkpoint-failure")
    store.submit("owner-goal", "goal", "new goal")
    emitted = []
    write = Session.write_checkpoint

    def refuse(self, state):
        if state.get("applied_steers"):
            raise OSError("synthetic checkpoint refusal")
        return write(self, state)

    monkeypatch.setattr(Session, "write_checkpoint", refuse)
    model = FakeModel([act("finish", summary="not called")])
    deps, _ = make_deps(model, FakeBridge(), steer=LocalSteerTransport(store, on_applied=lambda ids: emitted.extend(ids)))
    report = run_task(cfg, deps, "original", "checkpoint-failure")
    assert report.partial and model.calls == [] and emitted == []
    saved = Session(Path(cfg.session.dir), "checkpoint-failure").read_checkpoint()
    assert saved["goal"] == "original" and saved["applied_steers"] == []
    assert [item.override_id for item in store.pending()] == ["owner-goal"]


def test_notification_retry_reuses_id_after_ack_without_another_store_record(tmp_path):
    store = SteerStore(tmp_path / "notify")
    store.submit("owner-note", "note", "focus")
    emitted = []
    calls = []

    def notify(ids):
        calls.append(list(ids))
        if len(calls) == 1:
            raise OSError("synthetic event refusal")
        emitted.extend(ids)

    transport = LocalSteerTransport(store, on_applied=notify)
    with pytest.raises(OSError):
        transport.applied(["owner-note", "owner-note"])
    transport.applied(["owner-note"])
    transport.applied(["owner-note"])
    assert calls == [["owner-note"], ["owner-note"]] and emitted == ["owner-note"]
    rows = [json.loads(line) for line in store.path.read_text().splitlines()]
    assert [row["op"] for row in rows] == ["submit", "ack"]
