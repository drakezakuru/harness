"""S133-10: ревизии критериев приёмки — tool_result, steer, reviewer, finish и partial."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from sqwidix import acceptance as acc


def _board(emit: acc.EventSink | None = None) -> acc.AcceptanceBoard:
    return acc.AcceptanceBoard(
        [
            acc.Criterion("c-check", "pytest_acceptance", "check"),
            acc.Criterion("c-tool", "записать файл отчёта", "tool_result"),
            acc.Criterion("c-manual", "проверка владельцем", "manual"),
        ],
        emit=emit,
    )


def _close_all(board: acc.AcceptanceBoard) -> None:
    assert board.record_check("c-check", passed=True, check_id="pytest_acceptance")
    assert board.record_tool_result("c-tool", ok=True, step=7, action="write", evidence="report.json")
    assert board.confirm_manual("c-manual", evidence="владелец посмотрел")


def test_tool_result_closes_only_success_in_current_revision() -> None:
    board = _board()
    assert board.record_tool_result("c-tool", ok=False, step=1, action="write") is False
    assert board.get("c-tool").status == "open"
    assert board.record_tool_result("c-tool", ok=True, step=2, action="write", evidence="done") is True
    assert board.get("c-tool").status == "met"
    assert board.get("c-tool").revision == 0

    board.apply_steer()
    assert board.revision == 1
    assert board.get("c-tool").status == "open"
    # Поздний результат старой ревизии не закрывает критерий.
    assert board.record_tool_result(
        "c-tool", ok=True, step=3, action="write", evidence="late", revision=0
    ) is False
    assert board.get("c-tool").status == "open"
    assert board.record_tool_result(
        "c-tool", ok=True, step=4, action="write", evidence="current"
    ) is True
    assert board.get("c-tool").status == "met"
    assert board.get("c-tool").revision == 1


def test_model_text_never_closes_criteria() -> None:
    board = _board()
    blockers = board.observe_text("я всё сделал, критерии закрыты", step=5)
    assert set(blockers) == {"c-check", "c-tool", "c-manual"}
    assert board.report()["open"] == 3
    assert board.report()["met"] == 0
    evidence = board.get("c-tool").evidence
    assert evidence and evidence[-1].kind == "model_text"
    assert evidence[-1].ok is False


def test_check_requires_success_and_matching_check_id() -> None:
    board = _board()
    assert board.record_check("c-check", passed=True, check_id="other_check") is False
    assert board.get("c-check").status == "open"
    assert board.record_check("c-check", passed=False, check_id="pytest_acceptance") is False
    assert board.get("c-check").status == "open"
    assert board.record_check("c-check", passed=True, check_id="pytest_acceptance") is True
    assert board.get("c-check").status == "met"
    with pytest.raises(acc.AcceptanceError) as error:
        board.record_tool_result("c-check", ok=True)
    assert error.value.code == "criterion_kind_mismatch"


def test_contains_criterion_closes_with_any_successful_check() -> None:
    board = acc.AcceptanceBoard(
        [acc.Criterion("contains", "contains:permission_denied", "check")]
    )
    assert board.record_check("contains", passed=True, check_id="pytest_permissions") is True
    assert board.get("contains").status == "met"


def test_evidence_is_redacted_and_keeps_step_action_revision() -> None:
    board = _board()
    token = "sk-" + "A" * 24
    assert board.record_tool_result(
        "c-tool", ok=True, step=9, action="write", evidence=f"wrote {token}"
    ) is True
    evidence = board.get("c-tool").evidence[-1]
    assert token not in evidence.summary
    assert "секрет вырезан" in evidence.summary
    assert (evidence.step, evidence.action, evidence.revision) == (9, "write", 0)


def test_steer_reopens_non_manual_and_keeps_manual_met() -> None:
    board = _board()
    _close_all(board)
    assert board.report()["met"] == 3
    revision = board.apply_steer(reason="owner")
    assert revision == 1
    assert board.get("c-check").status == "open"
    assert board.get("c-tool").status == "open"
    assert board.get("c-manual").status == "met"
    assert board.get("c-manual").revision == 0
    names = [name for name, _ in board.events]
    assert "acceptance.revision" in names
    payload = [payload for name, payload in board.events if name == "acceptance.revision"][-1]
    assert payload["reason"] == "steer"
    assert payload["detail"] == "owner"
    assert set(payload["reopened"]) >= {"c-check", "c-tool"}


@dataclass
class _Report:
    role: str
    verdict: str
    findings: object


def test_reviewer_bumps_only_on_fail_with_findings() -> None:
    board = _board()
    assert board.apply_reviewer(_Report("reviewer", "pass", [])) is False
    assert board.revision == 0
    assert board.apply_reviewer({"role": "reviewer", "verdict": "pass", "findings": [{"x": 1}]}) is False
    assert board.revision == 0
    assert board.apply_reviewer(_Report("reviewer", "fail", [])) is False
    assert board.revision == 0
    assert board.apply_reviewer(_Report("implementer", "fail", ["problem"])) is False
    assert board.revision == 0
    assert board.apply_reviewer(_Report("reviewer", "fail", ["problem"])) is True
    assert board.revision == 1
    assert board.get("c-tool").status == "open"
    assert board.get("c-manual").status == "open"


def test_reviewer_reads_child_report_payload() -> None:
    board = _board()
    report = SimpleNamespace(
        role="reviewer",
        report={"verdict": "fail", "findings": [{"id": "f-1", "text": "нет теста"}]},
    )
    assert board.apply_reviewer(report) is True
    assert board.revision == 1


def test_finish_blocked_lists_required_criteria_and_emits_event() -> None:
    events: list[tuple[str, dict[str, object]]] = []
    board = acc.AcceptanceBoard(
        [
            acc.Criterion("required-open", "нужен тест", "check"),
            acc.Criterion("optional-open", "пожелание", "manual", required=False),
        ],
        emit=lambda name, payload: events.append((name, dict(payload))),
    )
    gate = board.finish_gate()
    assert gate.allowed is False
    assert gate.blocker_ids == ("required-open",)
    assert "required-open" in gate.observation
    assert "finish заблокирован" in gate.observation
    assert "нужно —" in gate.observation
    assert [name for name, _ in events].count("acceptance.finish_blocked") == 1
    assert board.detail()["status"] == "partial"


def test_finish_allowed_only_when_required_criteria_met() -> None:
    board = _board()
    _close_all(board)
    gate = board.finish_gate()
    assert gate.allowed is True
    assert gate.blockers == ()
    assert board.report() == {"revision": 0, "met": 3, "open": 0, "blocked": 0}
    assert board.detail()["status"] == "complete"
    assert board.detail()["criteria"][0]["status"] == "met"


def test_budget_exhaustion_reports_partial_with_open_criteria() -> None:
    board = _board()
    assert board.record_check("c-check", passed=True, check_id="pytest_acceptance") is True
    # Шаги/время кончились: finish невозможен, критерии остаются в отчёте.
    gate = board.finish_gate()
    report = board.report()
    detail = board.detail()
    assert gate.allowed is False
    assert detail["status"] == "partial"
    assert report["open"] == 2
    assert report["met"] == 1
    assert set(detail["blockers"]) == {"c-tool", "c-manual"}


def test_blocked_criterion_blocks_finish_and_unblock_restores() -> None:
    board = _board()
    board.mark_blocked("c-tool", "нет доступа к инструменту")
    gate = board.finish_gate()
    assert gate.blocker_ids == ("c-check", "c-tool", "c-manual")
    assert board.report()["blocked"] == 1
    board.unblock("c-tool")
    assert board.get("c-tool").status == "open"
    assert board.record_tool_result("c-tool", ok=True, step=1, action="write") is True


def test_events_for_opened_closed_and_finish_blocked() -> None:
    events: list[str] = []
    board = _board(emit=lambda name, payload: events.append(name))
    assert events.count("acceptance.opened") == 3
    assert board.record_tool_result("c-tool", ok=True, step=1, action="write")
    assert events[-1] == "acceptance.closed"
    board.finish_gate()
    assert events[-1] == "acceptance.finish_blocked"


def test_state_roundtrip_keeps_revision_and_statuses() -> None:
    board = _board()
    assert board.record_check("c-check", passed=True, check_id="pytest_acceptance")
    board.apply_steer()
    restored = acc.AcceptanceBoard.from_dict(board.to_dict())
    assert restored.revision == board.revision == 1
    assert restored.to_dict() == board.to_dict()
    assert restored.report() == board.report()
    assert restored.get("c-check").status == "open"


def test_duplicate_and_invalid_criteria_are_rejected() -> None:
    with pytest.raises(acc.AcceptanceError) as error:
        acc.AcceptanceBoard(
            [acc.Criterion("same", "a", "manual"), acc.Criterion("same", "b", "manual")]
        )
    assert error.value.code == "duplicate_criterion"
    with pytest.raises(acc.AcceptanceError) as error:
        acc.Criterion("bad", "x", "unknown")
    assert error.value.code == "invalid_criterion"
    with pytest.raises(acc.AcceptanceError) as error:
        acc.Criterion("bad", "x", "manual", status="done")
    assert error.value.code == "invalid_criterion"
    board = _board()
    with pytest.raises(acc.AcceptanceError) as error:
        board.get("missing")
    assert error.value.code == "unknown_criterion"
