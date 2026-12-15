"""0.1.4.5 Z3-CHAT: intake opt-in (W045-02), busy worker guard (W045-08), /status (W045-09), /btw (W045-10)."""

from __future__ import annotations

import json
import threading
import time

import pytest
from conftest import FakeBridge, FakeModel, act, make_deps
from sqwidix.btw import _BTW_PROMPT_TAG, DEFAULT_BTW_MAX_STEPS, run_btw
from sqwidix.intake import IntakeSkill, build_feature_ideas, conduct
from sqwidix.loop import Report
from sqwidix.model import ModelReply
from sqwidix.tui import chat_repl
from sqwidix.tui.chat_repl import ChatReplState, _handle_slash


def _drive(steps):
    items = iter(steps)

    def input_fn(_prompt: str) -> str:
        item = next(items)
        return item() if callable(item) else item

    return input_fn


def _wait(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


# ---- W045-02: the approval mode never enables intake; ultra intake invents nothing ----


@pytest.mark.parametrize("blocking", [True, False])
def test_ultra_approval_sends_the_raw_task_without_invented_spec(cfg, blocking):
    model = FakeModel([act("finish", summary="done")])
    deps, _ = make_deps(model, FakeBridge())
    output: list[str] = []
    steps = ["create notes file"]
    if not blocking:
        steps.append(lambda: (_wait(lambda: any("[worker] итог" in line for line in output)), "/exit")[1])
    else:
        steps.append("/exit")

    code = chat_repl.run_chat_repl(cfg, deps, input_fn=_drive(steps), out_fn=output.append,
                                   approval_mode="ultra", blocking_turn=blocking)

    assert code == 0 and model.calls
    first_request = "\n".join(str(m.get("content", "")) for m in model.calls[0])
    assert "create notes file" in first_request
    for invented in ("# Spec", "acceptance: pytest", "delivery: код + тесты", "scope: только ядро",
                     "motivation: экономия времени"):
        assert invented not in first_request
    assert not any("spec одобрена" in line for line in output)


def test_ultra_intake_keeps_only_what_the_owner_said(tmp_path):
    skill = conduct("create notes file", ask=lambda _q: pytest.fail("ultra не спрашивает"),
                    approve=lambda _i: pytest.fail("ultra не спрашивает"), mode="ultra",
                    session_id="z3-ultra", store=tmp_path / "intake.json")
    spec = skill.handoff()
    assert skill.answers == {}
    assert [idea.id for idea in skill.ideas] == ["mvp"]
    assert "create notes file" in spec and "unknown" in spec
    for invented in ("pytest", "экономия времени", "только ядро", "код + тесты", "JSON",
                     "Подтверждает критерий готовности"):
        assert invented not in spec
    # Persisted state round-trips without resurrecting defaults.
    assert IntakeSkill.load(tmp_path / "intake.json").answers == {}


def test_feature_ideas_only_from_real_answers_and_grammar():
    assert [i.id for i in build_feature_ideas("goal", {})] == ["mvp"]
    ideas = build_feature_ideas("goal", {"users": "разработчик", "risks": "БД"})
    assert [i.id for i in ideas] == ["mvp", "safety", "adoption"]
    assert ideas[-1].title == "Короткая инструкция для пользователей (разработчик)"
    assert "для разработчик" not in " ".join(i.title for i in ideas)
    assert "ограничения и риски: БД." in ideas[1].why


def test_intake_slash_command_is_explicit_and_listed_in_help(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    goals: list[str] = []
    monkeypatch.setattr(chat_repl, "run_task",
                        lambda c, d, task, sid: goals.append(task) or Report("ok", False, "finish", 1, 0.0, sid))
    output: list[str] = []
    code = chat_repl.run_chat_repl(
        cfg, deps, input_fn=_drive(["/help", "/intake", "/intake bogus", "/mode ultra", "plain task",
                                    "/intake ultra", "spec task", "/intake off", "/exit"]),
        out_fn=output.append, blocking_turn=True)
    assert code == 0
    assert any("/intake <careful|ultra|off>" in line for line in output)
    assert "intake: off (доступно: careful, ultra, off)" in output
    assert "использование: /intake <careful|ultra|off>" in output
    assert goals[0] == "plain task"
    assert goals[1].startswith("# Spec: spec task") and "pytest" not in goals[1]
    assert "intake: off" in output


def test_run_chat_repl_rejects_unknown_intake_mode(cfg):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    with pytest.raises(ValueError):
        chat_repl.run_chat_repl(cfg, deps, input_fn=_drive(["/exit"]), out_fn=lambda _x: None, intake_mode="smart")


# ---- W045-08: mutating commands and new tasks while the worker is busy ----


class _BusyWorker:
    state = "running"


@pytest.mark.parametrize("line", ["/undo", "/redo", "/rewind", "/rewind 3 files", "/memory import",
                                  "/branch switch other", "/branch other", "/clear", "/new", "/resume abc"])
def test_mutating_commands_rejected_while_worker_busy(cfg, line):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    state = ChatReplState(cfg=cfg, deps=deps, client=None, approval_mode="ultra", active_session_id="s-1")
    state.history.append("keep me")
    state.worker = _BusyWorker()  # type: ignore[assignment]
    out: list[str] = []
    assert _handle_slash(state, line, out.append) == (False, 0)
    assert out and out[-1].startswith("worker_busy:") and "/stop-worker" in out[-1]
    assert state.active_session_id == "s-1" and state.history == ["keep me"] and state.active_branch == "main"


@pytest.mark.parametrize("line", ["/rewind list", "/memory search x", "/branch list", "/status", "/queue"])
def test_read_only_commands_are_not_treated_as_mutating(line):
    assert not chat_repl._mutating_command(line.split()[0], line.split()[1:])


def _blocked_repl(cfg, monkeypatch, steps, *, interactive):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    started, release = threading.Event(), threading.Event()
    executed: list[str] = []

    def run(_cfg, _deps, task, sid):
        if task == "first":
            started.set()
            assert release.wait(5.0)
        executed.append(task)
        return Report(f"ok:{task}", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", run)
    ids = iter(f"busy-{i}" for i in range(10))
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: next(ids))
    output: list[str] = []
    prompts: list[str] = []
    items = iter(["first", lambda: (started.wait(5.0), steps[0])[1], *steps[1:],
                  lambda: (release.set(), _wait(lambda: len(executed) >= 1 and
                                                any("итог: ok:first" in x for x in output)), "/exit")[2]])

    def input_fn(prompt: str) -> str:
        prompts.append(prompt)
        item = next(items)
        return item() if callable(item) else item

    code = chat_repl.run_chat_repl(cfg, deps, input_fn=input_fn, out_fn=output.append,
                                   approval_mode="ultra", interactive=interactive)
    return code, output, prompts, executed


def test_new_task_while_busy_offers_queue_enter_means_yes(cfg, monkeypatch):
    code, output, prompts, _ = _blocked_repl(cfg, monkeypatch, ["second", "", "/queue"], interactive=True)
    assert code == 0
    assert chat_repl.QUEUE_OFFER_PROMPT in prompts
    assert any("добавлено в очередь (позиция 1/" in line for line in output)
    assert any("1. [busy-1] second" in line for line in output)
    assert not any("worker_busy: используйте /queue" in line for line in output)


def test_new_task_while_busy_declined_is_not_queued(cfg, monkeypatch):
    code, output, _, _ = _blocked_repl(cfg, monkeypatch, ["second", "n", "/queue"], interactive=True)
    assert code == 0
    assert any("задача не поставлена" in line for line in output)
    assert any(line.startswith("очередь пуста") for line in output)


def test_new_task_while_busy_non_interactive_queues_and_reports(cfg, monkeypatch):
    code, output, prompts, _ = _blocked_repl(cfg, monkeypatch, ["second", "/queue"], interactive=False)
    assert code == 0
    assert chat_repl.QUEUE_OFFER_PROMPT not in prompts
    assert any("воркер занят — задача поставлена в очередь" in line for line in output)
    assert any("1. [busy-1] second" in line for line in output)


def test_undo_while_worker_running_is_rejected_end_to_end(cfg, monkeypatch):
    code, output, _, _ = _blocked_repl(cfg, monkeypatch, ["/undo", "/clear"], interactive=False)
    assert code == 0
    assert any(line.startswith("worker_busy: /undo") for line in output)
    assert any(line.startswith("worker_busy: /clear") for line in output)
    assert not any("undo выполнен" in line or "контекст чата очищен" in line for line in output)


# ---- W045-09: /status is one snapshot with live counters ----


def test_status_single_worker_field_and_live_steps_tokens(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([ModelReply("x", 10, 5), ModelReply("y", 7, 3)]), FakeBridge())
    ready, release = threading.Event(), threading.Event()

    def run(_cfg, turn_deps, task, sid):
        turn_deps.model.complete([{"role": "user", "content": task}])
        turn_deps.observer(1, "step_done", "root шаг 1: read")
        turn_deps.model.complete([{"role": "user", "content": task}])
        turn_deps.observer(2, "step_done", "root шаг 2: read")
        turn_deps.observer(3, "progress_heartbeat", "root шаг 2")
        ready.set()
        assert release.wait(5.0)
        return Report("done", False, "finish", 2, 0.0, sid, tokens_in=17, tokens_out=8)

    monkeypatch.setattr(chat_repl, "run_task", run)
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "live-1")
    output: list[str] = []
    code = chat_repl.run_chat_repl(
        cfg, deps, out_fn=output.append, approval_mode="ultra",
        input_fn=_drive(["task", lambda: (ready.wait(5.0), "/status")[1],
                         lambda: (release.set(), _wait(lambda: any("[worker] итог" in x for x in output)),
                                  "/status")[2], "/exit"]))
    assert code == 0
    statuses = [line for line in output if line.startswith("сессия:")]
    assert len(statuses) == 2
    running, idle = statuses
    for line in statuses:
        assert "воркер:" not in line and line.count("worker:") == 1
    assert "worker: running" in running and "шагов: 2 |" in running and "токены: in=17 out=8" in running
    # After the report the accounted numbers replace the live ones (no double counting).
    assert "worker: idle" in idle and "шагов: 2 |" in idle and "токены: in=17 out=8" in idle


def test_status_blocking_turn_has_no_duplicate_worker_label(cfg):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    output: list[str] = []
    chat_repl.run_chat_repl(cfg, deps, input_fn=_drive(["/status", "/exit"]), out_fn=output.append,
                            blocking_turn=True)
    line = next(x for x in output if x.startswith("сессия:"))
    assert "воркер:" not in line and line.count("worker:") == 1


# ---- W045-10: /btw shows text, not the JSON protocol ----


class _Replies:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    def complete(self, messages):
        self.calls.append(messages)
        return self.replies.pop(0)


@pytest.mark.parametrize("raw, expected", [
    (json.dumps({"action": "finish", "params": {"summary": "42"}}), "42"),
    (json.dumps({"action": "finish", "summary": "42"}), "42"),
    (json.dumps({"text": "6*7 = 42"}), "6*7 = 42"),
    ("```json\n" + json.dumps({"action": "finish", "params": {"summary": "42"}}) + "\n```", "42"),
    ("Side answer: 42", "Side answer: 42"),
])
def test_btw_unwraps_protocol_json(raw, expected):
    res = run_btw("what is 6*7?", model=_Replies([ModelReply(raw)]))
    assert res.answer == expected and res.steps == 1


def test_btw_prompt_forbids_json_protocol_and_tools_and_keeps_limits():
    assert "plain text" in _BTW_PROMPT_TAG and "JSON" in _BTW_PROMPT_TAG and "tools" in _BTW_PROMPT_TAG
    assert DEFAULT_BTW_MAX_STEPS == 2
    model = _Replies([ModelReply(act("write", path="notes.md", content="x")),
                      ModelReply(act("finish", summary="42"))])
    res = run_btw("what is 6*7?", model=model, system_prompt="SYS", history=[{"role": "user", "content": "t"}],
                  tool_schemas=[{"name": "write"}])
    assert res.answer == "42" and res.steps == 2 and res.denied_tool_calls == ("write",)
    assert res.cache_prefix_preserved is True
    assert model.calls[0][0] == {"role": "system", "content": "SYS"}
    assert "JSON" in model.calls[0][-1]["content"]


def test_btw_slash_shows_text(cfg):
    model = _Replies([ModelReply(json.dumps({"action": "finish", "params": {"summary": "42"}}))])
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    state = ChatReplState(cfg=cfg, deps=deps, client=None, approval_mode="ultra")
    state.deps = deps.__class__(**{**deps.__dict__, "model": model})
    out: list[str] = []
    _handle_slash(state, "/btw what is 6*7?", out.append)
    assert out == ["[btw] 42"]
