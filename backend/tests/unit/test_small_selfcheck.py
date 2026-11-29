"""L10-SMALL-QUALITY: шаг verify перед финалом малого агента, структурный отчёт и таксономия провалов.

Приёмка: перед завершением результат проверяется по критериям задачи; не выполнено — partial с причиной,
не success. У каждого partial/failed есть причина и категория (validation/tool/timeout/unknown),
категория видна в журнале. Сценарий из 10 малых задач: доля partial/failed с причиной = 100%.
"""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from swarmdeck.agents.actions import ActionError, parse_action
from swarmdeck.agents.loop import ToolUnknown, run_agent
from swarmdeck.agents.selfcheck import (
    FAILURE_KINDS,
    SelfCheckError,
    classify_failure,
    failure_kind_marker,
    forced_kind,
    kind_from_limitations,
    render_self_check,
    validate_self_check,
    verify_outcome,
)
from swarmdeck.testing.reports import GOOD_SELF_CHECK
from tests.unit.test_agent_loop import ID1, ID2, Port, bootstrap, j


class EventPort(Port):
    """Порт с журналом шагов: события record_event и итог finish видны тесту."""

    def __init__(self, replies, **kw):
        super().__init__(replies, **kw)
        self.events = []

    async def record_event(self, kind, payload):
        self.events.append((kind, dict(payload)))


def unmet(**over):
    check = {
        "criteria": ["условия найдены и подтверждены"],
        "done": ["страница открыта"],
        "verified_by": ["fetch"],
        "failed": ["квота не подтверждена"],
        "next_step": "открыть страницу лимитов",
        "met": False,
        "reason": "квота не подтверждена цитатой",
        "failure_kind": "validation",
    }
    check.update(over)
    return check


def kind_of(limitations):
    return kind_from_limitations(limitations)


# --- таксономия провалов -------------------------------------------------------------


def test_failure_taxonomy_is_closed_and_unknown_is_the_honest_fallback():
    assert FAILURE_KINDS == ("validation", "tool", "timeout", "unknown")
    assert classify_failure("step_limit") == "timeout"
    assert classify_failure("timeout") == "timeout"
    assert classify_failure("model_protocol") == "validation"
    assert classify_failure("checkpoint_invalid: json") == "validation"
    assert classify_failure("verify_missing") == "validation"
    assert classify_failure("operation_unknown") == "unknown"
    assert classify_failure("executor_error") == "unknown"
    assert classify_failure("что-то небывалое") == "unknown"
    assert classify_failure(None) == "unknown"


def test_kind_is_read_from_the_result_limitations_for_the_autopilot():
    assert kind_from_limitations(["квота не подтверждена", failure_kind_marker("tool")]) == "tool"
    assert kind_from_limitations(["step_limit"]) == "timeout"
    assert kind_from_limitations(["failure_kind=не-категория"]) is None
    assert kind_from_limitations([]) is None
    # серверную причину модель не переклассифицирует: лимит шагов — timeout, даже если модель написала tool
    assert forced_kind(["step_limit", failure_kind_marker("tool")]) == "timeout"
    assert forced_kind([failure_kind_marker("tool")]) is None


# --- контракт самопроверки -----------------------------------------------------------


def test_self_check_is_strict_and_compact():
    check = validate_self_check(GOOD_SELF_CHECK)
    assert check["met"] is True and check["criteria"] == ["условия найдены и подтверждены"]
    text = render_self_check(check)
    for section in ("Сделано:", "Проверено:", "Не вышло:", "Следующий шаг:"):
        assert section in text
    assert len(text) < 1000  # без простыней
    for bad in (
        None, [], "текст",
        {**GOOD_SELF_CHECK, "extra": 1},
        {**GOOD_SELF_CHECK, "criteria": []},
        {**GOOD_SELF_CHECK, "criteria": ["x"] * 7},
        {**GOOD_SELF_CHECK, "criteria": ["я" * 201]},
        {**GOOD_SELF_CHECK, "done": "строка"},
        {**GOOD_SELF_CHECK, "verified_by": ["я" * 161]},
        {**GOOD_SELF_CHECK, "failed": [1]},
        {**GOOD_SELF_CHECK, "next_step": None},
        {**GOOD_SELF_CHECK, "met": "true"},
        {**GOOD_SELF_CHECK, "met": False},  # без reason и failure_kind
        {**GOOD_SELF_CHECK, "met": False, "reason": "причина"},  # без категории
        {**GOOD_SELF_CHECK, "met": False, "reason": "причина", "failure_kind": "network"},
        {**GOOD_SELF_CHECK, "reason": "я" * 301},
    ):
        with pytest.raises(SelfCheckError):
            validate_self_check(bad)
    assert validate_self_check(unmet())["failure_kind"] == "validation"


def test_verify_downgrades_unmet_and_unverified_success_to_partial_with_a_reason():
    assert verify_outcome("completed", validate_self_check(GOOD_SELF_CHECK)) == ("completed", None, None)
    outcome, reason, kind = verify_outcome("completed", validate_self_check(unmet(failure_kind="tool")))
    assert outcome == "partial" and reason == "квота не подтверждена цитатой" and kind == "tool"
    outcome, reason, kind = verify_outcome("completed", validate_self_check({**GOOD_SELF_CHECK, "verified_by": []}))
    assert outcome == "partial" and reason and kind == "validation"
    outcome, reason, kind = verify_outcome("failed", validate_self_check(unmet(failure_kind="timeout")))
    assert outcome == "failed" and reason and kind == "timeout"


def test_self_check_must_be_an_object_in_the_action_protocol():
    assert parse_action(j(action="finish", outcome="completed", summary="s", self_check=GOOD_SELF_CHECK)).self_check == GOOD_SELF_CHECK
    with pytest.raises(ActionError):
        parse_action(j(action="finish", outcome="completed", summary="s", self_check="текст"))


# --- шаг verify в цикле ---------------------------------------------------------------


async def test_finish_without_self_check_rereads_the_requirement_and_then_completes():
    port = EventPort([
        j(action="finish", outcome="completed", summary="готово"),
        j(action="finish", outcome="completed", summary="готово", self_check=GOOD_SELF_CHECK),
    ])
    result = await run_agent(bootstrap(goal="найти тарифы Acme"), "П", port)
    assert result.status == "finished" and port.finished[0] == "completed" and port.chats == 2
    verify_messages = [m["content"] for m in port.last_messages if "Шаг verify" in m["content"]]
    assert len(verify_messages) == 1 and "найти тарифы Acme" in verify_messages[0]  # требование перечитано
    assert "Самопроверка: критерии выполнены" in port.finished[1]
    verify_events = [payload for kind, payload in port.events if kind == "verify"]
    assert len(verify_events) == 1 and verify_events[0]["met"] == "true" and verify_events[0]["status"] == "completed"


async def test_a_second_finish_without_self_check_is_partial_with_a_reason_not_success():
    port = EventPort([j(action="finish", outcome="completed", summary="готово")] * 2)
    result = await run_agent(bootstrap(), "П", port)
    assert result.status == "finished" and port.finished[0] == "partial"
    assert any("verify_missing" in item for item in port.finished[2])
    assert kind_of(port.finished[2]) == "validation"
    assert [p for k, p in port.events if k == "verify"][0]["failure_kind"] == "validation"


async def test_unmet_criteria_downgrade_completed_to_partial_with_reason_and_kind():
    port = EventPort([j(action="finish", outcome="completed", summary="готово", self_check=unmet(failure_kind="tool"))])
    result = await run_agent(bootstrap(), "П", port)
    assert result.status == "finished" and port.finished[0] == "partial"
    assert any("квота не подтверждена цитатой" in item for item in port.finished[2])
    assert kind_of(port.finished[2]) == "tool"
    summary = port.finished[1]
    for section in ("Сделано:", "Проверено:", "Не вышло:", "Следующий шаг:", "Причина:", "Категория провала: tool"):
        assert section in summary
    verify = [p for k, p in port.events if k == "verify"][0]
    assert verify["met"] == "false" and verify["failure_kind"] == "tool" and verify["status"] == "partial"


async def test_a_broken_self_check_goes_back_to_the_model_and_a_fixed_one_completes():
    port = EventPort([
        j(action="finish", outcome="completed", summary="готово", self_check={**GOOD_SELF_CHECK, "met": "да"}),
        j(action="finish", outcome="completed", summary="готово", self_check=GOOD_SELF_CHECK),
    ])
    result = await run_agent(bootstrap(), "П", port)
    assert result.status == "finished" and port.finished[0] == "completed" and port.chats == 2
    assert any("Итог отклонён" in m["content"] and "self_check" in m["content"] for m in port.last_messages)


async def test_partial_and_failed_without_a_reason_get_one_and_a_kind():
    port = EventPort([j(action="finish", outcome="partial", summary="частично")])
    await run_agent(bootstrap(), "П", port)
    assert port.finished[0] == "partial"
    assert any("no_reason" in item for item in port.finished[2]) and kind_of(port.finished[2]) == "validation"
    # у failed причина есть по контракту — summary; категория всё равно назначается
    port = EventPort([j(action="finish", outcome="failed", summary="сеть недоступна")])
    await run_agent(bootstrap(), "П", port)
    assert port.finished[0] == "failed" and port.finished[1] == "сеть недоступна"
    assert not any("no_reason" in item for item in port.finished[2]) and kind_of(port.finished[2]) == "unknown"
    port = EventPort([j(action="finish", outcome="partial", summary="s", limitations=["источник недоступен"], self_check=unmet(failure_kind="tool"))])
    await run_agent(bootstrap(), "П", port)
    assert port.finished[0] == "partial" and kind_of(port.finished[2]) == "tool"


async def test_server_failures_carry_their_taxonomy_kind():
    port = EventPort([j(action="search", query="q")] * 4)
    result = await run_agent(bootstrap(), "П", port, max_steps=3)
    assert result.detail == "step_limit" and port.finished[0] == "partial"
    assert kind_of(port.finished[2]) == "timeout"
    assert [p for k, p in port.events if k == "verify"][0]["failure_kind"] == "timeout"
    port = EventPort(["a", "b", "c", "d", "e"])
    assert (await run_agent(bootstrap(), "П", port)).status == "failed"
    assert kind_of(port.finished[2]) == "validation"
    port = EventPort([j(action="fetch", url="https://a.example/")], tools={"fetch": ToolUnknown("op-9")})
    result = await run_agent(bootstrap(), "П", port)
    assert result.detail == "operation_unknown"
    terminal = [p for k, p in port.events if k == "step_result" and p.get("failure_kind")]
    assert terminal[-1]["failure_kind"] == "unknown" and terminal[-1]["detail"] == "operation_unknown"


async def test_the_reviewer_review_is_its_verify_and_needs_no_self_check():
    caps = ["task.control", "tools.fetch", "llm.free", "review.template"]
    port = EventPort([j(action="finish", outcome="completed", summary="x", review={"verdict": "accept", "remarks": []})])
    result = await run_agent(bootstrap(role="reviewer", capabilities=caps), "П", port)
    assert result.status == "finished" and port.finished[0] == "completed"
    assert [p for k, p in port.events if k == "verify"][0]["met"] == "true"


async def test_the_step_limit_final_turn_stays_partial_even_with_a_met_self_check():
    port = EventPort([j(action="search", query="q")] * 3 + [j(action="finish", outcome="completed", summary="итог", self_check=GOOD_SELF_CHECK)])
    result = await run_agent(bootstrap(), "П", port, max_steps=3)
    assert result.detail == "step_limit" and port.finished[0] == "partial"
    assert "step_limit" in port.finished[2] and kind_of(port.finished[2]) == "timeout"


# --- журнал и автопилот ---------------------------------------------------------------


async def test_the_journal_sees_the_verify_step_and_the_failure_kind(monkeypatch):
    from swarmdeck.agents.journaling import JournalingPort

    entries, events = [], []

    @asynccontextmanager
    async def fake_tx(_sm, **_kw):
        yield object()

    async def fake_create(_s, *, task_id, run_id):
        return SimpleNamespace(session_id=str(uuid.uuid4()))

    async def fake_append(_s, _sid, *, kind, summary, **_kw):
        entries.append((kind, summary))

    async def fake_finish(_s, _sid):
        return None

    async def fake_next_seq(_s, _t):
        return 1

    async def fake_event(_s, *, task_id, seq, kind, run_id, session_id, tool, summary, payload):
        events.append((kind, summary, payload))
        return True

    monkeypatch.setattr("swarmdeck.agents.journaling.transaction", fake_tx)
    monkeypatch.setattr("swarmdeck.services.journal.create_session_run", fake_create)
    monkeypatch.setattr("swarmdeck.services.journal.append_entry", fake_append)
    monkeypatch.setattr("swarmdeck.services.journal.finish_session_from_task", fake_finish)
    monkeypatch.setattr("swarmdeck.services.agent_events.enabled", lambda: True)
    monkeypatch.setattr("swarmdeck.services.agent_events.next_seq", fake_next_seq)
    monkeypatch.setattr("swarmdeck.services.agent_events.append", fake_event)

    inner = EventPort([j(action="finish", outcome="completed", summary="готово", self_check=unmet(failure_kind="tool"))])
    wrapped = JournalingPort(inner, object(), task_id=uuid.UUID(ID1), run_id=uuid.UUID(ID2))  # type: ignore[arg-type]
    result = await run_agent(bootstrap(), "П", wrapped)
    assert result.status == "finished" and inner.finished[0] == "partial"
    assert any(kind == "decision" and "verify" in summary and "Finish:partial" in summary for kind, summary in entries)
    assert any(kind == "decision" and "завершение: partial (tool)" in summary for kind, summary in entries)
    status_events = [payload for kind, _summary, payload in events if kind == "status"]
    assert status_events and status_events[-1]["outcome"] == "partial" and status_events[-1]["failure_kind"] == "tool"
    step_events = [payload for kind, _summary, payload in events if kind == "step"]
    assert any(payload.get("failure_kind") == "tool" and payload.get("met") == "false" for payload in step_events)


# --- сценарий: 10 малых задач, доля partial/failed с причиной = 100% ------------------


def _scenario_tasks():
    """10 малых задач с разными исходами: успех, непройденная проверка, провалы инструментов/таймаута/протокола."""
    good = j(action="finish", outcome="completed", summary="готово", self_check=GOOD_SELF_CHECK)
    return [
        ("успех с самопроверкой", EventPort([good]), {}),
        ("критерии не выполнены", EventPort([j(action="finish", outcome="completed", summary="готово", self_check=unmet(failure_kind="tool"))]), {}),
        ("агент уклонился от проверки", EventPort([j(action="finish", outcome="completed", summary="готово")] * 2), {}),
        ("partial с причиной", EventPort([j(action="finish", outcome="partial", summary="s", limitations=["источник недоступен"])]), {}),
        ("partial без причины", EventPort([j(action="finish", outcome="partial", summary="s")]), {}),
        ("провал инструмента", EventPort([j(action="finish", outcome="failed", summary="инструмент отказал", self_check=unmet(failure_kind="tool"))]), {}),
        ("лимит шагов", EventPort([j(action="search", query="q")] * 4), {"max_steps": 3}),
        ("протокол модели", EventPort(["a", "b", "c", "d", "e"]), {}),
        ("битый чекпоинт", EventPort([good]), {"checkpoint": b"not json"}),
        ("успех без проверки", EventPort([j(action="finish", outcome="completed", summary="готово", self_check={**GOOD_SELF_CHECK, "verified_by": []})]), {}),
    ]


async def test_ten_small_tasks_every_partial_or_failed_has_a_reason_and_a_kind():
    total = len(_scenario_tasks())
    assert total == 10
    failures_with_reason = 0
    failures = 0
    for name, port, kw in _scenario_tasks():
        if "checkpoint" in kw:
            port.checkpoints["ck"] = kw.pop("checkpoint")
            boot = bootstrap().model_copy(update={"checkpoint_artifact_id": "ck"})
        else:
            boot = bootstrap()
        result = await run_agent(boot, "П", port, **kw)
        assert result.status in ("finished", "failed"), name
        outcome, _summary, limitations = port.finished
        if outcome in ("partial", "failed"):
            failures += 1
            reason = [item for item in limitations if not item.startswith("failure_kind=")]
            kind = kind_of(limitations)
            assert reason, f"{name}: провал без причины"
            assert kind in FAILURE_KINDS, f"{name}: провал без категории"
            verify = [payload for k, payload in port.events if k == "verify"]
            terminal = [payload for k, payload in port.events if k == "step_result" and payload.get("failure_kind")]
            if port.events:  # провал до первого шага (битый чекпоинт, протокол) не создаёт записей шагов: категория уносится в итоге
                assert verify or terminal, f"{name}: таксономия не видна в журнале"
            failures_with_reason += 1
        else:
            assert outcome == "completed", name
            assert [payload for k, payload in port.events if k == "verify"][0]["met"] == "true", name
    assert failures == 9  # одна задача из десяти — честный успех
    assert failures_with_reason / failures == 1.0  # доля partial/failed с причиной = 100%
