"""Кооперативная отмена главного цикла и локальных детей (этап 5, гейт G5).

Отмена — не убийство потоков: `should_stop` опрашивается циклом, дети делят тот же хук. Родитель,
зависший в `wait_children`, возвращает отчёт ТОЛЬКО после фактического выхода потоков детей —
«остановлено» не может появиться раньше, чем исполнители действительно вышли. Чекпоинт остановки
не завершён: сессию можно возобновить (resume), а не переигрывать заново (replay).
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from conftest import FakeBridge, FakeModel, RecordingNotifier, act, make_deps
from sqwidix.loop import run_task
from sqwidix.tools import LocalPort


def _root_script(child_call):
    def script(messages):
        if "ролью researcher" in messages[0]["content"]:
            return child_call(messages)
        last = messages[-1]["content"]
        if last.startswith("Задача:"):
            return act("spawn", role="researcher", goal="найти Х")
        if "создан" in last:
            return act("wait_children")
        return act("finish", summary="вызов после остановки недопустим")

    return script


def _checkpoint(cfg) -> dict:
    return json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))


def test_stop_during_child_model_call_waits_for_actual_child_exit(cfg):
    (Path(cfg.workspace.root)).mkdir(parents=True)
    (Path(cfg.workspace.root) / "a.txt").write_text("данные")
    stop = threading.Event()
    child_threads: list[threading.Thread] = []
    child_calls: list[int] = []

    def child_call(messages):
        child_threads.append(threading.current_thread())
        child_calls.append(1)
        stop.set()  # остановка приходит, пока ребёнок внутри вызова модели, а родитель — в join
        return act("read", path="a.txt")  # не finish: следующий ход ребёнок уже не начинает

    model = FakeModel(_root_script(child_call))
    notifier = RecordingNotifier()
    deps, _ = make_deps(model, FakeBridge(), notifier, should_stop=stop.is_set)
    report = run_task(cfg, deps, "t", "s1")
    assert (report.stop_reason, report.partial, report.exit_code) == ("stopped", True, 1)
    assert child_threads and all(not t.is_alive() for t in child_threads)  # фактический выход, не логическая отмена
    assert len(child_calls) == 1  # после остановки модель ребёнка больше не вызывалась
    root_calls = [c for c in model.calls if "ролью lead" in c[0]["content"]]
    assert len(root_calls) == 2  # spawn и wait_children; хода после остановки не было
    assert notifier.sent == []  # остановка не фатальна: владельцу не пишем
    cp = _checkpoint(cfg)
    assert cp["finished"] is False and cp["stop_reason"] == "stopped"  # resume возможен, replay не нужен


def test_stop_during_child_tool_call_does_not_report_stop_before_thread_returns(cfg, monkeypatch):
    stop, tool_entered, release, returned = threading.Event(), threading.Event(), threading.Event(), threading.Event()
    child_threads: list[threading.Thread] = []
    child_calls: list[int] = []
    early_return: list[bool] = []
    original_read = LocalPort.read

    def slow_read(self, path, offset=0, limit=None):
        if path != "slow.txt":
            return original_read(self, path, offset=offset, limit=limit)
        tool_entered.set()
        assert release.wait(5)  # инструмент ещё работает: отмена кооперативная, поток не убивается
        return "поздний ответ инструмента"

    monkeypatch.setattr(LocalPort, "read", slow_read)

    def child_call(messages):
        child_threads.append(threading.current_thread())
        child_calls.append(1)
        return act("read", path="slow.txt")

    def watcher():
        assert tool_entered.wait(5)
        stop.set()
        time.sleep(0.1)  # даём багу «раннего возврата» проявиться
        early_return.append(returned.is_set())
        release.set()

    thread = threading.Thread(target=watcher, daemon=True)
    thread.start()
    try:
        model = FakeModel(_root_script(child_call))
        deps, _ = make_deps(model, FakeBridge(), should_stop=stop.is_set)
        report = run_task(cfg, deps, "t", "s1")
        returned.set()
    finally:
        release.set()
        thread.join(5)
    assert early_return == [False]  # пока инструмент ребёнка работал, отчёт об остановке не выдавался
    assert (report.stop_reason, report.partial) == ("stopped", True)
    assert child_threads and all(not t.is_alive() for t in child_threads)
    assert len(child_calls) == 1  # поздний ответ инструмента дошёл до ребёнка, но нового вызова модели не было
    transcript = (Path(cfg.session.dir) / "s1" / "transcript.jsonl").read_text(encoding="utf-8")
    assert "поздний ответ инструмента" in transcript  # инструмент доработал до конца, поток не был убит
    assert _checkpoint(cfg)["finished"] is False