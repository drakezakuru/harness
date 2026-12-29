"""Серверные дети: идемпотентный spawn, ожидание с приостановкой, ровно-один-раз проекция, resume, слияние результатов.

Транспорт — in-memory имитация сервера; модель — сценарий через `chat` рантайма. Файлы настоящие (tmp_path).
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

import sqwidix.children as children_mod
from conftest import FakeBridge, FakeModel, RecordingNotifier, act, make_deps
from sqwidix.children import ChildManager, ChildStateError
from sqwidix.limits import Budget, Limits
from sqwidix.loop import resume_task
from sqwidix.port import ToolError
from sqwidix.server_children import (
    ChildOutcome, MergeConflict, PartResult, ServerChildren, SpawnReceipt, WaitResult, WaitSuspended, materialize_merge,
    merge_results,
)
from sqwidix.server_model import ServerChatReply
from sqwidix.server_runtime import ServerRuntimeError, compute_result, copy_tree, run_server_task, tree_manifest
from sqwidix.session import SessionError


class FakeTransport:
    """Имитация сервера: дети по ключу, управляемые состояния, счётчики вызовов."""

    def __init__(self) -> None:
        self.children: dict[str, dict] = {}
        self.spawn_calls: list[tuple[str, str, str]] = []
        self.wait_calls: list[tuple[str, ...]] = []
        self.suspend_on_wait = False
        self.lock = threading.Lock()

    def spawn(self, key, role, goal):
        with self.lock:
            self.spawn_calls.append((key, role, goal))
            ch = self.children.get(key)
            if ch is None:
                ch = self.children[key] = {"id": f"task-{len(self.children) + 1}", "role": role, "goal": goal, "outcome": None,
                                           "summary": "", "result_id": None, "attempt": 1, "limits": (), "status": "RUNNING"}
                return SpawnReceipt(ch["id"], key, role, goal, False)
            return SpawnReceipt(ch["id"], key, ch["role"], ch["goal"], True)

    def finish(self, key, outcome="completed", summary="готово", result_id=None, attempt=1, limitations=()):
        ch = self.children[key]
        ch.update(outcome=outcome, summary=summary, result_id=result_id or f"res-{ch['id']}-{attempt}", attempt=attempt,
                   limits=tuple(limitations),
                   status={"completed": "SUCCEEDED", "partial": "SUCCEEDED", "failed": "FAILED",
                           "cancelled": "CANCELLED"}[outcome])

    def _outcome(self, ch, key):
        return ChildOutcome(ch["id"], key, ch["role"], ch["outcome"] is not None, ch["outcome"], ch["summary"],
                            ch["limits"], ch["result_id"], ch["attempt"], ch["status"])

    def collect(self, child_ids):
        by_id = {c["id"]: (k, c) for k, c in self.children.items()}
        return tuple(self._outcome(by_id[i][1], by_id[i][0]) for i in child_ids)

    def wait(self, child_ids):
        with self.lock:
            self.wait_calls.append(tuple(child_ids))
        outs = self.collect(child_ids)
        if self.suspend_on_wait and not all(o.terminal for o in outs):
            return WaitResult(True, outs)
        return WaitResult(False, outs)


class Chat:
    """Сценарий chat: список строк либо исключений; запоминает все сообщения."""

    def __init__(self, items):
        self.items, self.calls = list(items), []

    def __call__(self, messages):
        self.calls.append([dict(m) for m in messages])
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return ServerChatReply(item, 1, 1)


def run(tmp_path, chat, transport, *, resume=False, notified=None, **kw):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    kw.setdefault("allow_write", True)
    kw.setdefault("confirm", lambda *_: True)
    return run_server_task(goal="цель", role=kw.pop("role", "coder"), workdir=work, session_dir=tmp_path / "sessions",
                           session_id="s1", chat=chat, children=transport, resume=resume, **kw)


def cp(tmp_path):
    return json.loads((tmp_path / "sessions" / "s1" / "checkpoint.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def no_local_runner(monkeypatch):
    """Локальный запуск детей в серверном режиме недопустим вовсе."""
    def boom(*a, **k):
        raise AssertionError("локальный ChildManager не должен работать в серверном режиме")
    monkeypatch.setattr(children_mod.ChildManager, "wait_children", boom)
    monkeypatch.setattr(children_mod.ChildManager, "spawn", boom)


# --- (a) spawn -----------------------------------------------------------------------------------------

def test_spawn_creates_exactly_one_server_child_per_label(tmp_path):
    t = FakeTransport()
    chat = Chat([act("spawn", role="researcher", goal="найти Х"), act("spawn", role="coder", goal="написать Y"),
                 act("finish", summary="ок", partial=True)])
    rep = run(tmp_path, chat, t)
    assert rep.stop_reason == "finish"
    assert [c[0] for c in t.spawn_calls] == ["root.1", "root.2"] and len(t.children) == 2
    obs = chat.calls[1][-1]["content"]
    assert "root.1" in obs and "task-1" in obs and "wait_children" in obs
    state = cp(tmp_path)["children"]
    assert state["kind"] == "server" and state["counter"] == 2 and state["queue"] == ["root.1", "root.2"]
    assert state["observed"]["root.2"] == {"child_id": "task-2", "role": "coder", "goal": "написать Y"}
    assert cp(tmp_path)["version"] == 3


def test_checkpoint_written_right_after_spawn(tmp_path):
    t = FakeTransport()
    seen = []

    # второй вызов модели падает -> model_error; чекпоинт уже содержит ребёнка (шаг 1 < checkpoint_every)
    def chat2(messages):
        seen.append(None)
        if len(seen) == 1:
            return ServerChatReply(act("spawn", role="coder", goal="g"), 1, 1)
        raise RuntimeError("обрыв")

    rep = run(tmp_path, chat2, t)
    assert rep.stop_reason == "model_error"
    assert cp(tmp_path)["children"]["observed"]["root.1"]["child_id"] == "task-1"


def test_server_root_rights_and_lead_still_forbidden(tmp_path):
    t = FakeTransport()
    chat = Chat([act("finish", summary="ок")])
    run(tmp_path, chat, t)
    system = chat.calls[0][0]["content"]
    assert "- spawn:" in system and "- wait_children" in system and "ролью coder" in system
    with pytest.raises(ServerRuntimeError, match="role_not_allowed"):
        run(tmp_path / "x", Chat([]), t, role="lead")
    chat = Chat([act("spawn", role="lead", goal="g"), act("spawn", role="нет", goal="g"), act("finish", summary="ок")])
    run(tmp_path / "y", chat, t)
    assert "неизвестная роль" in chat.calls[1][-1]["content"] and "неизвестная роль" in chat.calls[2][-1]["content"]
    assert t.spawn_calls == []


def test_without_transport_no_spawn_for_server_root(tmp_path):
    chat = Chat([act("spawn", role="coder", goal="g"), act("finish", summary="ок")])
    run(tmp_path, chat, None)
    assert "не разрешено" in chat.calls[1][-1]["content"]


def test_depth_and_children_limits_raise_tool_error():
    t = FakeTransport()
    deep = ServerChildren(t, Limits(max_depth=1), depth=1, parent_rights=frozenset({"spawn"}))
    with pytest.raises(ToolError, match="глубина"):
        deep.spawn("coder", "g")
    few = ServerChildren(t, Limits(max_children=1), depth=0, parent_rights=frozenset({"spawn"}))
    few.spawn("coder", "a")
    with pytest.raises(ToolError, match="не более 1"):
        few.spawn("coder", "b")
    with pytest.raises(ToolError, match="неизвестная роль"):
        few.spawn("lead", "g")
    assert len(t.children) == 1


def test_spawn_transport_failure_keeps_counter_for_retry():
    class Flaky(FakeTransport):
        fail = True

        def spawn(self, key, role, goal):
            if self.fail:
                self.fail = False
                raise ConnectionError("сеть")
            return super().spawn(key, role, goal)

    t = Flaky()
    sc = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    with pytest.raises(ToolError, match="не создал"):
        sc.spawn("coder", "g")
    assert "root.1" in sc.spawn("coder", "g") and sc.state()["counter"] == 1


# --- (b) crash between transport.spawn and checkpoint ---------------------------------------------------

def test_crash_after_server_spawn_before_checkpoint_resume_reuses_same_child(tmp_path):
    t = FakeTransport()
    chat = Chat([act("spawn", role="researcher", goal="найти Х"), RuntimeError("обрыв")])
    run(tmp_path, chat, t)
    assert len(t.children) == 1
    cpf = tmp_path / "sessions" / "s1" / "checkpoint.json"
    cpf.unlink()  # чекпоинт после spawn потерян: как будто падение произошло до записи
    # чекпоинт «до spawn»: шаг 0, детей нет
    first = json.loads(json.dumps({"version": 2, "role": "researcher", "goal": "цель", "step": 0, "protocol_errors": 0, "usd": 0.0,
                                   "elapsed_s": 0.0, "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "Задача: цель"}],
                                   "finished": False, "stop_reason": "", "children": {"schema_version": 1, "kind": "server", "counter": 0,
                                   "queue": [], "observed": {}, "consumed": [], "pending_attempts": {}, "waiting": []}}))
    cpf.write_text(json.dumps(first), encoding="utf-8")
    chat2 = Chat([act("spawn", role="researcher", goal="найти Х (переформулировано)"), act("finish", summary="ок", partial=True)])
    rep = run(tmp_path, chat2, t, resume=True)
    assert rep.stop_reason == "finish"
    assert len(t.children) == 1 and [c[0] for c in t.spawn_calls] == ["root.1", "root.1"]   # тот же ключ -> тот же ребёнок
    obs = chat2.calls[0][-1]["content"]
    assert "возобновлён" in obs
    spawned = chat2.calls[1][-1]["content"]
    assert "task-1" in spawned and "прежняя цель остаётся" in spawned     # цель записи сервера главнее новой
    assert cp(tmp_path)["children"]["observed"]["root.1"]["goal"] == "найти Х"


def test_resume_requires_checkpoint_and_bad_session_code(tmp_path):
    with pytest.raises(ServerRuntimeError, match="bad_session"):
        run(tmp_path, Chat([]), FakeTransport(), resume=True)


# --- (c) wait -> suspended -> resume --------------------------------------------------------------------

def start_waiting(tmp_path, t, extra=()):
    t.suspend_on_wait = True
    chat = Chat([act("spawn", role="researcher", goal="а"), act("spawn", role="coder", goal="б"), act("wait_children"), *extra])
    notifier = RecordingNotifier()
    rep = run(tmp_path, chat, t)
    return rep, chat


def test_wait_suspended_stops_run_without_notification_and_not_success(tmp_path, monkeypatch):
    from sqwidix import loop
    sent = RecordingNotifier()
    monkeypatch.setattr(loop, "NullNotifier", lambda: sent)
    t = FakeTransport()
    rep, chat = start_waiting(tmp_path, t)
    assert (rep.stop_reason, rep.partial) == ("waiting_children", True)
    assert sent.sent == [] and rep.stop_reason != "finish"
    saved = cp(tmp_path)
    assert saved["finished"] is False and saved["stop_reason"] == "waiting_children"
    assert saved["children"]["waiting"] == ["task-1", "task-2"] and len(chat.calls) == 3   # модель больше не вызывалась
    assert t.wait_calls == [("task-1", "task-2")]
    assert "waiting_children" not in loop.FATAL_REASONS


def test_resume_projects_terminal_children_once_and_persists_consumed(tmp_path):
    t = FakeTransport()
    start_waiting(tmp_path, t)
    t.finish("root.1", "completed", "нашёл Х")
    t.finish("root.2", "completed", "написал Y")
    chat = Chat([act("finish", summary="итог")])
    rep = run(tmp_path, chat, t, resume=True)
    assert rep.stop_reason == "finish" and not rep.partial
    msgs = chat.calls[0]
    obs = [m["content"] for m in msgs if m["role"] == "user" and "root.1 (researcher)" in m["content"] and "нашёл Х" in m["content"]]
    assert len(obs) == 1 and "root.2 (coder): написал Y" in obs[0] and obs[0].rstrip().endswith("итог детей: success")
    assert msgs[-1]["content"].startswith("итог детей") or "итог детей: success" in msgs[-1]["content"]
    state = cp(tmp_path)["children"]
    assert state["consumed"] == ["task-1:res-task-1-1", "task-2:res-task-2-1"]
    assert state["queue"] == [] and state["waiting"] == [] and state["pending_attempts"] == {}


def test_second_resume_does_not_project_twice(tmp_path):
    t = FakeTransport()
    start_waiting(tmp_path, t)
    t.finish("root.1")
    t.finish("root.2")
    chat = Chat([RuntimeError("обрыв после проекции")])
    rep = run(tmp_path, chat, t, resume=True)
    assert rep.stop_reason == "model_error"
    assert any("итог детей: success" in m["content"] for m in chat.calls[0])
    chat2 = Chat([act("finish", summary="ок")])
    run(tmp_path, chat2, t, resume=True)
    texts = [m["content"] for m in chat2.calls[0]]
    assert sum("итог детей" in x for x in texts) == 1       # из истории чекпоинта; повторного снятия итогов нет
    assert sum("root.1 (researcher)" in x and "готово" in x for x in texts) == 1


def test_resume_from_older_checkpoint_with_consumed_state_does_not_reproject():
    t = FakeTransport()
    sc = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    sc.spawn("coder", "а")
    t.suspend_on_wait = True
    t.finish("root.1")
    t.suspend_on_wait = False
    first = sc.wait_children()
    assert "итог детей: success" in first
    consumed_state = sc.state()
    # новый процесс, снимок уже содержит consumed; сервер всё ещё отдаёт тот же результат
    again = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    again.restore(consumed_state)
    assert again.wait_children() == "детей нет" and again.resume_wait() is None
    # устаревший снимок «ждали, но ещё не потребили» + результат уже потреблён в consumed
    stale = dict(consumed_state, queue=["root.1"], waiting=["task-1"], pending_attempts={"task-1": 1})
    third = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    third.restore(stale)
    text = third.resume_wait()
    assert text is not None and "итог детей" not in text and "root.1 (coder)" not in text   # итог не показан второй раз
    assert third.state()["queue"] == [] and third.resume_wait() is None


def test_resume_with_children_still_running_waits_again(tmp_path):
    t = FakeTransport()
    start_waiting(tmp_path, t)
    t.finish("root.1")                  # второй ещё работает
    chat = Chat([])
    rep = run(tmp_path, chat, t, resume=True)
    assert rep.stop_reason == "waiting_children" and chat.calls == []
    assert t.wait_calls[-1] == ("task-1", "task-2")
    assert cp(tmp_path)["children"]["waiting"] == ["task-1", "task-2"] and cp(tmp_path)["finished"] is False
    t.finish("root.2")
    chat2 = Chat([act("finish", summary="ок")])
    assert run(tmp_path, chat2, t, resume=True).stop_reason == "finish"


# --- (d) partial / failed aggregates -------------------------------------------------------------------

def make_sc(t, n=2):
    sc = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    for i in range(n):
        sc.spawn("coder", f"g{i}")
    return sc


def test_aggregate_lines_partial_failure_success():
    t = FakeTransport()
    sc = make_sc(t)
    t.finish("root.1", "partial", "часть", limitations=("нет сети",))
    t.finish("root.2", "completed", "всё")
    text = sc.wait_children()
    assert "root.1 (coder) [partial]: часть" in text and "нет сети" in text and "root.2 (coder): всё" in text
    assert text.splitlines()[-1] == "итог детей: partial"

    t2 = FakeTransport()
    sc2 = make_sc(t2)
    t2.finish("root.1", "failed", "упал")
    t2.finish("root.2", "cancelled", "отменён")
    text = sc2.wait_children()
    assert "[failed]" in text and "[cancelled]" in text and text.splitlines()[-1] == "итог детей: failure"

    t3 = FakeTransport()
    sc3 = make_sc(t3)
    t3.finish("root.1")
    t3.finish("root.2", "failed", "упал")
    assert sc3.wait_children().splitlines()[-1] == "итог детей: partial"
    t4 = FakeTransport()
    sc4 = make_sc(t4, 1)
    t4.finish("root.1", "partial", "п")
    assert sc4.wait_children().splitlines()[-1] == "итог детей: partial"


def test_merged_budget_cycle_counted_once_per_consumed_child_result():
    """Сторона L8-BUDGET-PRE (_budget.add_cycle) + сторона L10 (pending, а не несуществующий running)."""
    t = FakeTransport()
    budget = Budget()
    sc = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}), budget=budget)
    sc.spawn("coder", "а")
    assert sc.wait_children() == "результатов пока нет:\nroot.1 (coder): RUNNING"
    assert budget.cycles == 0
    t.finish("root.1")
    text = sc.wait_children()
    assert "итог детей: success" in text and budget.cycles == 1
    assert sc.wait_children() == "детей нет" and budget.cycles == 1  # повторное потребление цикла не добавляет


def test_legacy_terminal_outcome_without_status_is_projected_not_masked():
    """Master-side callers omit `status`: None must trust a confirmed terminal outcome (L10 merge fix)."""
    sc = ServerChildren(FakeTransport(), Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    sc.spawn("coder", "g")
    legacy = ChildOutcome("task-1", "root.1", "coder", True, "failed", "упал", (), "res-1", 1)
    assert legacy.status is None
    assert sc._status(legacy) == "FAILED"
    text = sc._project([legacy])
    assert "упал" in text and "[failed]" in text and "итог детей: failure" in text
    assert sc.state()["consumed"] == ["task-1:res-1"]


@pytest.mark.parametrize("status", ["RUNNING", "UNKNOWN", "CANCEL_REQUESTED"])
def test_wait_with_no_children_and_nonterminal_child_stays_queued(status):
    t = FakeTransport()
    sc = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    assert sc.wait_children() == "детей нет"
    sc.spawn("coder", "g")
    t.children["root.1"]["status"] = status
    text = sc.wait_children()               # транспорт не приостановил и ребёнок не терминален
    assert text == f"результатов пока нет:\nroot.1 (coder): {status}"
    assert sc.state()["queue"] == ["root.1"] and sc.state()["consumed"] == []


@pytest.mark.parametrize("status", ["UNKNOWN", "CANCEL_REQUESTED", "FAILED", "future-status"])
def test_resume_does_not_consume_contradictory_terminal_outcome(status):
    t = FakeTransport()
    t.suspend_on_wait = True
    sc = make_sc(t, 1)
    with pytest.raises(WaitSuspended):
        sc.wait_children()

    t.finish("root.1", summary="неподтверждённый успех")
    t.children["root.1"]["status"] = status
    assert sc.resume_wait() == "результатов пока нет:\nroot.1 (coder): UNKNOWN"
    assert len(t.wait_calls) == 2
    assert sc.state()["queue"] == ["root.1"] and sc.state()["consumed"] == []

    t.finish("root.1", summary="подтверждённый итог")
    assert "итог детей: success" in sc.resume_wait()
    assert sc.state()["consumed"] == ["task-1:res-task-1-1"]


# --- (e) late result of an old attempt -------------------------------------------------------------------

def test_late_result_of_old_attempt_is_not_mixed_into_current_wait():
    t = FakeTransport()
    sc = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    sc.spawn("coder", "g")
    t.finish("root.1", "failed", "попытка 1", result_id="r1", attempt=1)
    t.suspend_on_wait = False
    assert "попытка 1" in sc.wait_children()
    assert sc.state()["consumed"] == ["task-1:r1"]
    # сервер перезапустил ребёнка (попытка 2); в очереди его уже нет — старый result r1 повторно не проецируется
    t.finish("root.1", "failed", "попытка 1", result_id="r1", attempt=1)
    assert sc.wait_children() == "детей нет"
    # новый spawn того же ребёнка недоступен; проверяем попытки внутри одного ожидания:
    t2 = FakeTransport()
    sc2 = ServerChildren(t2, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    sc2.spawn("coder", "g")
    t2.children["root.1"]["attempt"] = 2
    assert sc2.wait_children() == "результатов пока нет:\nroot.1 (coder): RUNNING"
    assert sc2.state()["pending_attempts"] == {"task-1": 2}
    t2.finish("root.1", "failed", "СТАРАЯ", result_id="r-old", attempt=1)   # опоздавший результат попытки 1
    text = sc2.wait_children()
    assert text == "результатов пока нет:\nroot.1 (coder): UNKNOWN"
    assert sc2.state()["consumed"] == [] and sc2.state()["queue"] == ["root.1"]
    t2.finish("root.1", "completed", "новая", result_id="r-new", attempt=2)
    text = sc2.wait_children()
    assert "новая" in text and "СТАРАЯ" not in text and sc2.state()["consumed"] == ["task-1:r-new"]
    t2.finish("root.1", "failed", "СТАРАЯ", result_id="r-old", attempt=1)   # опоздал после потребления
    assert sc2.wait_children() == "детей нет"


def test_resume_wait_with_stale_attempt_waits_instead_of_projecting():
    t = FakeTransport()
    t.suspend_on_wait = True
    sc = make_sc(t, 1)
    with pytest.raises(WaitSuspended):
        sc.wait_children()
    sc._pending["task-1"] = 3
    t.finish("root.1", "failed", "СТАРАЯ", result_id="r-old", attempt=2)
    text = sc.resume_wait()                 # старая попытка не проецируется: ребёнок остаётся в очереди
    assert text == "результатов пока нет:\nroot.1 (coder): UNKNOWN"
    assert sc.state()["consumed"] == [] and sc.state()["queue"] == ["root.1"]


# --- (f) v1 checkpoint ---------------------------------------------------------------------------------

def test_v1_checkpoint_without_children_still_resumes(tmp_path):
    t = FakeTransport()
    sdir = tmp_path / "sessions" / "s1"
    sdir.mkdir(parents=True)
    v1 = {"version": 1, "role": "coder", "goal": "цель", "step": 1, "protocol_errors": 0, "usd": 0.0, "elapsed_s": 1.0,
          "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "Задача: цель"},
                       {"role": "assistant", "content": act("read", path="a")}, {"role": "user", "content": "нет файла"}],
          "jev": None, "jev_metrics": {}, "recent": [], "finished": False, "stop_reason": "model_error"}
    (sdir / "checkpoint.json").write_text(json.dumps(v1), encoding="utf-8")
    chat = Chat([act("spawn", role="coder", goal="г"), act("finish", summary="ок", partial=True)])
    rep = run(tmp_path, chat, t, resume=True)
    assert rep.stop_reason == "finish" and len(t.children) == 1 and cp(tmp_path)["version"] == 3
    # v3 checkpoints are accepted on resume; unknown v9 checkpoints are rejected
    (sdir / "checkpoint.json").write_text(json.dumps({**v1, "version": 3}), encoding="utf-8")
    chat_v3 = Chat([act("finish", summary="v3 ok")])
    assert run(tmp_path, chat_v3, t, resume=True).stop_reason == "finish"
    (sdir / "checkpoint.json").write_text(json.dumps({**v1, "version": 9}), encoding="utf-8")
    with pytest.raises(ServerRuntimeError, match="bad_session"):
        run(tmp_path, Chat([]), t, resume=True)


def test_local_resume_task_unchanged_for_v1(cfg):
    from sqwidix.session import Session
    s = Session(Path(cfg.session.dir), "old").create()
    s.checkpoint_path.write_text(json.dumps({"version": 1, "role": "lead", "goal": "т", "step": 0, "protocol_errors": 0,
                                             "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "Задача: т"}],
                                             "finished": False}), encoding="utf-8")
    deps, _ = make_deps(FakeModel([act("finish", summary="ок")]), FakeBridge())
    assert resume_task(cfg, deps, "old").stop_reason == "finish"
    s.checkpoint_path.write_text(json.dumps({"version": 9}), encoding="utf-8")
    with pytest.raises(SessionError, match="неизвестной версии"):
        s.read_checkpoint()


def test_loop_level_waiting_children_is_not_fatal_not_success_and_exit_code_1(cfg):
    from sqwidix.loop import FATAL_REASONS, Deps, run_task
    t = FakeTransport()
    t.suspend_on_wait = True
    notifier = RecordingNotifier()
    model = FakeModel([act("spawn", role="coder", goal="г"), act("wait_children")])
    deps, _ = make_deps(model, FakeBridge(), notifier)
    deps.children = t
    deps.children_factory = ServerChildren  # S136-02: стратегия передаётся инъекцией, не импортом ядра
    assert isinstance(deps, Deps)
    rep = run_task(cfg, deps, "т", "s1", role="coder")
    assert (rep.stop_reason, rep.partial, rep.exit_code) == ("waiting_children", True, 1)
    assert notifier.sent == [] and "waiting_children" not in FATAL_REASONS
    saved = json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))
    assert saved["finished"] is False and saved["stop_reason"] == "waiting_children"


# --- (g) ChildManager roundtrip -------------------------------------------------------------------------

def test_child_manager_state_restore_roundtrip_and_foreign_ignored():
    orig_spawn = children_mod.ChildManager.spawn
    mgr = ChildManager(lambda *a: None, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    # no_local_runner подменил spawn: настоящий вызов недоступен, поэтому проверяем restore/state напрямую.
    before = mgr.state()
    legacy_full = {"schema_version": 1, "kind": "local", "counter": 2,
                   "queue": [["root.1", "coder", "а"], ["root.2", "researcher", "б"]]}
    with pytest.raises(ChildStateError, match="child_snapshot_legacy_unsupported"):
        mgr.restore(legacy_full)
    assert mgr.state() == before
    # Trivial legacy snapshots without queued work stay compatible and keep counters monotonic.
    mgr.restore({"schema_version": 1, "kind": "local", "counter": 5, "queue": []})
    assert mgr.state()["counter"] == 5 and mgr._pending == []
    after_empty = mgr.state()
    mgr.restore(None)  # no recorded children stays a no-op
    assert mgr.state() == after_empty
    for foreign in ({}, {"kind": "server", "schema_version": 1}, {"kind": "local", "schema_version": 7}, "x",
                    {"kind": "local", "schema_version": 1, "counter": "a", "queue": []},
                    {"kind": "local", "schema_version": 1, "counter": 1, "queue": [["a", "b"]]},
                    {"kind": "local", "schema_version": 2, "counter": 0, "queue": [], "pending": {}}):
        with pytest.raises(ChildStateError):
            mgr.restore(foreign)
        assert mgr.state() == after_empty
    assert orig_spawn is not None


def test_child_manager_real_spawn_state(monkeypatch):
    monkeypatch.undo()
    mgr = ChildManager(lambda *a: None, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    mgr.spawn("coder", "а")
    st = mgr.state()
    assert st == {
        "schema_version": 2,
        "kind": "local",
        "owner_session_id": None,
        "owner_agent_id": "root",
        "counter": 1,
        "spawn_attempts": 1,
        "queue": [["root.1", "coder", "а"]],
        "pending": {
            "root.1": {
                "role": "coder",
                "goal": "а",
                "task_id": None,
                "attempt": None,
                "model": None,
                "target": "local",
                "worktree": False,
                "isolation": "shared",
                "strict_worktree": False,
                "isolation_note": None,
                "brief": None,
                "parent_conversation_id": None,
                "effective_tools": ["finish", "jev_ask"],
                "limits": None,
                "background": False,
                "recipe_sha256": None,
                "resume_state_sha256": None,
            }
        },
        "child_limits": {},
    }
    other = ChildManager(lambda *a: None, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    other.restore(st)
    assert other.state() == st


def test_server_children_restore_ignores_foreign():
    t = FakeTransport()
    sc = make_sc(t, 1)
    before = sc.state()
    for foreign in (None, {}, {"kind": "local", "schema_version": 1, "counter": 5, "queue": []},
                    {**before, "schema_version": 2}, {**before, "queue": ["нет-такого"]}, {**before, "consumed": [1]}):
        sc.restore(foreign)
        assert sc.state() == before
    other = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    other.restore(before)
    assert other.state() == before


# --- (h) слияние результатов ------------------------------------------------------------------------------

def ent(path, data=b"x", mode=0o644):
    import hashlib
    from sqwidix.workspace_manifest import make_entry
    return make_entry(path, len(data), hashlib.sha256(data).hexdigest(), mode)


def test_merge_disjoint_is_order_independent():
    a = PartResult("root.1", (ent("a.txt", b"1"), ent("d/b.txt", b"2")), ())
    b = PartResult("root.2", (ent("c.txt", b"3"),), ("old.txt",))
    m1, m2 = merge_results([], [a, b]), merge_results([], [b, a])
    assert m1 == m2 and m1.digest == m2.digest and len(m1.digest) == 64
    assert [e.path for e in m1.entries] == ["a.txt", "c.txt", "d/b.txt"]
    assert [(e.path, e.source) for e in m1.entries] == [("a.txt", "root.1"), ("c.txt", "root.2"), ("d/b.txt", "root.1")]
    assert m1.deleted == ("old.txt",) and m1.conflicts == ()
    assert merge_results([], [a]).digest != m1.digest


def test_merge_same_path_same_content_taken_once_and_both_delete():
    a = PartResult("root.1", (ent("s.txt", b"same"),), ("gone.txt",))
    b = PartResult("root.2", (ent("s.txt", b"same"),), ("gone.txt",))
    m = merge_results([], [b, a])
    assert [(e.path, e.source) for e in m.entries] == [("s.txt", "root.1")] and m.deleted == ("gone.txt",) and not m.conflicts
    assert m == merge_results([], [a, b])


def test_merge_same_content_different_mode_is_conflict():
    m = merge_results([], [PartResult("a", (ent("x", b"1", 0o644),)), PartResult("b", (ent("x", b"1", 0o755),))])
    assert [c.kind for c in m.conflicts] == ["both_modified"] and not m.entries


def test_merge_both_modified_and_delete_vs_edit_conflicts():
    a = PartResult("root.1", (ent("f.txt", b"A"), ent("g.txt", b"G"), ent("ok.txt", b"ok")), ())
    b = PartResult("root.2", (ent("f.txt", b"B"),), ("g.txt",))
    m = merge_results([ent("f.txt", b"0"), ent("g.txt", b"0")], [a, b])
    assert [e.path for e in m.entries] == ["ok.txt"] and m.deleted == ()
    kinds = {c.path: c for c in m.conflicts}
    assert list(kinds) == ["f.txt", "g.txt"]
    assert kinds["f.txt"].kind == "both_modified" and [(s.source, s.action) for s in kinds["f.txt"].sides] == [("root.1", "edit"), ("root.2", "edit")]
    assert kinds["g.txt"].kind == "delete_vs_edit"
    assert [(s.source, s.action, s.sha256 is None) for s in kinds["g.txt"].sides] == [("root.1", "edit", False), ("root.2", "delete", True)]
    assert isinstance(m.conflicts[0], MergeConflict) and m == merge_results([ent("f.txt", b"0")], [b, a])


def test_merge_rejects_bad_input():
    with pytest.raises(ValueError, match="duplicate_part_label"):
        merge_results([], [PartResult("a", ()), PartResult("a", ())])
    with pytest.raises(ValueError, match="path_edited_and_deleted"):
        merge_results([], [PartResult("a", (ent("x"),), ("x",))])
    with pytest.raises(ValueError, match="merged_paths_invalid"):   # файл a у одного и каталог a/ у другого
        merge_results([], [PartResult("a", (ent("a"),)), PartResult("b", (ent("a/b"),))])
    from sqwidix.workspace_manifest import ManifestError
    with pytest.raises(ManifestError):
        merge_results([], [PartResult("a", (), ("../x",))])


def put(root: Path, rel: str, data: bytes, mode: int = 0o644) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, mode)


def two_workdirs(tmp_path):
    inp = tmp_path / "input"
    for rel, data in (("keep.txt", b"keep"), ("both.txt", b"base"), ("del.txt", b"x"), ("edit.txt", b"e0"), ("sub/z.txt", b"z")):
        put(inp, rel, data)
    base = tree_manifest(inp)
    parts, roots = [], {}
    for label in ("root.1", "root.2"):
        wd = tmp_path / f"wd-{label}"
        copy_tree(inp, wd)
        if label == "root.1":
            put(wd, "new1.sh", b"#!/bin/sh\n", 0o755)
            put(wd, "both.txt", b"from-1")
            put(wd, "edit.txt", b"e1")
            os.remove(wd / "del.txt")
        else:
            put(wd, "new2.txt", "привет".encode())
            put(wd, "both.txt", b"from-2")
            put(wd, "sub/z.txt", b"z2")
            os.remove(wd / "del.txt")
        res_dir = tmp_path / f"res-{label}"
        rs = compute_result(base, wd, res_dir)
        parts.append(PartResult(label, rs.files, rs.deleted))
        roots[label] = res_dir
    return base, parts, roots


def test_materialize_merge_with_two_real_workdirs(tmp_path):
    base, parts, roots = two_workdirs(tmp_path)
    merge = merge_results(base, parts)
    assert [c.path for c in merge.conflicts] == ["both.txt"] and merge.deleted == ("del.txt",)
    assert {e.path: e.source for e in merge.entries} == {"edit.txt": "root.1", "new1.sh": "root.1", "new2.txt": "root.2", "sub/z.txt": "root.2"}
    out, conflicts = tmp_path / "merged", tmp_path / "conflicts"
    materialize_merge(merge, roots, out, conflicts)
    assert sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()) == ["edit.txt", "new1.sh", "new2.txt", "sub/z.txt"]
    assert (out / "new2.txt").read_text(encoding="utf-8") == "привет" and (out / "edit.txt").read_bytes() == b"e1"
    assert os.stat(out / "new1.sh").st_mode & 0o777 == 0o755
    assert (conflicts / "root.1" / "both.txt").read_bytes() == b"from-1"
    assert (conflicts / "root.2" / "both.txt").read_bytes() == b"from-2"
    assert not (out / "both.txt").exists()
    # то, что материализовано, совпадает с манифестом слияния
    got = {e.path: (e.sha256, e.size, e.mode) for e in tree_manifest(out)}
    assert got == {e.path: (e.sha256, e.size, e.mode) for e in merge.entries}
    with pytest.raises(ServerRuntimeError, match="destination_exists"):
        materialize_merge(merge, roots, out, tmp_path / "c2")


def test_materialize_delete_vs_edit_writes_only_edit_side(tmp_path):
    base, parts, roots = two_workdirs(tmp_path)
    a = PartResult("root.1", parts[0].files, parts[0].deleted)
    b = PartResult("root.2", (), ("edit.txt",))
    merge = merge_results(base, [a, b])
    assert [c.kind for c in merge.conflicts if c.path == "edit.txt"] == ["delete_vs_edit"]
    materialize_merge(merge, roots, tmp_path / "m", tmp_path / "c")
    assert (tmp_path / "c" / "root.1" / "edit.txt").read_bytes() == b"e1"
    assert not (tmp_path / "c" / "root.2").exists()


def test_materialize_detects_changed_source_and_cleans_up(tmp_path):
    base, parts, roots = two_workdirs(tmp_path)
    merge = merge_results(base, parts)
    (roots["root.2"] / "new2.txt").write_bytes(b"subst")   # тот же размер нельзя гарантировать: хэш всё равно не сойдётся
    with pytest.raises(ServerRuntimeError, match="changed_during_copy"):
        materialize_merge(merge, roots, tmp_path / "m", tmp_path / "c")
    assert not (tmp_path / "m").exists() and not (tmp_path / "c").exists()
    with pytest.raises(ServerRuntimeError, match="unknown_source"):
        materialize_merge(merge, {"root.1": roots["root.1"]}, tmp_path / "m2", tmp_path / "c2")


# --- (i) root + 2 children -----------------------------------------------------------------------------------

def test_root_with_two_children_end_to_end_and_merge(tmp_path):
    base, parts, roots = two_workdirs(tmp_path)
    t = FakeTransport()
    t.suspend_on_wait = True
    chat = Chat([act("spawn", role="coder", goal="часть 1"), act("spawn", role="coder", goal="часть 2"), act("wait_children")])
    rep = run(tmp_path, chat, t)
    assert rep.stop_reason == "waiting_children" and sorted(c[0] for c in t.spawn_calls) == ["root.1", "root.2"]
    t.finish("root.1", "completed", "правки 1")
    t.finish("root.2", "partial", "правки 2", limitations=("не всё",))
    chat2 = Chat([act("finish", summary="слито", partial=True)])
    rep2 = run(tmp_path, chat2, t, resume=True)
    assert rep2.stop_reason == "finish"
    obs = chat2.calls[0][-1]["content"]
    assert "root.1 (coder): правки 1" in obs and "root.2 (coder) [partial]: правки 2" in obs and obs.splitlines()[-1] == "итог детей: partial"
    labels = [o.key for o in t.collect(["task-1", "task-2"])]
    assert labels == ["root.1", "root.2"]
    merge = merge_results(base, parts)
    assert merge.digest == merge_results(base, list(reversed(parts))).digest and len(merge.conflicts) == 1
    assert len(t.children) == 2 and cp(tmp_path)["children"]["consumed"] == ["task-1:res-task-1-1", "task-2:res-task-2-1"]
