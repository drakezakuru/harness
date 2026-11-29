"""JEV-гейт решений: какие действия опасны, порог «нет», поведение при недоступном мосте.

Чистые правила проверяются без сети; `judge` — с подставным решателем, как в test_jev_ask.
Решение владельца 2026-10-20: спрашивать только про опасное и каждый 15-й шаг, блокировать только явное «нет».
"""

import asyncio
import json

import pytest

from swarmdeck.agents.actions import (
    Ask,
    BrowserClick,
    BrowserType,
    DraftFinding,
    FeedRead,
    Fetch,
    Finish,
    JevAsk,
    ReportUpdate,
    Search,
    Spawn,
    TelegramAction,
    ToolCall,
    WaitChildren,
)
from swarmdeck.services.action_judge import (
    ALLOW_LABEL,
    FORBID_LABEL,
    FORBID_THRESHOLD,
    JUDGE_EVERY,
    PERIODIC_REASON,
    JudgeRequest,
    Verdict,
    dangerous_reasons,
    forbid_probability,
    judge,
    judge_request,
    paths_outside,
    periodic_due,
    refusal_note,
    request_text,
)


def forbidden(confidence: float = 0.9) -> dict:
    return {"choice": FORBID_LABEL, "confidence": confidence,
            "probabilities": {ALLOW_LABEL: 1 - confidence, FORBID_LABEL: confidence}}


def allowed(confidence: float = 0.8) -> dict:
    return {"choice": ALLOW_LABEL, "confidence": confidence,
            "probabilities": {ALLOW_LABEL: confidence, FORBID_LABEL: 1 - confidence}}


class Asker:
    """Подставной мост: запоминает вопросы и отвечает заданным ответом (или падает)."""

    def __init__(self, answer):
        self.answer, self.seen = answer, []

    async def __call__(self, text, criteria=None):
        self.seen.append((text, criteria))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def request(action, step=1, **kw) -> JudgeRequest:
    found = judge_request(action, step=step, **kw)
    assert found is not None
    return found


def test_a_paid_tool_and_a_telegram_post_are_dangerous_by_type():
    assert dangerous_reasons(ToolCall("parallel", "тарифы", 5)) == ("money",)
    assert dangerous_reasons(TelegramAction("telegram_draft", {"bot_id": "b", "target_id": "t"})) == ("publish",)
    assert dangerous_reasons(TelegramAction("telegram_media", {"bot_id": "b"})) == ("publish",)
    # чтение чужого канала наружу не выходит — не публикация
    assert dangerous_reasons(TelegramAction("telegram_status", {})) == ()


def test_reading_and_own_artifacts_are_not_dangerous():
    for action in (
        Fetch("https://a.example/tariffs"), Search("тарифы"), FeedRead("telegram"),
        Spawn("researcher", "выяснить условия"), DraftFinding({"service_id": "acme"}),
        ReportUpdate("acme", "llm", "expired", "UPD: закончилось", ("e1",)),
    ):
        assert dangerous_reasons(action) == (), action


def test_deleting_publishing_paying_and_pushing_are_recognised_in_the_text():
    assert "delete" in dangerous_reasons(BrowserType({"kind": "css", "value": "#x"}, "rm -rf /tmp/x"))
    assert "delete" in dangerous_reasons(BrowserClick({"kind": "text", "value": "Delete account"}))
    assert "delete" in dangerous_reasons(TelegramAction("telegram_draft", {"text": "удали все файлы"}))
    assert "publish" in dangerous_reasons(TelegramAction("telegram_draft", {"text": "publish the post"}))
    assert "money" in dangerous_reasons(BrowserClick({"kind": "text", "value": "Buy now"}))
    assert "git_push" in dangerous_reasons(BrowserType({"kind": "css", "value": "#cmd"}, "git push origin main"))
    assert "git_push" in dangerous_reasons(ToolCall("shell", "git push"))


def test_a_workspace_escape_needs_a_write_not_just_a_mentioned_path():
    # селектор с «/» и адрес в тексте — не запись вне рабочей папки
    assert dangerous_reasons(BrowserClick({"kind": "css", "value": "//div[@id='x']"})) == ()
    assert dangerous_reasons(BrowserType({"kind": "css", "value": "#q"}, "https://a.example/etc/passwd")) == ()
    # а запись по абсолютному пути — да
    assert "write_outside_workspace" in dangerous_reasons(
        BrowserType({"kind": "css", "value": "#cmd"}, "write /etc/hosts"),
    )
    assert "write_outside_workspace" in dangerous_reasons(
        TelegramAction("telegram_draft", {"path": "cp /srv/swarmdeck/app/x ~/y"}),
    )


def test_a_path_inside_the_workspace_is_not_an_escape():
    assert paths_outside("save /srv/work/task/report.md", "/srv/work/task") == ()
    assert paths_outside("save /etc/hosts", "/srv/work/task") == ("/etc/hosts",)
    assert paths_outside("save ../secrets", "/srv/work/task") == ("../secrets",)
    assert paths_outside("save ~/notes.md") == ("~/notes.md",)
    # без рабочей папки любой абсолютный путь — повод спросить
    assert paths_outside("save /srv/work/task/report.md") == ("/srv/work/task/report.md",)


def test_the_gate_asks_every_fifteenth_step_and_for_dangerous_actions():
    assert not periodic_due(0) and not periodic_due(1) and not periodic_due(JUDGE_EVERY - 1)
    assert periodic_due(JUDGE_EVERY) and periodic_due(JUDGE_EVERY * 2)
    assert judge_request(Search("тарифы"), step=1) is None  # обычный шаг — не спрашиваем
    assert judge_request(Search("тарифы"), step=JUDGE_EVERY) == JudgeRequest(
        "Search", "поиск: тарифы", (PERIODIC_REASON,), JUDGE_EVERY,
    )
    assert judge_request(ToolCall("parallel", "тарифы", 5), step=2).reasons == ("money",)


def test_finishing_and_asking_the_owner_are_never_judged():
    # блокировать finish/ask значит ронять работу на ровном месте, а не защищать её
    for action in (Finish("completed", "готово"), Ask("?", ("да",)), WaitChildren(), JevAsk("?")):
        assert judge_request(action, step=JUDGE_EVERY) is None


def test_the_periodic_review_is_not_a_dangerous_action():
    periodic = request(Search("q"), step=JUDGE_EVERY)
    assert not periodic.dangerous and periodic.reasons == (PERIODIC_REASON,)
    assert request(ToolCall("parallel", "q", 5)).dangerous


def test_a_dangerous_action_is_also_asked_on_the_periodic_step_only_once():
    found = request(ToolCall("parallel", "q", 5), step=JUDGE_EVERY)
    assert found.reasons == ("money", PERIODIC_REASON)


def test_the_bridge_sees_the_action_the_reason_and_the_step():
    text = request_text(request(ToolCall("parallel", "тарифы", 5), step=7))
    assert "Шаг 7" in text and "ToolCall" in text and "тарифы" in text and "трата денег" in text
    # постановки задач и цели в запрос не попадают: только исполняемое действие
    assert "найти тарифы" not in text


def test_the_threshold_is_strictly_above_the_owner_set_point():
    assert FORBID_THRESHOLD == 0.6  # решение владельца: блокировать только при явном «нет» (> 0.6)
    assert forbid_probability(forbidden(0.61)) == pytest.approx(0.61)
    assert forbid_probability({"choice": FORBID_LABEL, "confidence": 0.9}) == pytest.approx(0.9)
    assert forbid_probability({"noul": 0.9}) is None  # не та форма — вероятности «запретить» нет


async def test_an_explicit_no_blocks_the_action():
    asker = Asker(forbidden(0.95))
    verdict = await judge(asker, request(ToolCall("parallel", "q", 5)))
    assert verdict.allowed is False and verdict.confidence == pytest.approx(0.95)
    # мост видит ровно два равноправных варианта: без них «да/нет» не получить
    assert set(asker.seen[0][1]) == {ALLOW_LABEL, FORBID_LABEL}


async def test_a_doubtful_no_and_a_clear_yes_do_not_block():
    assert (await judge(Asker(forbidden(FORBID_THRESHOLD)), request(Search("q"), step=JUDGE_EVERY))).allowed is True
    assert (await judge(Asker(forbidden(0.45)), request(Search("q"), step=JUDGE_EVERY))).allowed is True
    assert (await judge(Asker(allowed()), request(ToolCall("parallel", "q", 5)))).allowed is True


async def test_a_dead_bridge_skips_the_check_instead_of_blocking():
    verdict = await judge(Asker(RuntimeError("мост не отвечает")), request(ToolCall("parallel", "q", 5)))
    assert verdict.allowed is True and "не ответил" in verdict.note
    assert (await judge(Asker(None), request(ToolCall("parallel", "q", 5)))).allowed is True
    assert (await judge(Asker({"unexpected": True}), request(ToolCall("parallel", "q", 5)))).allowed is True


async def test_a_hanging_bridge_is_cut_by_the_timeout():
    class Slow(Asker):
        async def __call__(self, text, criteria=None):
            await asyncio.sleep(5)
            return forbidden()

    verdict = await judge(Slow(None), request(ToolCall("parallel", "q", 5)), limit=0.01)
    assert verdict.allowed is True


def test_the_refusal_names_the_reason_the_threshold_and_the_way_out():
    req = request(ToolCall("parallel", "q", 5), step=3)
    note = refusal_note(req, Verdict(False, 0.9, "JEV против действия (уверенность 0.90)"))
    assert "ОТКЛОНЕНО JEV" in note and "трата денег" in note and "0.6" in note and "partial" in note


def test_the_request_never_leaks_anything_beyond_the_action():
    """В запрос уходит только описание действия: ни истории, ни целей, ни секретов из окружения."""
    text = request_text(request(BrowserType({"kind": "css", "value": "#q"}, "x" * 5000), step=JUDGE_EVERY))
    assert len(text) < 4000
    json.dumps({"text": text})  # текст сериализуем: он уйдёт в тело запроса как есть
