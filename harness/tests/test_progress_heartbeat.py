"""Прогресс-отчёт раз в ~10 минут: анти-спам, что/зачем, доставка в чат и панель, цикл."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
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
from sqwidix.actions import validate
from sqwidix.config import Config, ConfigError, HeartbeatConfig, parse
from sqwidix.loop import HEARTBEAT_DRAIN_TIMEOUT_S, AgentLoop, run_task
from sqwidix.progress_heartbeat import (
    DEFAULT_INTERVAL_S,
    MAX_WHAT_CHARS,
    Heartbeat,
    ProgressHeartbeat,
)
from sqwidix.session import describe_step


class Clock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def make_beat(clock: Clock, interval_s: float | None = DEFAULT_INTERVAL_S) -> tuple[ProgressHeartbeat, list[Heartbeat]]:
    sent: list[Heartbeat] = []
    return ProgressHeartbeat(sent.append, interval_s=interval_s, clock=clock), sent


def test_default_interval_is_ten_minutes():
    assert DEFAULT_INTERVAL_S == 600.0


def test_no_heartbeat_before_the_interval():
    clock, (beat, sent) = Clock(), make_beat(Clock())
    for at in (0.0, 1.0, 599.9):
        clock.value = at
        assert beat.maybe_emit("read", "цель: проверить", now=at) is False
    assert sent == [] and beat.emitted == 0 and beat.last is None


def test_heartbeat_at_interval_has_what_why_step_and_record():
    clock = Clock()
    beat, sent = make_beat(clock)
    clock.value = 600.0
    assert beat.maybe_emit('read "a.txt"', "цель: сверить настройки", step=12, elapsed_s=610.5, now=600.0) is True
    (pulse,) = sent
    assert pulse.step == 12 and pulse.elapsed_s == 610.5
    assert "шаг 12" in pulse.text and "10 мин в задаче" in pulse.text
    assert "что делаю: read" in pulse.text and "зачем: цель: сверить настройки" in pulse.text
    assert pulse.record() == {"kind": "progress_heartbeat", "agent": "root", "step": 12,
                              "elapsed_s": 610.5, "what": 'read "a.txt"', "why": "цель: сверить настройки",
                              "usd": None, "phase": "", "model": "", "attempt": 1, "delivered": None}
    assert beat.last is pulse


def test_at_most_one_heartbeat_per_interval():
    clock = Clock()
    beat, sent = make_beat(clock)
    for at, what in ((600.0, "a"), (601.0, "b"), (900.0, "c"), (1199.9, "d")):
        clock.value = at
        assert beat.maybe_emit(what, now=at) is (at == 600.0)
    assert beat.emitted == 1 and len(sent) == 1
    clock.value = 1200.0
    assert beat.maybe_emit("e", now=1200.0) is True
    assert beat.emitted == 2


def test_long_gap_never_bursts_with_missed_heartbeats():
    clock = Clock()
    beat, sent = make_beat(clock)
    clock.value = 600.0
    beat.maybe_emit("a", now=600.0)
    clock.value = 6000.0
    assert beat.maybe_emit("b", now=6000.0) is True
    assert len(sent) == 2
    assert beat.maybe_emit("c", now=6001.0) is False
    clock.value = 6600.0
    assert beat.maybe_emit("d", now=6600.0) is True
    assert len(sent) == 3


def test_identical_heartbeat_is_not_repeated():
    clock = Clock()
    beat, sent = make_beat(clock)
    clock.value = 600.0
    beat.maybe_emit("read a", "цель: X", now=600.0)
    clock.value = 1200.0
    assert beat.maybe_emit("read a", "цель: X", now=1200.0) is False
    assert beat.emitted == 1 and beat.skipped == 1 and len(sent) == 1
    clock.value = 1800.0
    assert beat.maybe_emit("write b", "цель: X", now=1800.0) is True
    assert beat.emitted == 2


def test_heartbeat_redacts_secrets_and_keeps_text_short():
    clock = Clock()
    beat, sent = make_beat(clock)
    secret = "sk-" + "A" * 30
    clock.value = 600.0
    beat.maybe_emit("read " + "y" * 300 + "\n\t" + secret, "z" * 300, now=600.0)
    (pulse,) = sent
    assert secret not in pulse.text and secret not in json.dumps(pulse.record(), ensure_ascii=False)
    assert "\n" not in pulse.what and "\t" not in pulse.what
    assert len(pulse.what) == MAX_WHAT_CHARS and pulse.what.endswith("…")
    assert len(pulse.why) == 160 and len(pulse.text) <= 700


def test_empty_activity_is_not_sent():
    clock = Clock()
    beat, sent = make_beat(clock)
    clock.value = 600.0
    assert beat.maybe_emit(" \n ", "цель: X", now=600.0) is False
    assert sent == [] and beat.emitted == 0


def test_disabled_heartbeat_never_fires_and_bad_interval_rejected():
    clock = Clock()
    beat, sent = make_beat(clock, interval_s=None)
    clock.value = 10_000.0
    assert beat.maybe_emit("a", now=clock.value) is False and beat.interval_s is None and sent == []
    for bad in (0, -1, True):
        with pytest.raises(ValueError):
            ProgressHeartbeat(sent.append, interval_s=bad, clock=clock)


def test_failed_publish_is_not_retried_in_a_burst():
    calls: list[Heartbeat] = []

    def broken(pulse: Heartbeat) -> None:
        calls.append(pulse)
        raise RuntimeError("чат недоступен")

    clock = Clock()
    beat = ProgressHeartbeat(broken, clock=clock)
    clock.value = 600.0
    with pytest.raises(RuntimeError):
        beat.maybe_emit("a", now=600.0)
    clock.value = 601.0
    assert beat.maybe_emit("b", now=601.0) is False
    assert len(calls) == 1 and beat.emitted == 1


def test_heartbeat_config_default_override_and_off():
    assert Config().heartbeat.interval_s == 600.0
    assert parse({}).heartbeat.interval_s == 600.0
    assert parse({"heartbeat": {"interval_s": 30}}).heartbeat.interval_s == 30.0
    assert parse({"heartbeat": {"interval_s": "off"}}).heartbeat.interval_s is None
    with pytest.raises(ConfigError):
        parse({"heartbeat": {"interval_s": 0}})
    with pytest.raises(ConfigError):
        parse({"heartbeat": {"unknown": 1}})


def _beats(session_dir: Path) -> list[dict[str, object]]:
    path = session_dir / "session.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [r for r in records if r.get("kind") == "progress_heartbeat"]


def test_loop_delivers_periodic_heartbeat_to_chat_and_panel(tmp_path):
    cfg, clock, notifier = make_config(tmp_path), Clock(), RecordingNotifier()

    calls: list[int] = []

    def script(messages: list[dict[str, str]]) -> str:
        clock.value += 0.4
        n = len(calls)
        calls.append(n)
        return act("read", path=f"f{n}.txt") if n < 9 else act("finish", summary="готово")

    deps, lines = make_deps(FakeModel(script), notifier=notifier, clock=clock, heartbeat_interval_s=1.0)
    report = run_task(cfg, deps, "собрать отчёт", "s1")

    assert report.stop_reason == "finish"
    assert len(notifier.sent) == 3
    records = _beats(Path(cfg.session.dir) / "s1")
    assert len(records) == 3 and [r["step"] for r in records] == [3, 6, 9]
    assert all("что делаю:" in text and "зачем: цель: собрать отчёт" in text for text in notifier.sent)
    assert any("прогресс" in line for line in lines)


def test_loop_without_notifier_still_writes_panel_and_console(tmp_path):
    cfg, clock = make_config(tmp_path), Clock()

    calls: list[int] = []

    def script(messages: list[dict[str, str]]) -> str:
        clock.value += 0.6
        n = len(calls)
        calls.append(n)
        return act("read", path=f"f{n}.txt") if n < 7 else act("finish", summary="готово")

    deps, lines = make_deps(FakeModel(script), clock=clock, heartbeat_interval_s=1.0)
    run_task(cfg, deps, "проверить файлы", "s2")
    assert [r["step"] for r in _beats(Path(cfg.session.dir) / "s2")] == [2, 4, 6]
    assert any("что делаю:" in line for line in lines)


def test_disabled_heartbeat_writes_nothing(tmp_path):
    cfg, clock = make_config(tmp_path), Clock()

    def script(messages: list[dict[str, str]]) -> str:
        clock.value += 10.0
        return act("finish", summary="готово")

    deps, _lines = make_deps(FakeModel(script), clock=clock, heartbeat_interval_s=None)
    run_task(cfg, deps, "быстрая задача", "s3")
    assert _beats(Path(cfg.session.dir) / "s3") == []


def test_only_root_agent_sends_heartbeats(tmp_path):
    cfg, clock = make_config(tmp_path), Clock()

    def script(messages: list[dict[str, str]]) -> str:
        clock.value += 0.6
        if "ролью researcher" in messages[0]["content"]:
            return act("finish", summary="нашёл")
        last = messages[-1]["content"]
        if "ребёнок" in last and "нашёл" not in last:
            return act("wait_children")
        if "нашёл" in last:
            return act("finish", summary="итог")
        return act("spawn", role="researcher", goal="найти")

    deps, _ = make_deps(FakeModel(script), FakeBridge(), clock=clock, heartbeat_interval_s=1.0)
    run_task(cfg, deps, "собрать отчёт", "s5")
    beats = _beats(Path(cfg.session.dir) / "s5")
    assert beats and {r["agent"] for r in beats} == {"root"}


def test_observer_event_describes_heartbeat(tmp_path):
    cfg, clock = make_config(tmp_path), Clock()
    frames: list[tuple[int, str, str]] = []

    calls: list[int] = []

    def script(messages: list[dict[str, str]]) -> str:
        clock.value += 0.6
        n = len(calls)
        calls.append(n)
        return act("read", path=f"f{n}.txt") if n < 3 else act("finish", summary="готово")

    deps, _ = make_deps(FakeModel(script), clock=clock, heartbeat_interval_s=1.0,
                        observer=lambda seq, kind, text: frames.append((seq, kind, text)))
    run_task(cfg, deps, "собрать отчёт", "s4")
    kinds = [kind for _, kind, _ in frames]
    assert "progress_heartbeat" in kinds
    text = next(text for _, kind, text in frames if kind == "progress_heartbeat")
    assert "read" in text and "собрать отчёт" in text and "шаг" in text
    assert describe_step({"kind": "progress_heartbeat", "step": 2, "elapsed_s": 1.2,
                          "what": "read", "why": "цель: X"})[0] == "progress_heartbeat"


def test_real_ten_minute_cadence_over_thirty_minute_task(tmp_path):
    """Настоящий путь (run_task + session.jsonl + notifier) с реальным интервалом 600 с.

    Задача идёт 30 минут: юзер видит ровно три коротких отчёта на 10/20/30 минуте,
    с «что/зачем» и без лавины повторов между ними.
    """
    cfg, clock, notifier = make_config(tmp_path), Clock(), RecordingNotifier()
    calls: list[int] = []

    def script(messages: list[dict[str, str]]) -> str:
        clock.value += 600.0
        n = len(calls)
        calls.append(n)
        if n >= 3:
            return act("finish", summary="готово")
        return act("read", path=f"f{n}.txt")

    deps, lines = make_deps(FakeModel(script), notifier=notifier, clock=clock,
                            heartbeat_interval_s=DEFAULT_INTERVAL_S)
    report = run_task(cfg, deps, "собрать отчёт за 30 минут", "s30")

    assert report.stop_reason == "finish"
    records = _beats(Path(cfg.session.dir) / "s30")
    assert [r["step"] for r in records] == [1, 2, 3]
    assert [r["elapsed_s"] for r in records] == [600.0, 1200.0, 1800.0]
    assert len(notifier.sent) == 3
    assert notifier.sent[0].startswith("harness: прогресс · шаг 1 · 10 мин в задаче")
    assert all("что делаю:" in text and "зачем: цель: собрать отчёт за 30 минут" in text
               for text in notifier.sent)
    assert len({(r["what"], r["why"]) for r in records}) == 3
    assert sum("прогресс · шаг" in line for line in lines) == 3


def test_heartbeat_reaches_panel_and_chat_during_one_blocked_model_call(tmp_path):
    cfg = make_config(tmp_path)
    two_pulses = threading.Event()
    frames: list[tuple[int, str, str]] = []

    class SignallingNotifier(RecordingNotifier):
        def send(self, text: str) -> bool:
            result = super().send(text)
            if len(self.sent) == 2:
                two_pulses.set()
            return result

    notifier = SignallingNotifier()
    before_finish = []
    active_thread = []

    def observe(seq: int, kind: str, text: str) -> None:
        frames.append((seq, kind, text))
        if kind == "progress_heartbeat":
            active_thread.append(threading.current_thread())

    def script(messages: list[dict[str, str]]) -> str:
        assert two_pulses.wait(2), "heartbeat must arrive before the model returns"
        before_finish.extend(_beats(Path(cfg.session.dir) / "blocked"))
        return act("finish", summary="готово")

    deps, _ = make_deps(FakeModel(script), notifier=notifier, clock=time.monotonic,
                       heartbeat_interval_s=0.05, observer=observe)
    report = run_task(cfg, deps, "проверить файлы", "blocked")

    assert report.stop_reason == "finish"
    assert len(before_finish) == 2
    first, second = before_finish
    assert first["elapsed_s"] >= 0.05 and second["elapsed_s"] - first["elapsed_s"] >= 0.049
    assert all(r["what"] == "ожидаю ответ модели" and r["why"] == "цель: проверить файлы" for r in before_finish)
    assert all("что делаю: ожидаю ответ модели" in text for text in notifier.sent)
    assert [kind for _, kind, _ in frames if kind != "summary_card"][-3:] == [
        "progress_heartbeat", "progress_heartbeat", "agent_report",
    ]
    assert frames[-1][1] == "summary_card"
    assert active_thread and not any(thread.is_alive() for thread in active_thread)


def test_blocked_chat_notification_does_not_hang_task_finish(tmp_path):
    cfg = make_config(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    class BlockingNotifier(RecordingNotifier):
        def send(self, text: str) -> bool:
            entered.set()
            release.wait(30)
            return super().send(text)

    notifier = BlockingNotifier()

    def script(messages: list[dict[str, str]]) -> str:
        assert entered.wait(5), "heartbeat must start delivering before the model returns"
        return act("finish", summary="готово")

    deps, _ = make_deps(FakeModel(script), notifier=notifier, clock=time.monotonic,
                        heartbeat_interval_s=0.02)
    try:
        started = time.monotonic()
        report = run_task(cfg, deps, "проверить файлы", "blocked-drain")
        elapsed = time.monotonic() - started
        assert report.stop_reason == "finish"
        assert elapsed < min(10.0, HEARTBEAT_DRAIN_TIMEOUT_S + 7.0)
    finally:
        release.set()


@pytest.mark.parametrize("interval", [True, float("nan"), float("inf"), 10**1000], ids=["bool", "nan", "inf", "overflow"])
def test_config_rejects_invalid_timer_values(interval):
    with pytest.raises(ConfigError, match=r"\[heartbeat\]\.interval_s"):
        parse({"heartbeat": {"interval_s": interval}})


@pytest.mark.parametrize("interval, count", [(0.5, 2), (None, 0)])
def test_run_task_inherits_interval_from_config(tmp_path, interval, count):
    clock = Clock()
    cfg = replace(make_config(tmp_path), heartbeat=HeartbeatConfig(interval))
    actions = iter([act("read", path="a"), act("read", path="b"), act("finish", summary="готово")])

    def script(_messages):
        clock.value += 1
        return next(actions)

    deps, _ = make_deps(FakeModel(script), clock=clock)
    assert run_task(cfg, deps, "проверить файлы", "config").stop_reason == "finish"
    assert len(_beats(Path(cfg.session.dir) / "config")) == count


def test_activity_omits_raw_urls_and_masks_path_before_truncating():
    assert AgentLoop._progress_action(validate("web_fetch", {"url": "https://example.com/?key=private"})) == "web_fetch"
    prefix = "dir/" + "a" * 48 + "/"
    marker = "sk-" + "Q" * 40
    action = validate("read", {"path": prefix + marker})
    assert AgentLoop._progress_action(action) == f'read "{prefix}[секрет вырезан]"'
