"""Э3a: шаблон итогового отчёта researcher/finder — неполный итог отклоняется, полный попадает в summary."""

import copy
import json

import pytest

from swarmdeck.agents.actions import ActionError, parse_action
from swarmdeck.agents.loop import run_agent
from swarmdeck.agents.report import ReportError, render_report, validate_report
from swarmdeck.testing.reports import GOOD_REPORT, GOOD_SELF_CHECK
from tests.unit.test_agent_loop import Port, bootstrap, j

OFFICIAL = "https://acme.example/pricing"
GOOD = GOOD_REPORT


def mutated(**changes):
    data = copy.deepcopy(GOOD)
    data.update(changes)
    return data


def test_a_complete_report_is_accepted_and_rendered():
    text = render_report(validate_report(GOOD))
    assert "1. Зайти на" in text and "карта: нет" in text and "«Get $5 free credit" in text and OFFICIAL in text


@pytest.mark.parametrize("bad", [
    mutated(steps=None),  # нет шагов и нет объяснения
    mutated(steps=[]),
    mutated(what=""),
    mutated(conditions=[{**GOOD["conditions"][0], "quote": None}]),  # значения без цитаты
    mutated(conditions=[{**GOOD["conditions"][0], "amount": "50"}]),  # число не из цитаты
    mutated(conditions=[{**GOOD["conditions"][0], "card_required": "maybe"}]),
    mutated(conditions=[]),  # пусто и без объяснения
    mutated(conditions=[{**GOOD["conditions"][0], "quote": None, "amount": None, "unit": None, "period": None, "card_required": "unknown"}]),
    mutated(unknown=[{"what": "лимиты", "why": "нет страницы", "tried": []}]),  # «не выяснил» без попыток
    mutated(sources={"official": [], "other": []}, unknown=[{"what": "x", "why": "y", "tried": [OFFICIAL]}]),
    mutated(conditions=[{**GOOD["conditions"][0], "quote": "Get $5 free credit.", "card_required": "no"}]),  # цитата не про карту
    mutated(extra=1),
    mutated(sources={"official": ["не ссылка"], "other": []}),
])
def test_incomplete_reports_are_rejected(bad):
    with pytest.raises(ReportError):
        validate_report(bad)


def test_unknown_after_an_attempt_is_allowed():
    ok = mutated(
        steps=None, steps_not_found="https://acme.example/docs/keys",
        conditions=[{**GOOD["conditions"][0], "quote": None, "amount": None, "unit": None, "period": None, "card_required": "unknown"}],
        unknown=[{"what": "лимиты", "why": "страница требует входа", "tried": [OFFICIAL]}],
    )
    assert "Шаги не найдены" in render_report(validate_report(ok))


CAPS = ["task.control", "tools.fetch", "llm.free", "report.template"]


async def test_finish_without_a_report_goes_back_to_the_model():
    port = Port([
        j(action="finish", outcome="completed", summary="готово"),
        j(action="finish", outcome="completed", summary="Итог", report=GOOD, self_check=GOOD_SELF_CHECK),
    ])
    result = await run_agent(bootstrap(capabilities=CAPS), "П", port)
    assert result.status == "finished" and port.chats == 2
    assert "Итог отклонён" in "\n".join(m["content"] for m in port.last_messages)
    assert port.finished[0] == "completed" and "Что сделать, чтобы получить" in port.finished[1] and port.finished[1].startswith("Итог")


async def test_failed_outcome_and_roles_without_the_template_are_not_checked():
    port = Port([j(action="finish", outcome="failed", summary="сеть недоступна")])
    await run_agent(bootstrap(capabilities=CAPS), "П", port)
    assert port.finished[0] == "failed" and port.finished[1] == "сеть недоступна"
    port = Port([j(action="finish", outcome="completed", summary="готово", self_check=GOOD_SELF_CHECK)])
    await run_agent(bootstrap(), "П", port)
    assert port.finished[1].startswith("готово") and "Самопроверка: критерии выполнены" in port.finished[1]


def test_report_survives_json_roundtrip():
    assert validate_report(json.loads(json.dumps(GOOD, ensure_ascii=False)))["what"] == GOOD["what"]


RCAPS = ["task.control", "tools.fetch", "llm.free", "review.template"]


async def test_reviewer_needs_a_verdict_and_may_open_only_report_links():
    goal = "Проверь отчёт. ОТЧЁТ: https://acme.example/pricing"
    port = Port([
        j(action="fetch", url="https://evil.example/x"),
        j(action="finish", outcome="completed", summary="ок"),
        j(action="finish", outcome="completed", summary="x", review={"verdict": "rework", "remarks": []}),
        j(action="fetch", url="https://acme.example/pricing"),
        j(action="finish", outcome="completed", summary="x", review={"verdict": "rework", "remarks": ["нет шагов"]}),
    ])
    result = await run_agent(bootstrap(role="reviewer", goal=goal, capabilities=RCAPS), "П", port)
    assert result.status == "finished" and port.calls == [("fetch", "https://acme.example/pricing")]
    assert port.finished[1] == "ВЕРДИКТ: доработать\nЗамечания:\n- нет шагов"
    joined = "\n".join(m["content"] for m in port.last_messages)
    assert "url_not_in_report" in joined and "Итог отклонён" in joined


async def test_the_agent_is_told_to_finish_before_the_step_limit():
    port = Port([j(action="search", query="q")] * 11)
    await run_agent(bootstrap(), "П", port, max_steps=10)
    assert "Осталось 3 шага" in "\n".join(m["content"] for m in port.last_messages)


async def test_the_final_turn_after_the_limit_can_still_deliver_a_report():
    port = Port([j(action="search", query="q")] * 3 + [j(action="finish", outcome="completed", summary="итог", report=GOOD_REPORT)])
    result = await run_agent(bootstrap(capabilities=CAPS), "П", port, max_steps=3)
    assert result.detail == "step_limit" and port.finished[0] == "partial" and "step_limit" in port.finished[2]
    assert "Что сделать, чтобы получить" in port.finished[1]


def test_steps_numbered_by_the_model_are_not_numbered_twice_and_a_quoted_row_is_not_called_unconfirmed():
    data = mutated(steps=["1. Зайти на сайт", "2) Нажать «Get key»"])
    data["conditions"] = [{**GOOD["conditions"][0], "amount": None, "unit": None, "period": None}]
    text = render_report(validate_report(data))
    assert "1. Зайти на сайт" in text and "2. Нажать" in text and "1. 1." not in text and "значения не подтверждены" not in text


async def test_the_lease_is_renewed_while_the_model_call_is_slow():
    import asyncio

    class SlowPort(Port):
        beats = 0

        async def heartbeat(self):
            self.beats += 1

        async def chat(self, messages):
            await asyncio.sleep(0.12)
            return await super().chat(messages)

    port = SlowPort([j(action="finish", outcome="failed", summary="x")])
    await run_agent(bootstrap(), "П", port, heartbeat_every=0.03)
    assert port.beats >= 4  # один вызов цикла + продления во время ожидания модели


from swarmdeck.agents.report import quote_in_pages  # noqa: E402

PAGE = "Pricing. Get $5 free credit.  No credit card required. Rate limits: 20 requests per minute."


def test_quotes_are_checked_against_pages_the_agent_really_opened():
    pages = {"https://acme.example/pricing": PAGE}
    assert quote_in_pages("Get $5 free credit. No credit card required.", "https://acme.example/pricing#plans", pages) is True
    assert quote_in_pages("GET $5 FREE CREDIT.  no credit card required.", "https://acme.example/pricing/", pages) is True  # регистр и пробелы
    assert quote_in_pages("Get $5 free credit … 20 requests per minute", "https://acme.example/pricing", pages) is True  # многоточие делит цитату
    assert quote_in_pages("Free for everyone, forever, no strings attached", "https://acme.example/pricing", pages) is False  # выдумана
    assert quote_in_pages("Get $5 free credit.", "https://other.example/x", pages) is None  # страницу не открывал: проверить нечем


def test_a_fabricated_quote_is_rejected_when_the_page_text_is_known():
    fake = mutated(conditions=[{**GOOD["conditions"][0], "amount": None, "unit": None, "period": None, "quote": "No credit card required, ever, for anyone."}])
    pages = {"https://acme.example/pricing": PAGE}
    validate_report(GOOD, pages)  # настоящая цитата проходит
    with pytest.raises(ReportError):
        validate_report(fake, pages)
    validate_report(fake, {})  # без текста страницы (подзадача, рестарт) — решает ревьюер


async def test_finish_is_refused_for_a_quote_that_is_not_on_the_page_the_agent_fetched():
    class Pages(Port):
        async def fetch(self, url, max_chars):
            from swarmdeck.agents.loop import Observation

            self.calls.append(("fetch", url))
            return Observation("Get $5 free credit only for students")

    fake = mutated(conditions=[{**GOOD["conditions"][0], "quote": "Get $5 free credit. No credit card required."}])
    port = Pages([
        j(action="fetch", url="https://acme.example/pricing"),
        j(action="finish", outcome="completed", summary="x", report=fake),
        j(action="finish", outcome="completed", summary="x", report=mutated(conditions=[{**GOOD["conditions"][0], "quote": None, "amount": None, "unit": None, "period": None, "card_required": "unknown"}], unknown=[{"what": "карта", "why": "нет на странице", "tried": ["https://acme.example/pricing"]}]), self_check=GOOD_SELF_CHECK),
    ])
    await run_agent(bootstrap(capabilities=CAPS), "П", port)
    assert "такого текста нет на открытой странице" in "\n".join(m["content"] for m in port.last_messages)
    assert port.finished[0] == "completed"


async def test_a_redirected_fetch_keeps_the_final_url_and_the_browser_text_counts_for_quotes():
    from swarmdeck.agents.loop import Observation

    class Redirect(Port):
        async def fetch(self, url, max_chars):
            self.calls.append(("fetch", url))
            return Observation("Get $5 free credit. No credit card required.", url="https://acme.example/pricing")

    fake_ok = mutated(conditions=[{**GOOD["conditions"][0], "url": "https://acme.example/pricing"}])  # прямой адрес, а читали по короткой ссылке
    port = Redirect([j(action="fetch", url="https://go.acme.example/p"), j(action="finish", outcome="completed", summary="x", report=fake_ok, self_check=GOOD_SELF_CHECK)])
    await run_agent(bootstrap(capabilities=CAPS), "П", port)
    assert port.finished[0] == "completed"  # цитата есть на странице, привязанной к конечному адресу

    from swarmdeck.agents.loop import BROWSER_KEY, MAX_PAGES, _trim_pages

    pages = {f"https://s{i}.example/": "x" for i in range(MAX_PAGES + 5)}
    pages[BROWSER_KEY] = "текст браузера"
    _trim_pages(pages)
    assert len(pages) <= MAX_PAGES + 1 and BROWSER_KEY in pages


def test_the_script_page_hint_matches_what_the_role_can_do():
    from swarmdeck.agents.loop import _tools_note

    browser = _tools_note(["task.control", "tools.fetch", "browser.read"])
    finder = _tools_note(["task.control", "tools.fetch", "children.spawn"])
    bare = _tools_note(["task.control", "tools.fetch"])
    assert "browser_navigate, затем browser_extract" in browser and "spawn" not in browser.split("js_page_suspected")[1].split("\n")[0]
    assert "задачей browser (spawn)" in finder
    assert "отметь это в unknown" in bare


async def test_a_revoked_lease_interrupts_a_hanging_model_call():
    import asyncio

    from swarmdeck.agents.loop import RunStopped

    class Hanging(Port):
        async def heartbeat(self):
            if self.chats > 0:  # первый heartbeat цикла проходит, продление во время «зависшего» вызова — отказ
                raise RunStopped

        async def chat(self, messages):
            self.chats += 1
            await asyncio.sleep(30)

    port = Hanging([])
    result = await asyncio.wait_for(run_agent(bootstrap(), "П", port, heartbeat_every=0.02), timeout=5)
    assert result.status == "stopped"


async def test_the_final_turn_after_the_step_limit_is_always_partial_and_control_characters_are_refused():
    port = Port([j(action="search", query="q")] * 3 + [j(action="finish", outcome="completed", summary="готово", report=GOOD_REPORT)])
    await run_agent(bootstrap(capabilities=CAPS), "П", port, max_steps=3)
    assert port.finished[0] == "partial" and "step_limit" in port.finished[2]
    with pytest.raises(ActionError):
        parse_action('{"action":"finish","outcome":"completed","summary":"a\x00b"}')
    assert parse_action('{"action":"finish","outcome":"completed","summary":"a\tb\nc"}').summary == "a\tb\nc"


async def test_recruiter_with_inherited_search_rights_finishes_with_a_plain_summary_and_cannot_fetch():
    caps = ["task.control", "children.spawn", "llm.free", "tools.search", "tools.fetch", "report.template", "finding.draft"]
    port = Port([
        j(action="fetch", url="https://acme.example/pricing"),
        j(action="finish", outcome="completed", summary="Сводка: части 1 и 2 готовы.", self_check=GOOD_SELF_CHECK),
    ])
    result = await run_agent(bootstrap(role="recruiter", goal="Сырая задача", capabilities=caps), "П", port)
    assert result.status == "finished" and port.calls == []
    assert port.finished[1].startswith("Сводка: части 1 и 2 готовы.") and "Самопроверка: критерии выполнены" in port.finished[1]
