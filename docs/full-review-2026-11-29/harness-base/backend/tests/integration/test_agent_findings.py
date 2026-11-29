"""Агент-искатель → карточка находки → уведомление: доказательство пишет сервер, статус проверки назначает сервер (PostgreSQL)."""

import json
import re
import uuid

import httpx
import pytest
from sqlalchemy import func, select, text
from test_agent_runtime import PRODUCER, Resolver, Web, boot, j

from swarmdeck.agents.loop import run_agent
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.core.models.findings import EvidenceRow, FindingRow
from swarmdeck.services import findings, official_domains, reviews
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.tools import ToolService
from swarmdeck.testing.reports import GOOD_REPORT, GOOD_SELF_CHECK
from swarmdeck.testing.runs import start_run
from swarmdeck.testing.telegram import OWNER_CHAT, TOKEN, Telegram

pytestmark = pytest.mark.pg
CAPS = ("task.control", "tools.fetch", "tools.search", "finding.draft", "llm.free")
TERMS = {
    "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
    "description": "Кредиты для новых аккаунтов",
    "amounts": [{"amount": "80", "unit": "usd", "period": "once"}], "card_requirement": "unknown",
}


def port_for(sessionmaker, run, chat, tmp_path, caps=CAPS, web=None):
    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    tools = ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=web or Web())
    return ServicePort(
        sessionmaker, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token, owner_id=run.owner_id,
        capabilities=caps, chat_fn=chat, storage=storage, producer_id=PRODUCER, tools=tools,
    )


def evidence_chat(*after_fetch):
    """Модель: fetch → действия, где `<EVIDENCE>` заменяется id из последнего результата fetch → finish."""
    replies = [j(action="fetch", url="https://acme.example/free"), *after_fetch, j(action="finish", outcome="completed", summary="готово", self_check=GOOD_SELF_CHECK)]
    seen = []

    async def chat(messages):
        seen.append([dict(m) for m in messages])
        reply = replies.pop(0)
        match = re.search(r"evidence=([0-9a-f-]{36})", "\n".join(m["content"] for m in messages))
        return reply.replace("<EVIDENCE>", match.group(1) if match else "none")

    chat.seen = seen
    return chat


def draft(**changes):
    body = {"action": "draft_finding", "terms": dict(TERMS), "evidence_ids": ["<EVIDENCE>"], "expires_text": "до конца месяца"}
    body.update(changes)
    return json.dumps(body, ensure_ascii=False)


async def count(sessionmaker, model):
    async with transaction(sessionmaker) as session:
        return await session.scalar(select(func.count()).select_from(model))


async def test_the_finder_files_a_card_with_server_recorded_evidence_and_the_owner_is_notified(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = evidence_chat(draft())
    result = await run_agent(boot(run, role="finder", capabilities=list(CAPS)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path))
    assert result.status == "finished"
    assert any("черновик принят: created" in m["content"] for m in chat.seen[-1])

    async with transaction(sessionmaker) as session:
        (found,) = await findings.list_findings(session, owner_id=run.owner_id)
    assert found.status.value == "new" and found.terms.service_name == "Acme" and found.verified_live is False
    assert found.verification_status.value == "unconfirmed"  # страница `unknown`-класса сама карточку не подтверждает
    assert len(found.evidence_ids) == 1
    async with transaction(sessionmaker) as session:
        evidence = (await session.scalars(select(EvidenceRow))).one()
    assert evidence.producer == "fetch" and evidence.source_kind == "unknown" and evidence.url == "https://acme.example/free"

    telegram = Telegram()
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    worker = DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=run.owner_id)
    await worker.tick()  # итог без отчёта по шаблону ревью не получит: карточка не ждёт
    messages = [p["text"] for p in telegram.sent("sendMessage")]
    assert any("Находка:</b> Acme" in text and "80" in text and "Проверено ревьюером: нет" in text for text in messages)


async def test_a_card_from_a_reported_task_goes_out_after_acceptance_with_the_steps(sessionmaker, tmp_path):
    caps = (*CAPS, "report.template")
    run = await start_run(sessionmaker, capabilities=caps)
    chat = evidence_chat(draft())
    original = chat

    async def chat_with_report(messages):
        reply = await original(messages)
        return reply.replace('"summary": "готово"', '"summary": "итог", "report": ' + json.dumps(GOOD_REPORT, ensure_ascii=False))

    await run_agent(boot(run, role="finder", capabilities=list(caps)), "ПРОМПТ", port_for(sessionmaker, run, chat_with_report, tmp_path, caps=caps))
    telegram = Telegram()
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    worker = DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=run.owner_id)
    assert await reviews.tick(sessionmaker) == (1, 0)
    await worker.tick()
    assert not any("Находка:" in p["text"] for p in telegram.sent("sendMessage"))
    from swarmdeck.api.app import create_app
    from swarmdeck.api.testing import FixedOwnerAuthenticator

    app = create_app(sessionmaker, FixedOwnerAuthenticator(run.owner_id))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        async with transaction(sessionmaker) as session:
            (found,) = await findings.list_findings(session, owner_id=run.owner_id)
        waiting = (await http.get(f"/api/findings/{found.finding_id}/report")).json()["data"]
        assert waiting["pending"] is True and waiting["reviewed"] is False and waiting["steps"] is None
        assert (await http.get(f"/api/findings/{uuid.uuid4()}/report")).status_code == 404
    async with transaction(sessionmaker) as session:
        review_id = await session.scalar(text("SELECT id FROM tasks WHERE role = 'reviewer'"))
        await session.execute(
            text("UPDATE tasks SET state = 'done', result_outcome = 'completed', result = CAST(:r AS jsonb) WHERE id = :i"),
            {"r": json.dumps({"summary": "ВЕРДИКТ: принять", "reason": None, "limitations": [], "artifact_ids": [], "test_result_ids": []}), "i": review_id},
        )
    assert await reviews.tick(sessionmaker) == (0, 1)
    await worker.tick()
    card = next(p["text"] for p in telegram.sent("sendMessage") if "Находка:" in p["text"])
    # канон 2026-10-15: claim автоматический — маршрут всегда «auto»
    assert "Получение: можно получить автоматически" in card and "Проверено ревьюером: да" in card and "Как получить" in card and "Зайти на https://acme.example/signup" in card
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        done = (await http.get(f"/api/findings/{found.finding_id}/report")).json()["data"]
    assert done["reviewed"] is True and done["pending"] is False and "Зайти на https://acme.example/signup" in done["steps"]


async def test_an_update_post_marks_the_card_instead_of_filing_a_new_one(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    update = json.dumps(
        {"action": "report_update", "service_id": "acme", "offer_kind": "llm", "kind": "expired", "note": "UPD: акция закончилась",
         "evidence_ids": ["<EVIDENCE>"]}, ensure_ascii=False,
    )
    missing = json.dumps({**json.loads(update), "service_id": "unknown-service"}, ensure_ascii=False)
    chat = evidence_chat(draft(), missing, update)
    result = await run_agent(boot(run, role="finder", capabilities=list(CAPS)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path))
    assert result.status == "finished"
    texts = [m["content"] for m in chat.seen[-1]]
    assert any("карточки этого предложения нет" in t for t in texts) and any("карточка помечена: expired" in t for t in texts)
    async with transaction(sessionmaker) as session:
        (found,) = await findings.list_findings(session, owner_id=run.owner_id)
    assert found.verification_status.value == "expired" and found.verified_live is False


async def test_a_role_without_the_finding_capability_cannot_mark_cards(sessionmaker, tmp_path):
    caps = ("task.control", "tools.fetch", "llm.free")
    run = await start_run(sessionmaker, capabilities=caps)
    port = port_for(sessionmaker, run, evidence_chat(), tmp_path, caps=caps)
    from swarmdeck.agents.loop import ToolRefused

    with pytest.raises(ToolRefused):
        await port.report_update("acme", "llm", None, None, "expired", "UPD", [str(uuid.uuid4())])


async def test_bad_drafts_are_returned_to_the_model_and_create_nothing(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    missing_description = {k: v for k, v in TERMS.items() if k != "description"}
    chat = evidence_chat(
        draft(terms=missing_description),
        draft(evidence_ids=[str(uuid.uuid4())]),  # чужое/несуществующее доказательство
    )
    await run_agent(boot(run, role="finder", capabilities=list(CAPS)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path))
    feedback = [m["content"] for m in chat.seen[-1] if m["role"] == "user"]
    assert any("Черновик отклонён: поля" in text and "description" in text for text in feedback)
    assert any("Доказательство не найдено" in text for text in feedback)
    assert await count(sessionmaker, FindingRow) == 0


async def test_a_role_without_the_finding_capability_cannot_file_cards(sessionmaker, tmp_path):
    caps = tuple(c for c in CAPS if c != "finding.draft")
    run = await start_run(sessionmaker, capabilities=caps)
    chat = evidence_chat(draft())
    await run_agent(boot(run, capabilities=list(caps)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path, caps))
    assert any("не разрешено" in m["content"] for m in chat.seen[-1] if m["role"] == "user")
    assert await count(sessionmaker, FindingRow) == 0


async def test_a_referral_mark_reaches_the_card_and_is_not_lost_by_a_later_plain_sighting(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = evidence_chat(draft(is_referral=True), draft(is_referral=False))
    await run_agent(boot(run, role="finder", capabilities=list(CAPS)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path))
    async with transaction(sessionmaker) as session:
        (card,) = await findings.list_findings(session, owner_id=run.owner_id)
    assert card.is_referral is True  # хотя бы один источник реферальный: предупреждение остаётся


async def test_the_accepted_card_suggests_the_official_hosts_from_the_report_that_are_not_yet_trusted(sessionmaker, tmp_path):
    caps = (*CAPS, "report.template")
    run = await start_run(sessionmaker, capabilities=caps)
    report = {**GOOD_REPORT, "sources": {"official": ["https://acme.example/pricing", "https://docs.acme.example/start"], "other": []}}
    chat = evidence_chat(draft())
    original = chat

    async def chat_with_report(messages):
        reply = await original(messages)
        return reply.replace('"summary": "готово"', '"summary": "итог", "report": ' + json.dumps(report, ensure_ascii=False))

    await run_agent(boot(run, role="finder", capabilities=list(caps)), "ПРОМПТ", port_for(sessionmaker, run, chat_with_report, tmp_path, caps=caps))
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "acme.example", official=True)
        review_id = None
    assert await reviews.tick(sessionmaker) == (1, 0)
    async with transaction(sessionmaker) as session:
        review_id = await session.scalar(text("SELECT id FROM tasks WHERE role = 'reviewer'"))
        await session.execute(
            text("UPDATE tasks SET state = 'done', result_outcome = 'completed', result = CAST(:r AS jsonb) WHERE id = :i"),
            {"r": json.dumps({"summary": "ВЕРДИКТ: принять", "reason": None, "limitations": [], "artifact_ids": [], "test_result_ids": []}), "i": review_id},
        )
    await reviews.tick(sessionmaker)
    telegram = Telegram()
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    from swarmdeck.bot.access import BotSettings
    from swarmdeck.bot.app import BotApp
    from swarmdeck.testing.telegram import KEY, OWNER_USER

    app = BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, None)
    await DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=run.owner_id, app=app).tick()
    message = next(p for p in telegram.sent("sendMessage") if "Находка:" in p["text"])
    labels = [b["text"] for row in message["reply_markup"]["inline_keyboard"] for b in row]
    assert "✔ Официальный сайт: docs.acme.example" in labels and not any("Официальный сайт: acme.example" in x for x in labels)
    card = message["text"]
    assert "Официальные сайты из отчёта: docs.acme.example" in card and "acme.example," not in card.split("Официальные сайты из отчёта:")[1]
