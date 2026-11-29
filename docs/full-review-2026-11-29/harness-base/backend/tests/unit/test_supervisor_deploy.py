"""Тесты третьего сторожа deploy/supervisor.py (файл переименован, чтобы не конфликтовать с test_supervisor.py) (2026-10-17, агент V).

Механика без LLM; внешний мир (файлы, процессы, systemctl) — моки:
- файлы — tmp_path (пульсы, status.json overseer'а, логи, metrics.json, state);
- процессы/systemctl/git — FakeRunner с маршрутами по подстрокам команды;
- время и сон — подставные clock/sleep.

Модуль грузится по пути (deploy/ — не пакет), прод-файлы не трогаются.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]  # файл в tests/unit/ — на уровень глубже
SPEC = importlib.util.spec_from_file_location("roy_supervisor", ROOT / "deploy" / "supervisor.py")
sup = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = sup  # dataclass на py3.14 смотрит модуль в sys.modules
SPEC.loader.exec_module(sup)

NOW = 1_760_000_000.0  # фиксированное «сейчас»; mtime файлов подгоняем под него


class FakeRunner:
    """Ответы внешних команд по подстрокам argv; записывает все вызовы."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._routes: list[tuple[tuple[str, ...], list[tuple[int, str]], tuple[int, str]]] = []

    def add(self, *needles: str, replies: list[tuple[int, str]] = (),
            default: tuple[int, str] = (0, "")) -> FakeRunner:
        self._routes.append((needles, list(replies), default))
        return self

    def __call__(self, argv: list[str]) -> tuple[int, str]:
        self.calls.append(list(argv))
        line = " ".join(argv)
        for needles, replies, default in self._routes:
            if all(n in line for n in needles):
                return replies.pop(0) if replies else default
        return 0, ""

    def count(self, *needles: str) -> int:
        return sum(1 for c in self.calls if all(n in " ".join(c) for n in needles))


def _cfg(tmp: Path) -> sup.Config:
    return sup.Config(
        state_dir=tmp / "supervisor",
        agent_globs=(str(tmp / "roy-*/"),),
        overseer_status_json=tmp / "overseer" / "status.json",
        overseer_log=tmp / "overseer" / "overseer.log",
        roy_watch_log=tmp / "logs" / "roy-watch.log",
        heartbeats_dir=tmp / "heartbeats",
        metrics_file=tmp / "metrics.json",
        postman_inbox=tmp / "postman" / "inbox",
        restart_wait_sec=0,
    )


def _write(path: Path, text: str, age_s: float = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (NOW - age_s, NOW - age_s))
    return path


def _make(tmp: Path, runner: FakeRunner | None = None, now: float = NOW,
          sleeps: list[float] | None = None) -> sup.Supervisor:
    # по умолчанию Главный жив: is-active → "active"
    runner = runner or FakeRunner().add("is-active", default=(0, "active\n"))
    return sup.Supervisor(_cfg(tmp), runner=runner, clock=lambda: now,
                          sleep=(lambda s: sleeps.append(s)) if sleeps is not None
                          else (lambda s: None))


@pytest.fixture
def agent_dir(tmp_path: Path) -> Path:
    d = tmp_path / "roy-x"
    d.mkdir()
    (d / "PROMPT.txt").write_text("задание агента X", encoding="utf-8")
    return d


# --- чистые детекторы --------------------------------------------------------


def test_detect_loop_fires_on_repeated_reports_without_new_artifacts():
    history = [[NOW - 82800, "s1:100", 3], [NOW - 43200, "s2:200", 3], [NOW - 1800, "s3:300", 3]]
    loop, detail = sup.detect_loop(history, NOW)
    assert loop and "отчёт перезаписан 3 раз" in detail and "было 3, стало 3" in detail


def test_detect_loop_silent_when_artifacts_grew_or_reports_rare():
    grown = [[NOW - 82800, "s1:100", 3], [NOW - 43200, "s2:200", 3], [NOW - 1800, "s3:300", 5]]
    rare = [[NOW - 82800, "s1:100", 3], [NOW - 1800, "s1:100", 3]]  # отчёт не менялся
    first_report = [[NOW - 82800, None, 3], [NOW - 1800, "s1:100", 3]]  # первый отчёт — не петля
    old = [[NOW - 90000, "s0:1", 1], [NOW - 89000, "s1:2", 1], [NOW - 88000, "s2:3", 1]]  # вне окна
    no_data = [[NOW - 82800, "s1:100", None], [NOW - 1800, "s2:200", None]]
    for history in (grown, rare, first_report, old, no_data, []):
        assert sup.detect_loop(history, NOW)[0] is False, history


def test_detect_metric_degradation_both_directions_and_confirmation():
    doc = {"generated_at": NOW, "roles": {
        "reviewer": {"rework_share": {"value": 0.5, "baseline": 0.2, "direction": "lower_better"}},
        "scout": {"hit_rate": {"value": 0.05, "baseline": 0.3}},  # higher_better по умолчанию
        "qa": {"run_min": {"value": 40, "max": 60}},              # без baseline: границы min/max
    }}
    state: dict = {}
    first = sup.detect_metric_degradation(doc, state)
    assert {f["key"] for f in first} == {"reviewer.rework_share", "scout.hit_rate"}
    assert all(f["cycles"] == 1 and not f["confirmed"] for f in first)
    second = sup.detect_metric_degradation(doc, state)
    assert all(f["confirmed"] for f in second)  # 2 цикла подряд — подтверждено
    ok_doc = {"generated_at": NOW, "roles": {
        "reviewer": {"rework_share": {"value": 0.1, "baseline": 0.2, "direction": "lower_better"}},
        "scout": {"hit_rate": {"value": 0.4, "baseline": 0.3}},
        "qa": {"run_min": {"value": 40, "max": 60}},
    }}
    assert sup.detect_metric_degradation(ok_doc, state) == []  # норма — счётчики сброшены
    assert state["reviewer.rework_share"]["cycles"] == 0


# --- целиком цикл ------------------------------------------------------------


def test_broken_executor_goes_to_conductor_report(tmp_path, agent_dir):
    _write(agent_dir / "agent.log", "работает\n")
    _write(tmp_path / "overseer" / "status.json", json.dumps(
        [{"name": "roy-x", "state": "dead", "note": "процесс умер", "alive": False}]))
    result = _make(tmp_path).run_cycle()
    assert result["agents"][0]["state"] == "dead"
    assert any(f["kind"] == "executor" and f["subject"] == "roy-x" for f in result["findings"])
    report = (_cfg(tmp_path).report_for_conductor).read_text(encoding="utf-8")
    assert "roy-x" in report and "dead" in report
    alerts = _cfg(tmp_path).alerts_file.read_text(encoding="utf-8").splitlines()
    assert any("roy-x" in a and '"warn"' in a for a in alerts)


def test_done_agent_is_not_broken(tmp_path, agent_dir):
    _write(agent_dir / "REPORT.md", "# готово\n")
    result = _make(tmp_path).run_cycle()  # overseer'а нет — своя механика
    assert result["agents"][0]["state"] == "done"
    assert not [f for f in result["findings"] if f["kind"] == "executor"]


def test_conductor_restarted_until_active(tmp_path):
    runner = FakeRunner().add("is-active", replies=[(3, "inactive"), (0, "active")])
    sleeps: list[float] = []
    result = _make(tmp_path, runner, sleeps=sleeps).run_cycle()
    assert result["conductor"]["state"] == "restarted"
    assert runner.count("restart", "swarmdeck.service") == 1
    assert any(f["kind"] == "conductor" and f["severity"] == "info"
               for f in result["findings"])


def test_conductor_crit_alert_after_max_restarts(tmp_path):
    runner = FakeRunner().add("is-active", default=(4, "inactive"))
    result = _make(tmp_path, runner).run_cycle()
    assert result["conductor"]["state"] == "down"
    assert runner.count("restart", "swarmdeck.service") == _cfg(tmp_path).max_restarts
    assert any(f["severity"] == "crit" for f in result["findings"])
    alerts = (_cfg(tmp_path).alerts_file).read_text(encoding="utf-8")
    assert '"crit"' in alerts and "swarmdeck.service" in alerts


def test_loop_finding_in_cycle(tmp_path, agent_dir):
    cfg = _cfg(tmp_path)
    history = [[NOW - 82800, "s1:100", 3], [NOW - 43200, "s2:200", 3]]
    _write(cfg.state_file.parent / "state.json",
           json.dumps({"agents": {"roy-x": {"history": history}}}))
    _write(agent_dir / "REPORT.md", "# третья версия отчёта\n")  # новая сигнатура
    runner = FakeRunner().add("git", default=(0, " M a.py\n"))   # артефактов 1 < 3 — не выросло
    result = _make(tmp_path, runner).run_cycle()
    assert result["loops"] and result["loops"][0]["name"] == "roy-x"
    assert any(f["kind"] == "loop" for f in result["findings"])
    report = cfg.report_for_conductor.read_text(encoding="utf-8")
    assert "roy-x" in report and "перезаписан" in report  # секция «Петли роя»


def test_metric_degradation_confirmed_on_second_cycle(tmp_path):
    cfg = _cfg(tmp_path)
    doc = {"generated_at": NOW, "roles": {
        "reviewer": {"rework_share": {"value": 0.5, "baseline": 0.2,
                                      "direction": "lower_better"}}}}
    _write(cfg.metrics_file, json.dumps(doc))
    first = _make(tmp_path).run_cycle()
    assert first["metrics"] and not first["metrics"][0]["confirmed"]
    assert not cfg.alerts_file.exists() or "reviewer.rework_share" not in \
        cfg.alerts_file.read_text(encoding="utf-8")
    second = _make(tmp_path, now=NOW + 1800).run_cycle()  # тот же state_dir — счётчик растёт
    assert second["metrics"][0]["confirmed"]
    assert "reviewer.rework_share" in cfg.alerts_file.read_text(encoding="utf-8")


def test_unreadable_and_stale_metrics_are_findings_not_crashes(tmp_path):
    cfg = _cfg(tmp_path)
    _write(cfg.metrics_file, "{сломано")
    result = _make(tmp_path).run_cycle()
    assert any(f["kind"] == "metric" and "не читается" in f["message"]
               for f in result["findings"])
    _write(cfg.metrics_file, json.dumps({"generated_at": NOW - 100000, "roles": {}}))
    result = _make(tmp_path, now=NOW).run_cycle()
    assert any("протух" in f["message"] for f in result["findings"])


def test_watcher_silence_and_heartbeat_precedence(tmp_path):
    cfg = _cfg(tmp_path)
    _write(cfg.roy_watch_log, "старая запись\n", age_s=3600)  # лог молчит час
    _write(tmp_path / "overseer" / "overseer.log", "свежее\n")
    result = _make(tmp_path).run_cycle()
    assert result["watchers"]["roy-watch"]["state"] == "silent"
    assert result["watchers"]["overseer"]["state"] == "ok"
    assert any(f["kind"] == "watcher" and f["subject"] == "roy-watch"
               for f in result["findings"])
    # свежий пульс важнее старого лога
    _write(cfg.heartbeats_dir / "roy-watch.json",
           json.dumps({"name": "roy-watch", "role": "watcher", "ts": NOW, "state": "ok"}))
    result = _make(tmp_path).run_cycle()
    assert result["watchers"]["roy-watch"]["state"] == "ok"
    assert not [f for f in result["findings"] if f["subject"] == "roy-watch"]


def test_scheduler_unknown_without_heartbeat_and_silent_when_stale(tmp_path):
    cfg = _cfg(tmp_path)
    result = _make(tmp_path).run_cycle()
    assert result["scheduler"]["state"] == "unknown"
    assert not [f for f in result["findings"] if f["kind"] == "scheduler"]
    _write(cfg.heartbeats_dir / "scheduler.json",
           json.dumps({"name": "scheduler", "ts": NOW - 5000, "state": "ok"}))
    result = _make(tmp_path).run_cycle()
    assert result["scheduler"]["state"] == "silent"
    assert any(f["kind"] == "scheduler" for f in result["findings"])


def test_self_heartbeat_and_status_files_written(tmp_path):
    cfg = _cfg(tmp_path)
    _make(tmp_path).run_cycle()
    hb = json.loads((cfg.heartbeats_dir / "supervisor.json").read_text(encoding="utf-8"))
    assert hb["name"] == "supervisor" and hb["state"] == "ok" and hb["ts"] == NOW
    assert "Супервизор роя" in cfg.status_md.read_text(encoding="utf-8")
    status = json.loads(cfg.status_json.read_text(encoding="utf-8"))
    assert status["conductor"]["state"] == "active" and status["ts"] == NOW


def test_alerts_dedup_and_postman_inbox(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.postman_inbox.mkdir(parents=True)
    _write(cfg.roy_watch_log, "старая запись\n", age_s=3600)
    first = _make(tmp_path).run_cycle()
    assert first["alerts_sent"] == 1
    inbox = list(cfg.postman_inbox.glob("*_supervisor.json"))
    assert len(inbox) == 1
    event = json.loads(inbox[0].read_text(encoding="utf-8"))
    assert event["source"] == "supervisor" and event["dedup_key"] == "watcher:roy-watch"
    second = _make(tmp_path).run_cycle()  # тот же момент — дедуп глушит повтор
    assert second["alerts_sent"] == 0
    assert len(list(cfg.postman_inbox.glob("*_supervisor.json"))) == 1


def test_never_crashes_on_garbage_inputs(tmp_path):
    cfg = _cfg(tmp_path)
    _write(tmp_path / "overseer" / "status.json", "{не json")
    _write(cfg.metrics_file, "{тоже сломано")
    _write(cfg.state_file, "мусор")
    result = _make(tmp_path).run_cycle()
    assert isinstance(result, dict) and result["conductor"]["state"] == "active"
    assert cfg.log_file.exists()  # цикл записал итог в свой лог
