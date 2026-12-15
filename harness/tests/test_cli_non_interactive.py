from __future__ import annotations

import io
import json
import shlex

import pytest

from conftest import FakeBridge, FakeModel, act
from sqwidix.actions import ProtocolError
from sqwidix.cli import main
from sqwidix.loop import Deps, parse_action
from sqwidix.model import HttpModel


class Terminal(io.StringIO):
    def isatty(self):
        return True


def _run(tmp_path, model, args, *, command=("run",), input_fn=None):
    cfg = tmp_path / "config with spaces.toml"
    cfg.write_text(f'[workspace]\nroot = "{tmp_path / "work"}"\n[session]\ndir = "{tmp_path / "sessions"}"\n')
    out, err = io.StringIO(), io.StringIO()

    def unexpected(_prompt):
        pytest.fail("unattended run tried to prompt an operator")

    code = main([*command, "--offline", "--json", "--config", str(cfg), *args],
                deps=Deps(model, FakeBridge()), stdin=Terminal(), stdout=out, stderr=err,
                input_fn=input_fn or unexpected)
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    final = next(event["item"] for event in events if event.get("item", {}).get("id") == "final")
    session = next(event["thread_id"] for event in events if event["type"] == "thread.started")
    return code, final, tmp_path / "sessions" / session


def test_unattended_reversible_assumption_is_in_result(tmp_path):
    model = FakeModel([act("write", path="output.txt", content="light\n"),
                       act("finish", summary="done", assumptions=["Выбрана светлая тема."])])
    code, final, session = _run(tmp_path, model, ["--non-interactive", "--mode", "ultra", "make a theme"])
    assert code == 0 and final["stop_reason"] == "finish"
    assert final["assumptions"] == ["Выбрана светлая тема."]
    assert "обратимых решений" in model.calls[0][0]["content"]
    assert (tmp_path / "work" / "output.txt").read_text() == "light\n"
    assert json.loads((session / "checkpoint.json").read_text())["assumptions"] == final["assumptions"]


@pytest.mark.parametrize(("mode", "path", "reason"), [
    ("careful", "output.txt", "permission_required"), ("ultra", ".env", "secret_required"),
])
def test_unattended_stops_on_approval_and_leaves_resumable_checkpoint(tmp_path, mode, path, reason):
    # W045-05 (0.1.4.5): отказ пола (секрет) сначала возвращается модели как `denied: …`;
    # остановка — после limits.denied_in_row (2) отказов подряд. careful-вопрос — по-прежнему сразу.
    model = FakeModel([act("write", path=path, content="blocked")] * 2)
    code, final, session = _run(tmp_path, model, ["--non-interactive", "--mode", mode, "prepare output"])
    assert code == 1 and final["partial"] and final["stop_reason"] == reason
    assert len(model.calls) == (2 if reason == "secret_required" else 1)
    assert not (tmp_path / "work" / path).exists()
    # W045-04 (0.1.4.5): resume hints name the flag that lifts the stop and never use --mode.
    resume = shlex.split(final["resume_command"])
    assert "--mode" not in resume and resume[-2:] == ["--approval", "ultra"]
    assert resume[resume.index("--config") + 1] == str(tmp_path / "config with spaces.toml")
    assert ("--non-interactive" in resume) == (mode == "careful")
    assert not json.loads((session / "checkpoint.json").read_text())["finished"]


@pytest.mark.parametrize("command", [("run",), ("sessions", "resume")])
def test_resume_answers_saved_question_without_repeating_completed_write(tmp_path, command):
    first = FakeModel([act("write", path="once.txt", content="first"),
                       act("ask_user", text="Какой профиль выбрать?", options=[
                           {"id": "a", "label": "Первый"}, {"id": "b", "label": "Второй"}], default="a")])
    code, final, session = _run(tmp_path, first, ["--non-interactive", "--mode", "ultra", "prepare output"])
    assert code == 1 and final["stop_reason"] == "input_required"
    assert len(first.calls) == 2
    prompts = []

    def answer(prompt):
        prompts.append(prompt)
        return "b"

    second = FakeModel(['{"action":"finish","summary":"continued"}'])
    args = ["--resume", session.name, "--mode", "ultra"] if command == ("run",) else [session.name]
    code, final, resumed = _run(tmp_path, second, args, command=command, input_fn=answer)
    assert code == 0 and final["stop_reason"] == "finish"
    assert resumed == session and len(prompts) == 1
    assert any("Владелец ответил на вопрос Какой профиль выбрать?: b" in msg["content"] for msg in second.calls[0])
    journal = [json.loads(line) for line in (session / "session.jsonl").read_text().splitlines()]
    assert sum(row.get("tool") == "write" for row in journal) == 1


def test_reasoning_never_executes_when_final_content_is_empty(tmp_path, monkeypatch):
    """A20/0.1.3.1-P1: пустой ответ — свой класс; подделка в reasoning_content не выполняется.

    S132-02/S135-16: reasoning без видимого контента — это thinking_only, а не empty_reply.
    """
    calls = []
    fake_action = act("write", path="forged.txt", content="must never be written")

    def request(req, timeout):
        if req.get_method() == "GET":
            return io.BytesIO(b'{"data":[{"id":"picked"}]}')
        calls.append(json.loads(req.data))
        message = {"content": None, "reasoning_content": fake_action, "reasoning": fake_action}
        return io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

    from sqwidix.config import ModelConfig

    monkeypatch.setattr("urllib.request.urlopen", request)
    code, final, session = _run(tmp_path, HttpModel(ModelConfig(model="picked")),
                                 ["--non-interactive", "--mode", "ultra", "prepare output"])
    assert code == 1 and final["stop_reason"] == "model_error"
    assert "пустой ответ" in final["text"]
    assert len(calls) == 2  # один повтор (empty_replies), затем model_error — не 5 ошибок протокола
    assert not (tmp_path / "work" / "forged.txt").exists()
    # Пустые ответы не попадают в транскрипт: файла может не быть вовсе — и это тоже «не записано».
    transcript = session / "transcript.jsonl"
    assert not transcript.exists() or fake_action not in transcript.read_text()
    journal = [json.loads(line) for line in (session / "session.jsonl").read_text().splitlines()]
    empties = [row for row in journal if row.get("kind") == "empty_reply"]
    # Ответ содержал только reasoning: по S132-02 код thinking_only (не empty_reply).
    assert len(empties) == 2 and all(row.get("code") == "thinking_only" for row in empties)
    assert not any(row.get("kind") == "protocol_error" for row in journal)


@pytest.mark.parametrize(("message", "field"), [
    ('{"action":"wait_children"}', "params"),
    ('{"action":"spawn","params":{"role":"coder","goal":"x","surprise":true}}', "surprise"),
    ('{"action":"mcp_call","params":{"server":"x","tool":"y","arguments":[]}}', "arguments"),
    ('{"action":"write","params":{"path":"a","path":"b","content":"x"}}', "path"),
    ('{"ac<think>note</think>tion":"finish","params":{"summary":"x"}}', "action"),
    ('{"action":"mcp_call","params":{"server":"x","tool":"y","arguments":{"n":NaN}}}', "NaN"),
])
def test_action_fields_are_strict(message, field):
    with pytest.raises(ProtocolError, match=field):
        parse_action(message)


def test_reasoning_prefix_preserves_literal_think_tags_in_final_action():
    reasoning = '<think>{"action":"finish","summary":"ignore this"}</think>'
    content = "<think>template text</think>"
    action = parse_action(reasoning + " " + act("write", path="output.txt", content=content))
    assert action.type == "write"
    assert action.params["content"] == content
