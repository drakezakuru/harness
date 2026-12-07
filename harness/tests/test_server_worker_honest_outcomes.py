"""Честная классификация итога: аварийные остановки и отказ runtime не выдаются за partial.

Очередь — та же фейковая `FakeQueue`, исполнение — настоящий `run_server_task` с детерминированным
чат-мостом. Неожиданный отказ runtime подменяется только на границе адаптера, чтобы проверить,
что попытка всё равно закрывается через `complete`, а не роняет цикл воркера.
"""

from __future__ import annotations

from sqwidix.check_presets import CheckResult
from sqwidix.server_runtime import ServerRunReport
from test_server_worker import FakeQueue, GatedChat, make_assignment, make_worker

from sqwidix import worker_adapter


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
