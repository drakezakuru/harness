"""Breakage reporting: поломка watchdogs/reviewers всегда даёт actionable отчёт, а не тишину."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeModel, RecordingNotifier, act, make_config, make_deps

from sqwidix.breakage_report import (
    MAX_SEEN,
    PLACEHOLDER_ACTION,
    REVIEWER,
    WATCHDOG,
    BreakageReport,
    BreakageReporter,
    action_for,
    wrap_exception,
)
from sqwidix.loop import _build, run_task
from sqwidix.model import ModelError
from sqwidix.session import Session, describe_step


def sink():
    sent: list[str] = []

    def publish(text: str) -> bool:
        sent.append(text)
        return True

    return publish, sent


def reporter(publish=None, journal=None, **kw):
    pub, sent = sink()
    rows: list[dict] = []
    r = BreakageReporter(publish or pub, journal or rows.append, sleep=lambda _s: None, **kw)
    return r, sent, rows


# --- BreakageReport: причина + деталь + действие ---------------------------------------------------

def test_report_has_all_three_actionable_parts():
    r = BreakageReport.build(WATCHDOG, "model_error", "модель не ответила", "проверить доступность модели")
    assert r.cause == "model_error" and r.detail == "модель не ответила"
    assert r.action == "проверить доступность модели"
    text = r.text
    assert "harness: поломка · watchdog" in text
    for line in ("причина: model_error", "деталь: модель не ответила", "действие: проверить доступность модели"):
        assert line in text


def test_record_and_text_are_observable_and_keep_fields():
    r = BreakageReport.build(REVIEWER, "crash", "review.json отсутствует", "повторить ревью", step=7, session="s1")
    rec = r.record("root")
    assert rec["kind"] == "breakage_report" and rec["agent"] == "root"
    assert (rec["source"], rec["cause"], rec["detail"], rec["action"]) == (REVIEWER, "crash", "review.json отсутствует", "повторить ревью")
    assert (rec["step"], rec["session"]) == (7, "s1")
    assert "сессия: s1" in r.text and "причина: crash" in r.text


def test_blank_parts_are_filled_not_dropped():
    r = BreakageReport.build("", "", "", "")
    assert r.source and r.cause and r.detail and r.action
    assert r.action == PLACEHOLDER_ACTION
    assert "причина:" in r.text and "деталь:" in r.text and "действие:" in r.text


def test_secrets_are_redacted_in_text_and_record():
    secret = "sk-" + "x" * 40
    r = BreakageReport.build(WATCHDOG, f"сбой {secret}", f"токен {secret}", f"проверить {secret}")
    assert secret not in r.text and secret not in json.dumps(r.record(), ensure_ascii=False)
    assert "[секрет вырезан]" in r.text


def test_fields_are_bounded():
    r = BreakageReport.build(WATCHDOG, "c" * 5000, "d" * 5000, "a" * 5000)
    assert len(r.cause) <= 200 and len(r.detail) <= 1000 and len(r.action) <= 300
    assert len(r.text) <= 1200 and r.text.endswith("…")


def test_default_action_by_source_and_reason():
    assert BreakageReport.build(REVIEWER, "x", "y", "").action.startswith("перечитать кандидата")
    assert BreakageReport.build(WATCHDOG, "x", "y", "").action == PLACEHOLDER_ACTION
    assert "--resume" in action_for("model_error")
    assert action_for("crash").startswith("прочитать журнал")
    assert action_for("new_reason") == PLACEHOLDER_ACTION


def test_from_exception_and_wrap_exception():
    exc = RuntimeError("секрет sk-" + "z" * 40)
    r = BreakageReport.from_exception(REVIEWER, exc, "устранить и повторить", step=2)
    assert (r.cause, r.step, r.action) == ("RuntimeError", 2, "устранить и повторить")
    assert "секрет" in r.detail and "z" * 40 not in r.detail
    assert wrap_exception(WATCHDOG, exc).cause == "RuntimeError"


# --- BreakageReporter: идемпотентность и доставка --------------------------------------------------

def test_same_breakage_reported_once():
    r, sent, rows = reporter()
    assert r.report(WATCHDOG, "crash", "упал", "перезапустить") is True
    assert r.report(WATCHDOG, "crash", "упал", "перезапустить") is False
    assert (r.emitted, r.duplicates) == (1, 1)
    assert len(sent) == 1 and len(rows) == 1
    assert rows[0]["delivered"] is True


def test_distinct_breakages_reported_separately():
    r, sent, rows = reporter()
    r.report(WATCHDOG, "crash", "упал", "перезапустить")
    r.report(WATCHDOG, "model_error", "модель не ответила", "проверить модель")
    r.report(REVIEWER, "crash", "упал", "перезапустить")
    assert (r.emitted, r.duplicates, len(sent), len(rows)) == (3, 0, 3, 3)


def test_concurrent_reports_are_deduplicated():
    from concurrent.futures import ThreadPoolExecutor

    r, sent, rows = reporter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _i: r.report(WATCHDOG, "crash", "упал", "перезапустить", key="same"), range(8)))
    assert sum(results) == 1 and r.emitted == 1 and r.duplicates == 7
    assert len(sent) == 1 and len(rows) == 1


def test_custom_key_dedupes_even_when_text_changes():
    r, sent, _rows = reporter()
    r.report(WATCHDOG, "crash", "деталь 1", "действие 1", key="run-42")
    r.report(WATCHDOG, "crash", "деталь 2", "действие 2", key="run-42")
    assert (r.emitted, r.duplicates, len(sent)) == (1, 1, 1)


def test_publish_retry_then_reports_delivery_failure_but_still_journals():
    attempts = []

    def failing(text: str) -> bool:
        attempts.append(text)
        return False

    r = BreakageReporter(failing, lambda rec: rows.append(rec), retries=2, sleep=lambda _s: None)
    rows: list[dict] = []
    assert r.report(WATCHDOG, "crash", "упал", "перезапустить") is True
    assert len(attempts) == 3 and len(rows) == 1
    assert (r.emitted, r.delivery_failures) == (1, 1)
    assert rows[0]["delivered"] is False


def test_publish_exception_is_not_silent_and_does_not_raise():
    def boom(_text: str) -> bool:
        raise RuntimeError("секрет sk-" + "q" * 40)

    rows: list[dict] = []
    r = BreakageReporter(boom, rows.append, retries=1, sleep=lambda _s: None)
    assert r.report(WATCHDOG, "crash", "упал", "перезапустить") is True
    assert (r.delivery_failures, len(rows)) == (1, 1)
    assert rows[0]["delivered"] is False and rows[0]["cause"] == "crash"
    assert "q" * 40 not in json.dumps(rows, ensure_ascii=False)


def test_journal_failure_does_not_raise():
    def boom(_rec: dict) -> None:
        raise OSError("диск полон")

    r, sent, _rows = reporter(publish=None, journal=boom)
    assert r.report(WATCHDOG, "crash", "упал", "перезапустить") is True
    assert r.delivery_failures == 1 and len(sent) == 1


def test_journal_only_report_is_not_an_external_delivery_failure():
    rows: list[dict] = []
    r = BreakageReporter(None, rows.append)
    assert r.report(WATCHDOG, "crash", "упал", "перезапустить") is True
    row, = rows
    assert row["delivered"] is False
    assert r.delivery_failures == 0
    assert r.last_delivery == {"attempts": 0, "delivered": False, "outcome": "no_publisher"}


def test_no_sinks_still_counts_and_remembers():
    r = BreakageReporter(None, None)
    assert r.report(WATCHDOG, "crash", "упал", "перезапустить") is True
    assert r.report(WATCHDOG, "crash", "упал", "перезапустить") is False
    assert (r.emitted, r.delivery_failures) == (1, 0)
    assert r.last is not None and r.last.cause == "crash"


def test_seen_set_is_bounded():
    r, _sent, _rows = reporter(max_seen=5)
    for i in range(20):
        r.report(WATCHDOG, f"crash-{i}", "детаь", "действие")
    assert r.emitted == 20 and len(r._seen) <= 5


def test_invalid_options_rejected():
    with pytest.raises(ValueError):
        BreakageReporter(lambda _t: True, lambda _r: None, retries=-1)
    with pytest.raises(ValueError):
        BreakageReporter(lambda _t: True, lambda _r: None, max_seen=0)
    assert MAX_SEEN > 0


# --- guard / require: надзиратель не молчит --------------------------------------------------------

def test_guard_reports_breakage_and_reraises():
    r, sent, rows = reporter()
    with pytest.raises(RuntimeError, match="упал"), r.guard(WATCHDOG, "перезапустить", step=3):
        raise RuntimeError("упал")
    assert len(sent) == 1 and len(rows) == 1
    assert rows[0]["cause"] == "RuntimeError" and rows[0]["detail"] == "упал"
    assert rows[0]["action"] == "перезапустить" and rows[0]["step"] == 3


def test_guard_is_quiet_on_success():
    r, sent, rows = reporter()
    with r.guard(WATCHDOG, "перезапустить"):
        pass
    assert (r.emitted, len(sent), len(rows)) == (0, 0, 0)


def test_require_reports_only_when_not_ok():
    r, sent, rows = reporter()
    assert r.require(REVIEWER, True, "плохо", "детаь", "действие") is True
    assert r.require(REVIEWER, False, "нет ревью", "review.json отсутствует", "повторить") is False
    assert (r.emitted, len(sent), len(rows)) == (1, 1, 1)
    assert rows[0]["source"] == REVIEWER


# --- Интеграция: журнал сессии, observer, цикл -----------------------------------------------------

def test_session_journal_and_observer_see_breakage(tmp_path):
    session = Session(tmp_path, "s1").create()
    observed: list[tuple[int, str, str]] = []
    session.observer = lambda seq, kind, text: observed.append((seq, kind, text))
    r = BreakageReporter(lambda _t: True, session.append_step)
    r.report(WATCHDOG, "crash", "упал", "перезапустить", agent="root")

    rows = [json.loads(line) for line in (Path(session.dir) / "session.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["kind"] == "breakage_report"
    assert len(observed) == 1 and observed[0][1] == "breakage_report"
    assert "причина" in observed[0][2] and "перезапустить" in observed[0][2]


def test_owner_facing_reporter_publishes_actionable_text_to_chat(tmp_path):
    notifier = RecordingNotifier()
    session = Session(tmp_path, "s1").create()
    r = BreakageReporter(notifier.send, session.append_step)
    assert r.report(REVIEWER, "crash", "review.json отсутствует", "повторить ревью", session="s1") is True
    assert len(notifier.sent) == 1
    assert "harness: поломка · reviewer" in notifier.sent[0]
    assert "причина: crash" in notifier.sent[0] and "деталь: review.json отсутствует" in notifier.sent[0]
    assert "действие: повторить ревью" in notifier.sent[0]


def test_describe_step_breakage_is_readable():
    kind, text = describe_step({"kind": "breakage_report", "source": "reviewer", "agent": "root",
                                "cause": "crash", "detail": "нет review.json", "action": "повторить"})
    assert kind == "breakage_report"
    assert "причина: crash" in text and "повторить" in text


def _child_breakage_script(messages):
    if "ролью lead" not in messages[0]["content"]:
        return ModelError("модель не ответила")
    count = sum(m["role"] == "assistant" for m in messages)
    return [act("spawn", role="coder", goal="work"), act("wait_children"),
            act("finish", summary="done")][count]


def test_loop_child_breakage_becomes_actionable_report(tmp_path):
    cfg = make_config(tmp_path)
    notifier = RecordingNotifier()
    deps, _lines = make_deps(FakeModel(_child_breakage_script), notifier=notifier)
    report = run_task(cfg, deps, "parent", "s1")
    assert report.exit_code == 0
    assert notifier.sent == []
    rows = [json.loads(line) for line in (Path(cfg.session.dir) / "s1" / "session.jsonl").read_text().splitlines()]
    breakages = [row for row in rows if row.get("kind") == "breakage_report"]
    assert len(breakages) == 1
    assert breakages[0]["source"] == WATCHDOG and breakages[0]["agent"] == "root"
    assert breakages[0]["cause"] == "model_error" and breakages[0]["detail"]
    assert breakages[0]["action"] and breakages[0]["delivered"] is False
    assert "модель не ответила" in breakages[0]["detail"]


def test_loop_reviewer_breakage_is_tagged_as_reviewer(tmp_path):
    cfg = make_config(tmp_path)
    notifier = RecordingNotifier()
    deps, _lines = make_deps(FakeModel([ModelError("ревью недоступно")]), notifier=notifier)
    session = Session(cfg.session.dir, "s1").create()
    loop = _build(cfg, deps, session)
    child = loop._run_child("root.1", "reviewer", "проверь", 1, frozenset({"finish"}))
    assert child.partial is True and child.stop_reason == "model_error"
    assert notifier.sent == []
    rows = [json.loads(line) for line in (Path(session.dir) / "session.jsonl").read_text().splitlines()]
    breakages = [row for row in rows if row.get("kind") == "breakage_report"]
    assert len(breakages) == 1 and breakages[0]["source"] == REVIEWER
    assert breakages[0]["action"] and loop.s.breakage is not None and loop.s.breakage.emitted == 1


def test_loop_successful_child_does_not_report_breakage(tmp_path):
    cfg = make_config(tmp_path)
    notifier = RecordingNotifier()
    deps, _lines = make_deps(FakeModel([act("finish", summary="готово")]), notifier=notifier)
    session = Session(cfg.session.dir, "s1").create()
    loop = _build(cfg, deps, session)
    child = loop._run_child("root.1", "coder", "работа", 1, frozenset({"finish"}))
    assert child.stop_reason == "finish" and notifier.sent == []
    assert loop.s.breakage is not None and loop.s.breakage.emitted == 0
