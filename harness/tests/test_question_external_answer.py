"""P020 A19: a live sidecar observes one decision published by another client."""

import io
import json
import threading
from pathlib import Path

import pytest

from conftest import FakeModel, act, make_config
from sqwidix.loop import Deps
from sqwidix.questions import QuestionError, QuestionStore
from sqwidix.sidecar import SidecarServer


def test_background_question_is_announced_before_the_next_model_call(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cfg = make_config(tmp_path, workspace={"root": str(workspace)})
    output = io.StringIO()
    entered, release = threading.Event(), threading.Event()
    calls = []

    def respond(messages):
        calls.append(messages)
        if len(calls) == 1:
            return act("ask_user", text="Background choice", background=True)
        entered.set()
        assert release.wait(4)
        return act("finish", summary="Background run completed")

    server = SidecarServer(cfg, stdin=io.StringIO(""), stdout=output, stderr=io.StringIO(),
                           deps_factory=lambda _cfg, _cmd: Deps(model=FakeModel(respond), approval_mode="careful"))
    server.handle_command(json.dumps({"v": 1, "id": "start-bg", "cmd": "start", "cycle": "c-background",
                                      "session": "s-background", "resume": False,
                                      "goal": "Ask a nonblocking question", "workspace": str(workspace), "role": "lead",
                                      "permission": "read_only", "network": "denied", "deadline": {"kind": "minutes", "minutes": 1}}))
    try:
        assert entered.wait(3)
        frames = [json.loads(line) for line in output.getvalue().splitlines()]
        questions = [row for row in frames if row.get("event") == "question"]
        assert len(questions) == 1, "background owner decision never reached the live inbox"
        assert questions[0]["background"] is True
        assert server.state == "running", "background owner request must not pretend the worker is blocked"
        store = QuestionStore(Path(server.session_dir))
        store.answer(questions[0]["question_id"], text="accepted background decision")
        server.handle_command(json.dumps({"v": 1, "id": "stale-answer", "cmd": "answer",
                                          "question_id": questions[0]["question_id"], "text": "late conflicting decision"}))
        conflict = [json.loads(line) for line in output.getvalue().splitlines() if '"stale-answer"' in line][-1]
        assert conflict["ok"] is False and conflict["error"]["code"] == "question_already_answered"
        release.set()
        server._worker.join(timeout=3)
        frames = [json.loads(line) for line in output.getvalue().splitlines()]
        assert len([row for row in frames if row.get("event") == "question.answered"]) == 1
    finally:
        release.set()
        server.handle_command(json.dumps({"v": 1, "id": "shutdown-bg", "cmd": "shutdown"}))
        if server._worker is not None:
            server._worker.join(timeout=3)


def test_background_answer_keeps_the_foreground_question_open(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cfg = make_config(tmp_path, workspace={"root": str(workspace)})
    output = io.StringIO()
    foreground_ready = threading.Event()
    model = FakeModel([act("ask_user", text="Background request", background=True),
                       act("ask_user", text="Foreground request"),
                       act("finish", summary="Both decisions delivered")])
    server = SidecarServer(cfg, stdin=io.StringIO(""), stdout=output, stderr=io.StringIO(),
                           deps_factory=lambda _cfg, _cmd: Deps(model=model, approval_mode="careful"))
    emit = server._emit_event

    def record(name, payload, **kwargs):
        result = emit(name, payload, **kwargs)
        if name == "question" and payload.get("text") == "Foreground request":
            foreground_ready.set()
        return result

    server._emit_event = record
    server.handle_command(json.dumps({"v": 1, "id": "start-mixed", "cmd": "start", "cycle": "c-mixed",
                                      "session": "s-mixed", "resume": False, "workspace": str(workspace),
                                      "goal": "Collect two owner decisions", "role": "lead", "permission": "read_only",
                                      "network": "denied", "deadline": {"kind": "minutes", "minutes": 1}}))
    try:
        assert foreground_ready.wait(3)
        pending = QuestionStore(Path(server.session_dir)).pending()
        background = next(item for item in pending if item.background)
        foreground = next(item for item in pending if not item.background)
        server.handle_command(json.dumps({"v": 1, "id": "answer-bg", "cmd": "answer",
                                          "question_id": background.question_id, "text": "background accepted"}))
        assert server.state == "waiting_user", "background answer cleared an unrelated foreground wait"
        server.handle_command(json.dumps({"v": 1, "id": "answer-fg", "cmd": "answer",
                                          "question_id": foreground.question_id, "text": "foreground accepted"}))
        server._worker.join(timeout=3)
        assert not server._worker.is_alive() and server.state == "completed"
        frames = [json.loads(line) for line in output.getvalue().splitlines()]
        assert len([row for row in frames if row.get("event") == "question.answered"]) == 2
        context = json.dumps(model.calls[-1], ensure_ascii=False)
        assert context.count("background accepted") == context.count("foreground accepted") == 1
    finally:
        server.handle_command(json.dumps({"v": 1, "id": "shutdown-mixed", "cmd": "shutdown"}))
        if server._worker is not None:
            server._worker.join(timeout=3)


def test_sidecar_observes_external_answer_and_does_not_repeat_it(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cfg = make_config(tmp_path, workspace={"root": str(workspace)})
    output = io.StringIO()
    asked = threading.Event()
    model = FakeModel([act("ask_user", text="Choose once"), act("finish", summary="Answered once")])
    server = SidecarServer(cfg, stdin=io.StringIO(""), stdout=output, stderr=io.StringIO(),
                           deps_factory=lambda _cfg, _cmd: Deps(model=model, approval_mode="careful"))
    emit = server._emit_event

    def record(name, payload, **kwargs):
        result = emit(name, payload, **kwargs)
        if name == "question":
            asked.set()
        return result

    server._emit_event = record
    server.handle_command(json.dumps({"v": 1, "id": "start", "cmd": "start", "cycle": "c-two-clients",
                                      "session": "s-two-clients", "resume": False,
                                      "goal": "Ask before finishing", "workspace": str(workspace), "role": "lead",
                                      "permission": "read_only", "network": "denied", "deadline": {"kind": "minutes", "minutes": 1}}))
    try:
        assert asked.wait(3)
        external = QuestionStore(Path(server.session_dir))
        stale = QuestionStore(Path(server.session_dir))
        question = external.pending()[0]
        external.answer(question.question_id, text="accepted by first client")
        with pytest.raises(QuestionError, match="already answered differently"):
            stale.answer(question.question_id, text="late other client")
        server._worker.join(timeout=2)
        assert not server._worker.is_alive(), "live sidecar did not observe the durable owner answer"
        assert server.state == "completed"
        context = json.dumps(model.calls[-1], ensure_ascii=False)
        assert context.count("accepted by first client") == 1
        frames = [json.loads(line) for line in output.getvalue().splitlines()]
        assert len([row for row in frames if row.get("event") == "finished"]) == 1
        assert len([row for row in frames if row.get("event") == "question.answered"]) == 1
    finally:
        server.handle_command(json.dumps({"v": 1, "id": "shutdown", "cmd": "shutdown"}))
        if server._worker is not None:
            server._worker.join(timeout=3)
