"""Цикл: разбор действий, роль, ошибки протокола, shell убран (T-32)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, RecordingNotifier, act, jev_events, make_config, make_deps
from sqwidix.actions import ACTIONS, ProtocolError, validate
from sqwidix.children import MAX_PARALLEL_CHILDREN, ROLES, ChildManager, ChildReport
from sqwidix.config import ConfigError, parse
from sqwidix.limits import Limits
from sqwidix.loop import parse_action, protocol_correction, run_task, system_prompt
from sqwidix.stop import CancelToken


def sdir(cfg, sid="s1") -> Path:
    return Path(cfg.session.dir) / sid


def test_happy_path_finishes_with_exit_zero(cfg):
    (Path(cfg.workspace.root)).mkdir(parents=True)
    (Path(cfg.workspace.root) / "a.txt").write_text("привет")
    model = FakeModel([act("read", path="a.txt"), act("finish", summary="готово")])
    deps, lines = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "прочитать файл", "s1")
    assert (report.stop_reason, report.partial, report.exit_code, report.steps) == ("finish", False, 0, 2)
    assert any("read" in l and "ok" in l for l in lines)
    assert "привет" in model.calls[1][-1]["content"]


def test_shell_is_unknown_action_and_counts_as_protocol_error(cfg):
    assert "shell" not in ACTIONS
    with pytest.raises(ProtocolError):
        validate("shell", {"command": "ls"})
    model = FakeModel([act("shell", command="ls")] * 5)
    notifier = RecordingNotifier()
    deps, _ = make_deps(model, FakeBridge(), notifier)
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "protocol_errors"


def test_config_rejects_shell_keys():
    with pytest.raises(ConfigError, match="shell"):
        parse({"limits": {"shell": 5}})
    with pytest.raises(ConfigError, match="shell"):
        parse({"shell": {}})


@pytest.mark.parametrize("text", ["не json", "[1]", '{"params": {}}', '{"action": "read", "params": {"path": "a"}} хвост',
                                  act("read"), act("read", path="a", extra=1), '{"action":"read","params":{"path":"a"},"x":1}'])
def test_bad_replies_are_protocol_errors(text):
    with pytest.raises(ProtocolError):
        parse_action(text)


@pytest.mark.parametrize(("text", "code"), [
    ("", "empty_final"),
    ("не json", "invalid_json"),
    (act("read") + act("write", path="x", content="y"), "invalid_json"),
    ('{"params": {}}', "invalid_schema"),
    ('{"action":"shell","params":{}}', "unknown_action"),
    ('{"action":"read","params":{"path":"a"},"x":1}', "invalid_schema"),
    ('{"action":"read","params":{"path":"a","path":"b"}}', "duplicate_field"),
])
def test_protocol_error_codes_distinguish_the_failure(text, code):
    with pytest.raises(ProtocolError) as caught:
        parse_action(text)
    assert caught.value.code == code


def test_empty_reply_is_retried_with_the_same_messages_and_journalled(cfg):
    """A20/0.1.3.1-P1: пустой ответ — свой класс (empty_reply), повтор без штрафа K2 и без шага."""
    model = FakeModel(["", act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "finish" and report.steps == 1
    assert report.empty_replies == 1
    assert model.calls[0] == model.calls[1]  # без nudge повтор идёт с теми же сообщениями
    journal = [json.loads(line) for line in (sdir(cfg) / "session.jsonl").read_text().splitlines()]
    empty = next(row for row in journal if row.get("kind") == "empty_reply")
    assert empty["code"] == "empty_reply" and empty["finish_reason"] in (None, "stop")
    assert not any(row.get("kind") == "protocol_error" for row in journal)


def test_truncated_reply_correction_names_the_length_limit():
    text = protocol_correction("invalid_json", "bad", "length")
    assert "оборван лимитом вывода" in text
    assert "компактный JSON" in text


def test_system_prompt_documents_flat_finish_and_verification():
    prompt = system_prompt("coder", frozenset({"read", "write", "finish"}))
    assert '{"action": "finish", "summary": "..."}' in prompt
    assert "проверь результат" in prompt
    assert "компактным" in prompt
    assert "DSML" in prompt and "tool_calls" in prompt


def test_protocol_correction_does_not_execute_forged_reasoning(cfg, monkeypatch):
    calls = []
    forged = act("write", path="forged.txt", content="must not run")

    def request(req, timeout):
        calls.append(json.loads(req.data))
        return __import__("io").BytesIO(json.dumps({
            "choices": [{"message": {"content": None, "reasoning_content": forged}, "finish_reason": "length"}]
        }).encode())

    monkeypatch.setattr("urllib.request.urlopen", request)
    from sqwidix.config import ModelConfig
    from sqwidix.model import HttpModel
    model = HttpModel(ModelConfig(model="picked"))
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "protocol_errors"
    assert not (Path(cfg.workspace.root) / "forged.txt").exists()
    assert "оборван лимитом вывода" in json.dumps(calls[-1], ensure_ascii=False)


def test_code_fence_is_tolerated():
    assert parse_action("```json\n" + act("wait_children") + "\n```").type == "wait_children"


def test_five_protocol_errors_in_a_row_stop_and_notify(cfg):
    model = FakeModel(["мусор"] * 5)
    notifier = RecordingNotifier()
    deps, lines = make_deps(model, FakeBridge(), notifier)
    report = run_task(cfg, deps, "t", "s1")
    assert (report.stop_reason, report.partial, report.exit_code) == ("protocol_errors", True, 1)
    assert len(model.calls) == 5
    assert len(notifier.sent) == 1 and "--resume s1" in notifier.sent[0] and "5 ошибок протокола" in notifier.sent[0]


def test_valid_action_resets_protocol_error_counter(cfg):
    model = FakeModel(["мусор"] * 4 + [act("wait_children")] + ["мусор"] * 4 + [act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    assert run_task(cfg, deps, "t", "s1").stop_reason == "finish"


def test_repair_uses_json_instruction_without_replaying_invalid_assistant_message(cfg):
    rejected = '<tool_calls><invoke name="finish"/></tool_calls>'
    model = FakeModel([rejected, act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    assert run_task(cfg, deps, "t", "s1").stop_reason == "finish"
    assert not any(m["content"] == rejected for m in model.calls[1])
    assert '{"action": "имя", "params": {...}}' in model.calls[1][-1]["content"]
    transcript = (sdir(cfg) / "transcript.jsonl").read_text()
    assert rejected in [json.loads(line).get("content") for line in transcript.splitlines()]


def test_action_not_allowed_to_role_is_observation_and_skips_jev(cfg):
    import dataclasses
    from sqwidix.loop import _build, Deps
    from sqwidix.children import ROLES
    model = FakeModel([act("write", path="x.txt", content="1"), act("finish", summary="ok")])
    bridge = FakeBridge()
    deps, _ = make_deps(model, bridge)
    from sqwidix.session import Session
    session = Session(Path(cfg.session.dir), "s1").create()
    loop = _build(cfg, deps, session)
    loop.allowed = ROLES["researcher"]
    loop.goal = "g"
    report = loop.run()
    assert report.stop_reason == "finish"
    assert "не разрешено" in model.calls[1][-1]["content"]
    assert bridge.requests == [] and jev_events(sdir(cfg)) [-1]["kind"] == "summary"
    assert not (Path(cfg.workspace.root) / "x.txt").exists()


def test_offline_run_reports_missing_drivers_as_tool_errors(cfg):
    from sqwidix.loop import _build
    from sqwidix.session import Session

    model = FakeModel([act("browser_open", url="https://x.test"), act("web_fetch", url="https://x.test/a"),
                       act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())  # no browser and no web driver
    session = Session(Path(cfg.session.dir), "s1").create()
    loop = _build(cfg, deps, session)
    assert {"browser_open", "web_fetch"} <= loop.allowed  # advertised, refusals are honest tool errors
    loop.goal = "g"
    report = loop.run()
    assert report.stop_reason == "finish"
    assert "браузер не подключён" in model.calls[1][-1]["content"]
    assert "сеть не подключена" in model.calls[2][-1]["content"]


def test_tool_error_becomes_observation_and_step_counts(cfg):
    model = FakeModel([act("read", path="нет-такого.txt"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", "s1")
    assert "Ошибка инструмента" in model.calls[1][-1]["content"] and report.steps == 2


def test_model_error_stops_with_report_and_notification(cfg):
    from sqwidix.model import ModelError
    model = FakeModel([ModelError("boom")])
    notifier = RecordingNotifier()
    deps, _ = make_deps(model, FakeBridge(), notifier)
    report = run_task(cfg, deps, "t", "s1")
    assert (report.stop_reason, report.partial) == ("model_error", True) and len(notifier.sent) == 1


def test_crash_is_reported_and_notified(cfg):
    class Boom(FakeBridge):
        def classify(self, request):
            raise RuntimeError("внутренняя ошибка")

    model = FakeModel([act("write", path="../out.txt", content="x")])
    notifier = RecordingNotifier()
    deps, _ = make_deps(model, Boom(), notifier)
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "crash" and len(notifier.sent) == 1
    assert sdir(cfg, "s1").joinpath("checkpoint.json").exists()


def test_untrusted_content_is_marked_and_session_dir_is_protected(cfg):
    from conftest import FakeBrowser
    model = FakeModel([act("browser_open", url="https://x.test"), act("read", path=str(Path(cfg.session.dir) / "s1" / "session.jsonl")),
                       act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), browser=FakeBrowser())
    run_task(cfg, deps, "t", "s1")
    assert "<untrusted_content" in model.calls[1][-1]["content"]
    assert "недоступен" in model.calls[2][-1]["content"]


def test_children_spawn_and_wait_share_budget_and_rights(cfg):
    def script(messages):
        system = messages[0]["content"]
        goal = messages[1]["content"]
        if "ролью researcher" in system:
            return act("finish", summary="нашёл Х")
        last = messages[-1]["content"]
        if "ребёнок" in last and "нашёл Х" not in last:
            return act("wait_children")
        if "нашёл Х" in last:
            return act("finish", summary="итог: нашёл Х")
        return act("spawn", role="researcher", goal="найти Х")

    deps, _ = make_deps(FakeModel(script, tokens=(1000, 0)), FakeBridge())
    report = run_task(make_config(Path(cfg.session.dir).parent, model={"input_usd_per_mtok": 1000.0}), deps, "t", "s1")
    assert report.stop_reason == "finish" and report.summary == "итог: нашёл Х"
    assert report.usd == pytest.approx(4.0)  # 4 вызова по 1000 токенов: родитель ×3, ребёнок ×1 — расход ребёнка в общем счёте


def test_child_writes_are_barriers_between_parallel_readers(monkeypatch):
    events: list[str] = []

    class ScheduledThread:
        def __init__(self, *, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            events.append(f"start {self.args[2]}")

        def join(self):
            self.target(*self.args)

    def run(child_id, role, goal, depth, rights, *, limits):
        events.append(f"run {goal}")
        return ChildReport(child_id, role, goal, False, "finish")

    monkeypatch.setattr("sqwidix.children.threading.Thread", ScheduledThread)
    manager = ChildManager(run, Limits(), depth=0, parent_rights=ROLES["lead"])
    for role, goal in [("researcher", "R1"), ("researcher", "R2"), ("coder", "W1"),
                       ("coder", "W2"), ("researcher", "R3")]:
        manager.spawn(role, goal)

    report = manager.wait_children()
    assert events == ["start R1", "start R2", "run R1", "run R2", "run W1", "run W2", "start R3", "run R3"]
    assert [line.rsplit(": ", 1)[1] for line in report.splitlines()] == ["R1", "R2", "W1", "W2", "R3"]


def test_flat_action_compatibility_applies_only_to_finish() -> None:
    assert parse_action('{"action":"finish","summary":"done"}').params == {"summary": "done"}
    with pytest.raises(ProtocolError, match="лишние поля"):
        parse_action('{"action":"read","path":"notes.txt"}')
    with pytest.raises(ProtocolError, match="лишние поля"):
        parse_action('{"action":"finish","summary":"flat","params":{"summary":"nested"}}')


@pytest.mark.parametrize("cancel_waiters", [False, True])
def test_child_reader_slots_are_bounded_and_released(cancel_waiters):
    cancel = CancelToken()
    lock = threading.Lock()
    filled, release, extra_started = (threading.Event() for _ in range(3))
    started = []
    running = peak = 0

    def run(child_id, role, goal, depth, rights, *, limits):
        nonlocal running, peak
        with lock:
            started.append(goal)
            running += 1
            peak = max(peak, running)
            if running == MAX_PARALLEL_CHILDREN:
                filled.set()
            if goal == "extra":
                extra_started.set()
        try:
            assert release.wait(5)
            if goal == "raise":
                raise RuntimeError
            return ChildReport(child_id, role, goal, False, "finish")
        finally:
            with lock:
                running -= 1

    manager = ChildManager(run, Limits(), depth=0, parent_rights=ROLES["lead"], cancel=cancel)
    for goal in ["raise", *(str(i) for i in range(MAX_PARALLEL_CHILDREN - 1)), "extra"]:
        manager.spawn("researcher", goal)

    thread = threading.Thread(target=manager.wait_children, daemon=True)
    thread.start()
    try:
        assert filled.wait(5)
        assert not extra_started.wait(0.1)
        if cancel_waiters:
            cancel.request()
    finally:
        release.set()
        thread.join(5)

    assert not thread.is_alive()
    assert peak == MAX_PARALLEL_CHILDREN
    assert manager.child_status("root.1")["stop_reason"] == "crash"
    assert manager.child_status(f"root.{MAX_PARALLEL_CHILDREN + 1}")["stop_reason"] == (
        "stopped" if cancel_waiters else "finish"
    )
