"""Честная классификация итога: аварийные остановки и отказ runtime не выдаются за partial.

Очередь — та же фейковая `FakeQueue`, исполнение — настоящий `run_server_task` с детерминированным
чат-мостом. Неожиданный отказ runtime подменяется только на границе адаптера, чтобы проверить,
что попытка всё равно закрывается через `complete`, а не роняет цикл воркера.
"""

from __future__ import annotations

import pytest
from sqwidix.check_presets import CheckResult
from sqwidix.server_runtime import ServerRunReport
from test_server_worker import FakeQueue, GatedChat, make_assignment, make_worker

from sqwidix import worker_adapter


_FAILED_STOP_TEXT = {
    "model_error": "модель не ответила",
    "protocol_errors": "ошибки протокола",
    "crash": "падение харнесса",
    "child_crash": "дочерний агент завершился аварийно",
}
_FAILED_STOPS = tuple(_FAILED_STOP_TEXT)
_PARTIAL_STOPS = (
    ("finish", True),
    ("stopped", True),
    ("stopped", False),
    ("budget_exceeded", True),
    ("seconds_exhausted", True),
    ("verification_failed", True),
)


def _task_result(report: ServerRunReport):
    return worker_adapter._task_result(report, (), (), "")


def test_protocol_errors_are_failed_not_partial(tmp_path):
    a = make_assignment()
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=GatedChat(["не JSON"] * 5))

    view = worker.run_once()
    assert view["state"] == "failed"
    result = queue.completions[a.run_id]
    assert result.stop_reason == "protocol_errors"
    assert result.outcome == "failed"
    assert "решение о продолжении за владельцем" in result.limitations


def test_crash_report_is_failed(tmp_path, monkeypatch):
    a = make_assignment()
    queue = FakeQueue([a])
    report = ServerRunReport("падение", True, "crash", 2, "TypeError", 2, 0, a.session_id)

    def crash(**_kwargs):
        return report

    monkeypatch.setattr(worker_adapter, "run_server_task", crash)
    view = make_worker(tmp_path, queue, chat=GatedChat([])).run_once()
    assert view["state"] == "failed"
    assert queue.completions[a.run_id].outcome == "failed"


def test_unexpected_task_runtime_exception_completes_failed_without_secret_leak(tmp_path, monkeypatch):
    a = make_assignment()
    queue = FakeQueue([a])

    def boom(**_kwargs):
        raise ValueError("СЕКРЕТ_В_ИСКЛЮЧЕНИИ")

    monkeypatch.setattr(worker_adapter, "run_server_task", boom)
    view = make_worker(tmp_path, queue, chat=GatedChat([])).run_once()
    assert view["state"] == "failed"
    result = queue.completions[a.run_id]
    assert result.outcome == "failed" and result.stop_reason == "not_started"
    assert "runtime_error:ValueError" in result.limitations
    assert all("СЕКРЕТ_В_ИСКЛЮЧЕНИИ" not in item for item in result.limitations)
    assert "СЕКРЕТ_В_ИСКЛЮЧЕНИИ" not in result.summary


def test_unexpected_check_runtime_exception_completes_failed(tmp_path, monkeypatch):
    a = make_assignment(kind="check", preset="pytest", deadline_s=30)
    queue = FakeQueue([a])

    def boom(*_args, **_kwargs):
        raise RuntimeError("СЕКРЕТ_В_ИСКЛЮЧЕНИИ")

    monkeypatch.setattr(worker_adapter, "run_preset", boom)
    view = make_worker(tmp_path, queue, chat=None).run_once()
    assert view["state"] == "failed"
    result = queue.completions[a.run_id]
    assert isinstance(result, CheckResult)
    assert result.status == "failed" and result.error_code == "runtime_error:RuntimeError"
    assert "СЕКРЕТ_В_ИСКЛЮЧЕНИИ" not in (result.stdout + result.stderr)


@pytest.mark.parametrize("stop_reason", _FAILED_STOPS)
@pytest.mark.parametrize("partial", [False, True])
def test_failed_stops_report_failed_with_provided_summary(stop_reason, partial):
    report = ServerRunReport("сбой: подробности", partial, stop_reason, 1, "", 1, 0, "session")
    result = _task_result(report)
    assert result.outcome == "failed"
    assert result.summary == "сбой: подробности"
    assert result.stop_reason == stop_reason


@pytest.mark.parametrize("stop_reason", _FAILED_STOPS)
@pytest.mark.parametrize("summary", ["", "  \n"])
def test_failed_stop_empty_or_whitespace_summary_gets_safe_mapping(stop_reason, summary):
    report = ServerRunReport(summary, True, stop_reason, 1, "runtime_error:TypeError", 1, 0, "session")
    result = _task_result(report)
    assert result.outcome == "failed"
    assert result.summary == _FAILED_STOP_TEXT[stop_reason]
    assert "TypeError" not in result.summary and "runtime_error" not in result.summary


@pytest.mark.parametrize("stop_reason", _FAILED_STOPS)
def test_failed_stop_long_summary_is_bounded_to_1024(stop_reason):
    long_summary = "причина " + "я" * 2000
    report = ServerRunReport(long_summary, True, stop_reason, 1, "", 1, 0, "session")
    result = _task_result(report)
    assert result.outcome == "failed"
    assert result.summary == long_summary[:1024]
    assert len(result.summary) == 1024


def test_finish_non_partial_is_completed_with_summary_unchanged():
    report = ServerRunReport("итог задачи", False, "finish", 1, "", 1, 0, "session")
    result = _task_result(report)
    assert (result.outcome, result.summary, result.stop_reason) == ("completed", "итог задачи", "finish")


@pytest.mark.parametrize(("stop_reason", "partial"), _PARTIAL_STOPS)
def test_partial_stops_keep_partial_and_summary(stop_reason, partial):
    report = ServerRunReport("частичный итог", partial, stop_reason, 1, "", 1, 0, "session")
    result = _task_result(report)
    assert (result.outcome, result.summary, result.stop_reason) == ("partial", "частичный итог", stop_reason)


@pytest.mark.parametrize("stop_reason", _FAILED_STOPS)
@pytest.mark.parametrize("padding", [" " * 1025, " \n\t" * 400])
def test_failed_stop_whitespace_padded_summary_beyond_limit_preserves_text(stop_reason, padding):
    report = ServerRunReport(padding + "boom", True, stop_reason, 1, "", 1, 0, "session")
    result = _task_result(report)
    assert result.outcome == "failed"
    assert result.summary == "boom"
    assert result.summary.strip() and len(result.summary) <= 1024


@pytest.mark.parametrize("stop_reason", _FAILED_STOPS)
def test_failed_stop_whitespace_padded_long_text_strips_before_slicing(stop_reason):
    report = ServerRunReport(" " * 1025 + "x" * 1500, True, stop_reason, 1, "", 1, 0, "session")
    result = _task_result(report)
    assert result.outcome == "failed"
    assert result.summary == "x" * 1024


@pytest.mark.parametrize("stop_reason", _FAILED_STOPS)
@pytest.mark.parametrize("summary", [None, 123])
def test_failed_stop_non_string_summary_uses_safe_mapping(stop_reason, summary):
    report = ServerRunReport(summary, True, stop_reason, 1, "", 1, 0, "session")
    result = _task_result(report)
    assert result.outcome == "failed"
    assert result.summary == _FAILED_STOP_TEXT[stop_reason]


def test_child_crash_report_is_failed_through_worker(tmp_path, monkeypatch):
    a = make_assignment()
    queue = FakeQueue([a])
    report = ServerRunReport("", True, "child_crash", 2, "", 2, 0, a.session_id)
    monkeypatch.setattr(worker_adapter, "run_server_task", lambda **_kwargs: report)

    view = make_worker(tmp_path, queue, chat=GatedChat([])).run_once()

    assert view["state"] == "failed"
    result = queue.completions[a.run_id]
    assert (result.outcome, result.stop_reason, result.summary) == (
        "failed", "child_crash", "дочерний агент завершился аварийно")
