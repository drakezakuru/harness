"""Исход серверного запуска harness при аварийных stop-причинах.

`HarnessActuator._publish` публикует итог через `tasks.finish_task`: аварийные остановки
(`model_error`, `protocol_errors`, `crash`, `child_crash`) обязаны давать `failed` с непустой
безопасной причиной, а не `partial`; `finish` без partial — `completed`; остальные штатные
остановки остаются `partial`. Тесты используют настоящий `ServerRunReport`, настоящий
`_terminal_outcome`, настоящий `_publish` и настоящий расчёт результата на временном каталоге,
подменяя только БД-границу (`transaction`, сервисы задач/результатов) — без PostgreSQL, сети,
провайдеров, ключей и ACK.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqwidix.server_runtime import ServerRunReport

import swarmdeck.runtime.harness as hr

OWNER = uuid.UUID(int=1)
NODE = uuid.UUID(int=2)
TASK = uuid.UUID(int=3)
RUN = uuid.UUID(int=4)

FAILED_STOP_TEXT = {
    "model_error": "модель не ответила",
    "protocol_errors": "ошибки протокола",
    "crash": "падение харнесса",
    "child_crash": "дочерний агент завершился аварийно",
}
FAILED_STOPS = tuple(FAILED_STOP_TEXT)
PARTIAL_STOPS = tuple(
    (stop_reason, partial)
    for stop_reason in ("stopped", "budget_exceeded", "seconds_exhausted", "verification_failed")
    for partial in (True, False)
) + (("finish", True),)


def make_report(stop_reason: str, *, partial: bool = False, summary: str = "",
                limitations: str = "") -> ServerRunReport:
    return ServerRunReport(
        summary=summary, partial=partial, stop_reason=stop_reason, steps=2, limitations=limitations,
        model_calls=2, unknown_usage_calls=0, session="synthetic-session",
    )


def terminal_outcome(report: ServerRunReport) -> tuple[str, str | None]:
    helper = getattr(hr, "_terminal_outcome", None)
    assert callable(helper), "production runtime must expose _terminal_outcome(report)"
    return helper(report)


def validate_finish_task_args(kwargs: dict) -> tuple[str, str | None]:
    """Проверка тех же границ, что `tasks.finish_task`: summary/reason непусты после strip."""
    summary_text = hr.tasks._text(kwargs["summary"], hr.tasks._SUMMARY_ADAPTER)
    assert summary_text.strip(), "finish_task rejects whitespace-only summary"
    reason_text = None if kwargs.get("reason") is None else hr.tasks._text(kwargs["reason"])
    if kwargs["outcome"] == "failed":
        assert reason_text is not None and reason_text.strip(), "failed finish_task requires nonempty reason"
    else:
        assert reason_text is None, "non-failed finish_task rejects reason"
    return summary_text, reason_text


class FakeSession:
    async def scalar(self, _statement):
        return None


def publish_report(tmp_path, monkeypatch, report: ServerRunReport):
    work = tmp_path / "run" / "work"
    work.mkdir(parents=True)
    (work / "out.txt").write_text("синтетический результат", encoding="utf-8")
    store_root = tmp_path / "store"
    store_root.mkdir()
    prepared = SimpleNamespace(
        owner_id=OWNER, node_id=NODE, task_id=TASK, run_id=RUN,
        revision_ref="rev-1", input_digest="sha256:" + "a" * 64, manifest=(),
        bootstrap=SimpleNamespace(capabilities=()),
    )
    started = SimpleNamespace(run_token="synthetic-token")
    actuator = object.__new__(hr.HarnessActuator)
    actuator._sm = object()
    actuator._version = "synthetic-adapter"
    actuator._store = SimpleNamespace(root=store_root)
    actuator._live = {}

    @asynccontextmanager
    async def transaction(_sm):
        yield FakeSession()

    finish_calls: list[dict] = []

    async def fake_finish_task(_session, task_id, **kwargs):
        validate_finish_task_args(kwargs)
        finish_calls.append({"task_id": task_id, **kwargs})
        return SimpleNamespace()

    recorded = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(hr, "transaction", transaction)
    monkeypatch.setattr(hr.leases, "is_run_active", AsyncMock(return_value=True))
    monkeypatch.setattr(hr.tasks, "get_task_snapshot", AsyncMock(return_value=SimpleNamespace(revision="rev-2")))
    monkeypatch.setattr(hr.tasks, "finish_task", fake_finish_task)
    monkeypatch.setattr(hr.harness_results, "record_result", recorded)

    asyncio.run(actuator._publish(started, prepared, report, tmp_path / "run"))
    out_dir = store_root / hr.harness_results.remote_path(OWNER, NODE, RUN)
    return {"finish_calls": finish_calls, "recorded": recorded, "out_dir": out_dir}


# ---- чистая таблица исхода ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
@pytest.mark.parametrize("partial", [False, True])
def test_terminal_outcome_failed_stops_with_summary(stop_reason, partial):
    report = make_report(stop_reason, partial=partial, summary="сбой: подробности")
    assert terminal_outcome(report) == ("failed", "сбой: подробности")


@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
@pytest.mark.parametrize("summary", ["", "  \n"])
def test_terminal_outcome_empty_or_whitespace_summary_uses_safe_mapping(stop_reason, summary):
    report = make_report(stop_reason, partial=True, summary=summary, limitations="runtime_error:TypeError")
    outcome, reason = terminal_outcome(report)
    assert outcome == "failed"
    assert reason == FAILED_STOP_TEXT[stop_reason]
    assert "TypeError" not in reason and "runtime_error" not in reason


@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
def test_terminal_outcome_bounds_long_failure_reason(stop_reason):
    long_summary = "причина " + "я" * 2000
    report = make_report(stop_reason, partial=True, summary=long_summary)
    outcome, reason = terminal_outcome(report)
    assert outcome == "failed"
    assert reason == long_summary[:1024]
    assert len(reason) == 1024


def test_terminal_outcome_finish_non_partial_is_completed():
    assert terminal_outcome(make_report("finish", partial=False, summary="итог")) == ("completed", None)


@pytest.mark.parametrize(("stop_reason", "partial"), PARTIAL_STOPS)
def test_terminal_outcome_nonfatal_stops_remain_partial(stop_reason, partial):
    assert terminal_outcome(make_report(stop_reason, partial=partial, summary="частичный итог")) == (
        "partial", None)


@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
@pytest.mark.parametrize("padding", [" " * 1025, " \n\t" * 400])
def test_terminal_outcome_whitespace_padded_summary_beyond_limit_preserves_text(stop_reason, padding):
    summary = padding + "boom"
    outcome, reason = terminal_outcome(make_report(stop_reason, partial=True, summary=summary))
    assert outcome == "failed"
    assert reason == "boom"
    assert reason.strip() and len(reason) <= 1024


@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
def test_terminal_outcome_whitespace_padded_long_text_strips_before_slicing(stop_reason):
    summary = " " * 1025 + "x" * 1500
    outcome, reason = terminal_outcome(make_report(stop_reason, partial=True, summary=summary))
    assert outcome == "failed"
    assert reason == "x" * 1024


@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
@pytest.mark.parametrize("summary", [None, 123])
def test_terminal_outcome_non_string_summary_uses_safe_mapping(stop_reason, summary):
    outcome, reason = terminal_outcome(make_report(stop_reason, partial=True, summary=summary))
    assert outcome == "failed"
    assert reason == FAILED_STOP_TEXT[stop_reason]


# ---- фактический путь публикации `_publish` ----------------------------------------------------------------------

@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
@pytest.mark.parametrize("partial", [False, True])
def test_publish_failed_stops_records_failed_with_reason(tmp_path, monkeypatch, stop_reason, partial):
    report = make_report(stop_reason, partial=partial, summary="сбой: подробности")
    published = publish_report(tmp_path, monkeypatch, report)

    call = published["finish_calls"][0]
    assert call["task_id"] == TASK
    assert call["outcome"] == "failed"
    assert call["reason"] == "сбой: подробности"
    assert call["summary"] == "сбой: подробности"
    await_kwargs = published["recorded"].await_args.kwargs
    assert await_kwargs["evidence"]["stop_reason"] == stop_reason
    assert (published["out_dir"] / "out.txt").read_text(encoding="utf-8") == "синтетический результат"


def test_publish_empty_crash_summary_safe_reason_without_exception_inference(tmp_path, monkeypatch):
    report = make_report("crash", partial=True, summary="", limitations="runtime_error:TypeError")
    published = publish_report(tmp_path, monkeypatch, report)

    call = published["finish_calls"][0]
    assert call["outcome"] == "failed"
    assert call["reason"] == "падение харнесса"
    assert call["summary"] == "Результат без текста."
    assert "TypeError" not in call["reason"] and "runtime_error" not in call["reason"]


@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
def test_publish_bounds_long_failure_reason(tmp_path, monkeypatch, stop_reason):
    long_summary = "причина " + "я" * 2000
    report = make_report(stop_reason, partial=True, summary=long_summary)
    published = publish_report(tmp_path, monkeypatch, report)

    call = published["finish_calls"][0]
    assert call["outcome"] == "failed"
    assert call["reason"] == long_summary[:1024]
    assert call["summary"] == long_summary


def test_publish_finish_non_partial_completed(tmp_path, monkeypatch):
    report = make_report("finish", partial=False, summary="итог задачи")
    published = publish_report(tmp_path, monkeypatch, report)

    call = published["finish_calls"][0]
    assert (call["outcome"], call["reason"], call["summary"]) == ("completed", None, "итог задачи")


@pytest.mark.parametrize(("stop_reason", "partial"), PARTIAL_STOPS)
def test_publish_nonfatal_stops_remain_partial(tmp_path, monkeypatch, stop_reason, partial):
    report = make_report(stop_reason, partial=partial, summary="частичный итог")
    published = publish_report(tmp_path, monkeypatch, report)

    call = published["finish_calls"][0]
    assert (call["outcome"], call["reason"], call["summary"]) == ("partial", None, "частичный итог")


_PUBLISH_OUTCOMES = (
    ("finish", False, "completed"),
    ("finish", True, "partial"),
    ("stopped", True, "partial"),
    ("crash", True, "failed"),
    ("model_error", True, "failed"),
)


@pytest.mark.parametrize(("stop_reason", "partial", "expected_outcome"), _PUBLISH_OUTCOMES)
@pytest.mark.parametrize("summary", ["", "   \n\t", None])
def test_publish_whitespace_only_or_empty_summary_uses_fallback(
        tmp_path, monkeypatch, stop_reason, partial, expected_outcome, summary):
    report = make_report(stop_reason, partial=partial, summary=summary)
    published = publish_report(tmp_path, monkeypatch, report)

    call = published["finish_calls"][0]
    assert call["outcome"] == expected_outcome
    assert call["summary"] == "Результат без текста."
    assert call["summary"].strip()
    if expected_outcome == "failed":
        assert call["reason"] == FAILED_STOP_TEXT[stop_reason]
    else:
        assert call["reason"] is None


@pytest.mark.parametrize(("stop_reason", "partial", "expected_outcome"), _PUBLISH_OUTCOMES)
def test_publish_whitespace_padded_summary_beyond_limit_preserves_text(
        tmp_path, monkeypatch, stop_reason, partial, expected_outcome):
    report = make_report(stop_reason, partial=partial, summary=" " * 16005 + "boom")
    published = publish_report(tmp_path, monkeypatch, report)

    call = published["finish_calls"][0]
    assert call["outcome"] == expected_outcome
    assert call["summary"] == "boom"
    assert call["summary"].strip() and len(call["summary"]) <= 16000
    if expected_outcome == "failed":
        assert call["reason"] == "boom"
    else:
        assert call["reason"] is None


@pytest.mark.parametrize("stop_reason", FAILED_STOPS)
@pytest.mark.parametrize("padding", [" " * 1025, " \n\t" * 400])
def test_publish_whitespace_padded_failure_summary_yields_nonempty_bounded_reason(
        tmp_path, monkeypatch, stop_reason, padding):
    report = make_report(stop_reason, partial=True, summary=padding + "boom")
    published = publish_report(tmp_path, monkeypatch, report)

    call = published["finish_calls"][0]
    assert call["outcome"] == "failed"
    assert call["reason"] == "boom"
    assert call["summary"] == "boom"
    assert call["reason"].strip() and len(call["reason"]) <= 1024
