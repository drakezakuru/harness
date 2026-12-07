"""G5: UI не сообщает остановку раньше выхода исполнителей; reconnect не теряет события; resume != replay.

Дополняет test_cooperative_cancel.py (фактический выход локальных детей) и test_server_control_recovery.py
(steer apply-ACK после чекпоинта). Здесь — клиентское наблюдение журнала `client_session.follow`: логическое
и физическое состояние раздельны, курсор персистентен, повтор чтения не дублирует и не теряет события,
таймаут ожидания quiescence не выдумывает подтверждённую остановку; остановленный чекпоинт возобновляется
в той же сессии, а новая сессия — отдельный replay со своей нумерацией.
"""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path

import pytest
from conftest import (
    FakeBridge,
    FakeModel,
    RecordingNotifier,
    act,
    make_config,
    make_deps,
)
from sqwidix.children import ChildManager
from sqwidix.client_session import (
    EXIT_PARTIAL,
    RunOptions,
    Sink,
    StateStore,
    follow,
    watch_and_finish,
)
from sqwidix.loop import SteerItem, resume_task, run_task
from sqwidix.owner_client import OwnerClientError

TASK = "00000000-0000-0000-0000-000000000201"
RUN = "00000000-0000-0000-0000-000000000202"
S1 = "00000000-0000-0000-0000-0000000000b1"


def ev(n, kind="step_done", summary=None):
    return {"cursor": str(n), "event_id": f"e{n}", "task_id": TASK, "run_id": RUN, "source": "runtime",
            "source_seq": n, "seq": n, "kind": kind, "summary": summary or f"root шаг {n}: write ok",
            "at": "2026-11-22T00:00:00+00:00"}


def page(items, nxt, logical, physical, has_more=False):
    return {"items": items, "next_cursor": str(nxt), "last_cursor": str(nxt), "low_watermark": "0",
            "has_more": has_more, "logical": {"state": logical, "revision": "3"}, "physical": {"state": physical}}


class JournalClient:
    """Сценарий страниц журнала: элемент — страница или исключение, которое бросает чтение."""

    def __init__(self, script):
        self.script, self.cursors = list(script), []

    def events(self, task_id, *, limit=200, cursor=None):
        assert task_id == TASK
        self.cursors.append(cursor)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class StuckClient:
    """Задача логически отменена, но физическое состояние навсегда `stopping`: исполнитель ещё не вышел."""

    def __init__(self):
        self.calls = 0

    def events(self, task_id, *, limit=200, cursor=None):
        self.calls += 1
        items = [ev(1, "agent_report", "root: stopped: остановлено внешним запросом")] if self.calls == 1 else []
        return page(items, 1, "cancelled", "stopping")

    def task_result(self, task_id):
        return None

    def get_task(self, task_id):
        return {"revision": "3", "result_outcome": None, "holds": []}


def _store(tmp_path):
    return StateStore(make_config(tmp_path))


def _emitted(emit):
    return [obj.get("item", {}).get("id") or obj.get("type") for obj in emit]


# ---- follow: физическое состояние отдельно от логического ---------------------------------------------------------


def test_follow_waits_for_physical_quiescence_after_logical_cancel(tmp_path):
    client = JournalClient([
        page([ev(1)], 1, "running", "running"),
        page([ev(2, "agent_report", "root: stopped: остановлено внешним запросом")], 2, "cancelled", "stopping"),
        page([], 2, "cancelled", "stopping"),
        page([], 2, "cancelled", "quiescent"),
    ])
    emitted: list[dict] = []
    store = _store(tmp_path)
    result = follow(client, TASK, emitted.append, store, sleep=lambda _s: None)
    assert (result.logical, result.physical) == ("cancelled", "quiescent")
    assert client.cursors == [None, "1", "2", "2"]  # после логической отмены чтение продолжилось до выхода
    assert _emitted(emitted) == ["item_1", "item_1", "item_2"]  # ничего не потеряно и не продублировано
    assert result.run_ids == [RUN]
    assert store.load(TASK)["cursor"] == "2"


def test_follow_settle_timeout_reports_unconfirmed_stop_not_quiescence(tmp_path):
    client = StuckClient()
    out, err = io.StringIO(), io.StringIO()
    sink = Sink(True, out, err)
    code = watch_and_finish(make_config(tmp_path), client, TASK, RunOptions(poll=0.01, settle=0.05), sink,
                            store=_store(tmp_path), key_resolver=None, known_hosts_lines=None, runner=None)
    assert code == EXIT_PARTIAL and client.calls >= 2  # не вернулся на первой же терминальной странице
    assert "остановка не подтверждена" in err.getvalue() and "stopping" in err.getvalue()
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    assert any(e.get("type") == "turn.failed" for e in events)
    assert not any("quiescent" in json.dumps(e, ensure_ascii=False) for e in events)  # выход не выдуман
    assert "quiescent" not in err.getvalue()


def test_follow_reconnect_retries_read_without_losing_or_duplicating_events(tmp_path):
    client = JournalClient([
        page([ev(1)], 1, "running", "running"),
        OwnerClientError(status=None, code="network_error", retryable=True),
        page([ev(2, "agent_report", "root: finish: готово")], 2, "done", "quiescent"),
    ])
    emitted: list[dict] = []
    store = _store(tmp_path)
    result = follow(client, TASK, emitted.append, store, sleep=lambda _s: None)
    assert client.cursors == [None, "1", "1"]  # повтор чтения — с того же курсора, не с начала и не мимо
    assert _emitted(emitted) == ["item_1", "item_1", "item_2"]
    assert (result.logical, result.physical) == ("done", "quiescent")
    assert store.load(TASK)["cursor"] == "2"


def test_follow_cursor_expired_is_raised_and_cursor_not_reset(tmp_path):
    client = JournalClient([
        page([ev(1)], 1, "running", "running"),
        OwnerClientError(status=410, code="cursor_expired"),
    ])
    store = _store(tmp_path)
    with pytest.raises(OwnerClientError) as caught:
        follow(client, TASK, lambda _obj: None, store, sleep=lambda _s: None)
    assert caught.value.code == "cursor_expired"
    assert store.load(TASK)["cursor"] == "1"  # молчаливого сброса нет: решение за владельцем


# ---- кооперативная отмена до запуска детей и resume той же сессии --------------------------------------------------


def _root_script(messages):
    assert "ролью researcher" not in messages[0]["content"], "ребёнок не должен вызывать модель после остановки"
    last = messages[-1]["content"]
    if last.startswith("Задача:"):
        return act("spawn", role="researcher", goal="найти Х")
    if "создан" in last:
        return act("wait_children")
    return act("finish", summary="ход после остановки недопустим")


def test_stop_before_children_start_keeps_model_untouched_and_checkpoint_resumable(cfg, monkeypatch):
    stop = threading.Event()
    original = ChildManager.wait_children

    def wait_and_stop(self):
        stop.set()  # остановка приходит, пока родитель внутри wait_children, а дети ещё не запущены
        return original(self)

    monkeypatch.setattr(ChildManager, "wait_children", wait_and_stop)
    model = FakeModel(_root_script)
    notifier = RecordingNotifier()
    deps, _ = make_deps(model, FakeBridge(), notifier, should_stop=stop.is_set)
    report = run_task(cfg, deps, "t", "s1")
    assert (report.stop_reason, report.partial, report.exit_code) == ("stopped", True, 1)
    assert len(model.calls) == 2  # только spawn и wait_children корня; дети модель не вызывали
    assert notifier.sent == []
    cp = json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))
    assert cp["finished"] is False and cp["stop_reason"] == "stopped"
    assert cp["children"]["queue"] == []  # очередь потреблена wait_children, повторных детей при resume не будет


def test_resume_after_stop_continues_same_session_not_replay(cfg, monkeypatch):
    stop = threading.Event()
    original = ChildManager.wait_children
    monkeypatch.setattr(ChildManager, "wait_children", lambda self: (stop.set(), original(self))[1])
    deps, _ = make_deps(FakeModel(_root_script), FakeBridge(), RecordingNotifier(), should_stop=stop.is_set)
    assert run_task(cfg, deps, "t", "s1").stop_reason == "stopped"

    model2 = FakeModel([act("finish", summary="дошли до конца")])
    report2 = resume_task(cfg, make_deps(model2, FakeBridge(), RecordingNotifier())[0], "s1")
    assert (report2.stop_reason, report2.steps) == ("finish", 3)  # нумерация продолжается, а не начинается заново
    assert len(model2.calls) == 1  # resume не переспавнил детей и не переиграл задачу
    journal = (Path(cfg.session.dir) / "s1" / "session.jsonl").read_text(encoding="utf-8").splitlines()
    kinds = [json.loads(line).get("kind") for line in journal]
    assert kinds.count("start") == 1 and kinds.count("resume") == 1  # одна сессия: возобновление, не replay
    cp = json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))
    assert cp["finished"] is True and cp["stop_reason"] == "finish"


def test_new_session_is_a_separate_replay_and_leaves_stopped_checkpoint_alone(cfg, monkeypatch):
    stop = threading.Event()
    original = ChildManager.wait_children
    monkeypatch.setattr(ChildManager, "wait_children", lambda self: (stop.set(), original(self))[1])
    deps, _ = make_deps(FakeModel(_root_script), FakeBridge(), RecordingNotifier(), should_stop=stop.is_set)
    run_task(cfg, deps, "t", "s1")

    report = run_task(cfg, make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())[0], "новая задача", "s2")
    assert (report.stop_reason, report.steps) == ("finish", 1)  # новая сессия — своя нумерация с первого шага
    s1 = json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))
    s2 = json.loads((Path(cfg.session.dir) / "s2" / "checkpoint.json").read_text(encoding="utf-8"))
    assert s1["finished"] is False and s1["stop_reason"] == "stopped"  # прерванная сессия осталась возобновляемой
    assert s2["goal"] == "новая задача" and s2["finished"] is True
    kinds = [json.loads(line).get("kind") for line in
             (Path(cfg.session.dir) / "s2" / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert kinds.count("start") == 1 and "resume" not in kinds


# ---- применение указания видно в журнале шагов со стабильным seq ---------------------------------------------------


class _Steer:
    def __init__(self, items):
        self.items, self.acked = list(items), []

    def fetch(self):
        return tuple(i for i in self.items if i.override_id not in self.acked)

    def applied(self, ids):
        self.acked.extend(i for i in ids if i not in self.acked)


def test_steer_application_is_projected_as_journal_event_with_stable_seq(cfg):
    steer = _Steer([SteerItem(S1, "steer", "делай X")])
    observed: list[tuple[int, str, str]] = []
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge(), steer=steer, observer=lambda *a: observed.append(a))
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "finish" and steer.acked == [S1]
    seqs = [s for s, _, _ in observed]
    assert seqs == list(range(1, len(seqs) + 1))
    assert "steer_in_context" in [k for _, k, _ in observed]  # применение видно наблюдателю (проекция в общий журнал)
    cp = json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))
    assert cp["applied_steers"] == [S1] and cp["unacked_steers"] == []
    records = [json.loads(line) for line in
               (Path(cfg.session.dir) / "s1" / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r.get("kind") == "steer_in_context" for r in records)