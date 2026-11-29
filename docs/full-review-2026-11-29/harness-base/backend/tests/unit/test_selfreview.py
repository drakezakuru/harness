from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from swarmdeck.services.selfreview import (
    MAX_SUGGESTIONS,
    MIN_SUGGESTIONS,
    CostLine,
    SelfReviewSnapshot,
    TaskIssue,
    build_suggestions,
    classify_reason,
    ensure_min_suggestions,
    reason_lines,
    render_report,
    snapshot_from_mapping,
    snapshot_to_mapping,
)

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def _issue(
    suffix: str,
    *,
    state: str = "failed",
    role: str = "coder",
    reason: str = "Timeout after 600s",
    cost: str = "0.25",
) -> TaskIssue:
    return TaskIssue(
        task_id=f"00000000-0000-0000-0000-0000000000{suffix}",
        role=role,
        state=state,
        goal=f"Задача {suffix}",
        reason=reason,
        cost_usd=Decimal(cost),
        updated_at=NOW - timedelta(hours=2),
    )


def _snapshot(**kwargs) -> SelfReviewSnapshot:
    base = dict(
        since=NOW - timedelta(days=7),
        until=NOW,
        generated_at=NOW,
        tasks_created=10,
        tasks_done=6,
        failed=(_issue("01"), _issue("02", reason="429 rate limit"), _issue("03", reason="401 unauthorized")),
        cancelled=(_issue("04", state="cancelled", role="finder", reason="Отменено владельцем.", cost="0.05"),),
        runs={"completed": 8, "failed": 3, "cancelled": 1},
        total_cost_usd=Decimal("3.50"),
        failed_cost_usd=Decimal("0.75"),
        cancelled_cost_usd=Decimal("0.05"),
        pending_liability_usd=Decimal("0.10"),
        unknown_cost_calls=1,
        cost_by_model=(CostLine(key="model-a", cost_usd=Decimal("2.80"), calls=20),),
        cost_by_role=(CostLine(key="coder", cost_usd=Decimal("2.00"), calls=12),),
        cost_by_service=(CostLine(key="gateway", cost_usd=Decimal("3.50"), calls=30),),
        source="test",
    )
    base.update(kwargs)
    return SelfReviewSnapshot(**base)


def test_classify_reason_known_and_fallback() -> None:
    assert classify_reason("Timeout after 600s") == "Таймаут/зависание"
    assert classify_reason("429 too many requests") == "Лимит/квота"
    assert classify_reason("401 Unauthorized") == "Ключ/авторизация"
    assert classify_reason("Бюджет исчерпан") == "Бюджет/деньги"
    assert classify_reason("network unreachable: DNS timeout") == "Сеть/DNS"
    assert classify_reason("connection reset by peer") == "Сеть/DNS"
    assert classify_reason("Отменено владельцем.") == "Отменено владельцем/системой"
    assert classify_reason("") == "Причина не указана"
    assert classify_reason("странная ошибка без ключевых слов") == "Прочее"


def test_reason_lines_group_and_keep_samples() -> None:
    lines = reason_lines(_snapshot())
    labels = {line.label: line for line in lines}
    assert labels["Таймаут/зависание"].count == 1
    assert labels["Лимит/квота"].count == 1
    assert labels["Ключ/авторизация"].count == 1
    assert labels["Отменено владельцем/системой"].count == 1
    assert labels["Таймаут/зависание"].samples == ("Timeout after 600s",)


def test_report_contains_summary_reasons_and_suggestions() -> None:
    report = render_report(_snapshot())
    assert "# Self-review роя за неделю" in report
    assert "## Причины" in report
    assert "## Failed" in report
    assert "## Cancelled" in report
    assert "## Стоимость" in report
    assert "## Предложения (3–5)" in report
    assert "Timeout after 600s" in report
    assert "Отменено владельцем." in report
    assert "$3.50" in report
    assert "$0.75" in report
    numbers = re.findall(r"^(\d+)\. \*\*", report, flags=re.MULTILINE)
    assert MIN_SUGGESTIONS <= len(numbers) <= MAX_SUGGESTIONS
    assert numbers == [str(index) for index in range(1, len(numbers) + 1)]


def test_empty_week_still_has_three_suggestions() -> None:
    snapshot = _snapshot(
        tasks_created=0,
        tasks_done=0,
        failed=(),
        cancelled=(),
        runs={},
        total_cost_usd=Decimal("0"),
        failed_cost_usd=Decimal("0"),
        cancelled_cost_usd=Decimal("0"),
        pending_liability_usd=Decimal("0"),
        unknown_cost_calls=0,
        cost_by_model=(),
        cost_by_role=(),
        cost_by_service=(),
    )
    report = render_report(snapshot)
    assert "Причин для разбора нет" in report
    assert "Failed-задач за окно нет" in report
    numbers = re.findall(r"^(\d+)\. \*\*", report, flags=re.MULTILINE)
    assert MIN_SUGGESTIONS <= len(numbers) <= MAX_SUGGESTIONS
    assert build_suggestions(snapshot)
    assert len(ensure_min_suggestions((), snapshot)) >= MIN_SUGGESTIONS


def test_failed_cost_concentration_produces_suggestion() -> None:
    snapshot = _snapshot(
        failed=(_issue("01"),),
        cancelled=(),
        failed_cost_usd=Decimal("3.00"),
        total_cost_usd=Decimal("3.50"),
        unknown_cost_calls=0,
        pending_liability_usd=Decimal("0"),
    )
    keys = {item.key for item in build_suggestions(snapshot)}
    assert "failed_cost" in keys
    assert "model_concentration" in keys


def test_cancellation_rate_suggestion() -> None:
    snapshot = _snapshot(
        tasks_done=2,
        failed=(),
        cancelled=tuple(_issue(f"{index:02d}", state="cancelled", reason="Отменено владельцем.") for index in range(8)),
        failed_cost_usd=Decimal("0"),
        cancelled_cost_usd=Decimal("0.40"),
    )
    keys = {item.key for item in build_suggestions(snapshot)}
    assert "cancellations" in keys
    assert snapshot.cancellation_rate > 0.3


def test_report_redacts_secret_like_text() -> None:
    secret = "api_key=" + "sk-" + "x" * 24
    snapshot = _snapshot(failed=(_issue("01", reason=secret),))
    report = render_report(snapshot)
    assert secret not in report
    assert "redacted" in report


def test_snapshot_mapping_roundtrip() -> None:
    snapshot = _snapshot()
    restored = snapshot_from_mapping(snapshot_to_mapping(snapshot), source="test")
    assert restored.failed == snapshot.failed
    assert restored.cancelled == snapshot.cancelled
    assert restored.total_cost_usd == snapshot.total_cost_usd
    assert restored.runs == snapshot.runs
    assert restored.cost_by_model == snapshot.cost_by_model
    assert restored.since == snapshot.since
    assert restored.until == snapshot.until