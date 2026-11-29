"""Э3a: ревью отчётов — владельцу уходят только принятые; доработка (до двух кругов); отклонённое молчит (PostgreSQL)."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.agents.report import render_report, render_review, validate_report
from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.services import events, reviews, tasks
from swarmdeck.testing.reports import GOOD_REPORT
from swarmdeck.testing.telegram import OWNER_CHAT, TOKEN, Telegram
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=71)
REPORT = render_report(validate_report(GOOD_REPORT))


def delivery(sessionmaker, telegram):
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    return DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=OWNER)


async def finish(owner_sessionmaker, task_id, summary, outcome="completed"):
    result = {"summary": summary, "reason": None, "limitations": [], "artifact_ids": [], "test_result_ids": []}
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET state = 'done', result_outcome = :o, result = CAST(:r AS jsonb), revision = revision + 1 WHERE id = :i"),
            {"o": outcome, "r": json.dumps(result, ensure_ascii=False), "i": task_id},
        )
        revision = await session.scalar(text("SELECT revision FROM tasks WHERE id = :i"), {"i": task_id})
        await events.emit(session, events.DomainEvent(
            event_type="task.finished", entity_type="task", entity_id=uuid.UUID(task_id), entity_revision=revision,
            correlation_id=uuid.uuid4(), task_id=uuid.UUID(task_id),
        ))


async def new_task(sessionmaker, role="researcher"):
    async with transaction(sessionmaker) as session:
        return (await tasks.create_task(session, goal="Найти тарифы Acme", created_by=OWNER, role=role)).task_id


async def reviewer_of(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        row = await session.get(reviews.Task, uuid.UUID(task_id), populate_existing=True)
        return row.params["review"]


async def verdict(owner_sessionmaker, review_task_id, kind, *remarks):
    await finish(owner_sessionmaker, review_task_id, render_review({"verdict": kind, "remarks": list(remarks)}))


def texts(telegram):
    return [m["text"] for m in telegram.sent("sendMessage")]


async def test_an_accepted_report_reaches_the_owner_only_after_the_review(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker)
    await finish(owner_sessionmaker, task, "Итог\n\n" + REPORT)
    telegram = Telegram()
    worker = delivery(sessionmaker, telegram)
    await worker.tick()
    assert texts(telegram) == []  # отчёт ждёт ревью

    assert await reviews.tick(sessionmaker) == (1, 0)
    review = await reviewer_of(sessionmaker, task)
    assert review["state"] == "pending"
    async with transaction(sessionmaker) as session:
        reviewer = await tasks.get_task_snapshot(session, review["review_task_id"])
    assert reviewer.role.value == "reviewer"
    assert await reviews.tick(sessionmaker) == (0, 0)  # повторный такт не плодит ревью

    await verdict(owner_sessionmaker, review["review_task_id"], "accept")
    assert await reviews.tick(sessionmaker) == (0, 1)
    assert (await reviewer_of(sessionmaker, task))["state"] == "accepted"
    await worker.tick()
    sent = texts(telegram)
    assert len(sent) == 1 and "Что сделать, чтобы получить" in sent[0] and "не прошёл ревью" not in sent[0]


async def test_a_reject_stays_silent_and_the_reviewer_task_is_never_announced(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker, role="finder")
    await finish(owner_sessionmaker, task, REPORT)
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, task)
    await verdict(owner_sessionmaker, review["review_task_id"], "reject", "Цитаты нет ни у одного факта")
    await reviews.tick(sessionmaker)
    telegram = Telegram()
    await delivery(sessionmaker, telegram).tick()
    assert (await reviewer_of(sessionmaker, task))["state"] == "rejected"
    assert not any("Что сделать, чтобы получить" in t for t in texts(telegram))  # отчёт не уходит; только сводка отклонённого


async def test_rework_goes_back_to_the_author_twice_then_to_the_owner_with_a_mark(sessionmaker, owner_sessionmaker):
    first = await new_task(sessionmaker)
    await finish(owner_sessionmaker, first, REPORT)
    current, chain = first, [first]
    for round_no in (1, 2):
        await reviews.tick(sessionmaker)
        review = await reviewer_of(sessionmaker, current)
        await verdict(owner_sessionmaker, review["review_task_id"], "rework", f"Нет шагов, круг {round_no}")
        await reviews.tick(sessionmaker)
        review = await reviewer_of(sessionmaker, current)
        assert review["state"] == "rework"
        async with transaction(sessionmaker) as session:
            rework = await session.get(reviews.Task, uuid.UUID(review["rework_task_id"]))
        assert rework.role == "researcher" and rework.params["review_round"] == round_no
        assert f"Нет шагов, круг {round_no}" in rework.goal and "ДОРАБОТКА" in rework.goal
        current = review["rework_task_id"]
        chain.append(current)
        await finish(owner_sessionmaker, current, REPORT)
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, current)
    await verdict(owner_sessionmaker, review["review_task_id"], "rework", "Всё ещё без шагов")
    await reviews.tick(sessionmaker)
    assert (await reviewer_of(sessionmaker, current))["state"] == "exhausted"
    telegram = Telegram()
    await delivery(sessionmaker, telegram).tick()
    sent = texts(telegram)
    assert len(sent) == 1 and "не прошёл ревью" in sent[0] and "Всё ещё без шагов" in sent[0]
    for _ in range(3):  # цепочка доработок закрывается с конца, по такту на звено
        await reviews.tick(sessionmaker)
    assert (await reviewer_of(sessionmaker, first))["state"] == "superseded"  # исходные отчёты владельцу не уходили
    await delivery(sessionmaker, telegram).tick()
    assert len(texts(telegram)) == 1


async def test_a_task_without_the_template_is_not_held_and_the_reviewer_failure_does_not_swallow_the_report(sessionmaker, owner_sessionmaker):
    plain = await new_task(sessionmaker)
    await finish(owner_sessionmaker, plain, "Короткий итог без шаблона")
    telegram = Telegram()
    worker = delivery(sessionmaker, telegram)
    await worker.tick()
    assert len(texts(telegram)) == 1 and "готово" in texts(telegram)[0] and "Короткий итог без шаблона" in texts(telegram)[0]
    assert await reviews.tick(sessionmaker) == (0, 0)

    held = await new_task(sessionmaker)
    await finish(owner_sessionmaker, held, REPORT)
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, held)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET state = 'failed', result_outcome = 'failed', result = CAST(:r AS jsonb) WHERE id = :i"),
            {"r": json.dumps({"summary": "сбой", "reason": "сбой", "limitations": [], "artifact_ids": [], "test_result_ids": []}), "i": review["review_task_id"]},
        )
    await reviews.tick(sessionmaker)
    retried = await reviewer_of(sessionmaker, held)
    assert retried["state"] == "pending" and retried["attempts"] == 1 and retried["review_task_id"] != review["review_task_id"]
    for _attempt in (2, 3):  # ревьюер падает снова: после двух повторов отчёт уходит с пометкой
        async with transaction(owner_sessionmaker) as session:
            await session.execute(
                text("UPDATE tasks SET state = 'failed', result_outcome = 'failed', result = CAST(:r AS jsonb) WHERE id = :i"),
                {"r": json.dumps({"summary": "сбой", "reason": "сбой", "limitations": [], "artifact_ids": [], "test_result_ids": []}),
                 "i": (await reviewer_of(sessionmaker, held))["review_task_id"]},
            )
        await reviews.tick(sessionmaker)
    assert (await reviewer_of(sessionmaker, held))["state"] == "exhausted"


async def test_the_owner_cannot_order_a_review_task(sessionmaker):
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError):
            await tasks.create_task(session, goal="проверь сам", created_by=OWNER, role="reviewer")


async def test_rejected_reports_come_once_in_a_daily_digest(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker, role="finder")
    await finish(owner_sessionmaker, task, REPORT)
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, task)
    await verdict(owner_sessionmaker, review["review_task_id"], "reject", "Цитаты не совпадают с цифрами")
    await reviews.tick(sessionmaker)
    telegram = Telegram()
    worker = delivery(sessionmaker, telegram)
    await worker.tick()
    sent = texts(telegram)
    assert len(sent) == 1 and "отклонил отчётов: 1" in sent[0] and "Цитаты не совпадают" in sent[0]
    worker2 = delivery(sessionmaker, telegram)  # перезапуск процесса: помеченное в БД не повторяется
    await worker2.tick()
    assert len(texts(telegram)) == 1


async def test_a_failed_rework_does_not_hide_the_report_forever(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker)
    await finish(owner_sessionmaker, task, REPORT)
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, task)
    await verdict(owner_sessionmaker, review["review_task_id"], "rework", "Нет шагов")
    await reviews.tick(sessionmaker)
    rework_id = (await reviewer_of(sessionmaker, task))["rework_task_id"]
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET state = 'failed', result_outcome = 'failed', result = CAST(:r AS jsonb) WHERE id = :i"),
            {"r": json.dumps({"summary": "сбой", "reason": "сбой", "limitations": [], "artifact_ids": [], "test_result_ids": []}), "i": rework_id},
        )
    await reviews.tick(sessionmaker)
    settled = await reviewer_of(sessionmaker, task)
    assert settled["state"] == "exhausted" and "доработка не завершилась" in settled["remarks"]
    telegram = Telegram()
    await delivery(sessionmaker, telegram).tick()
    assert any("не прошёл ревью" in t for t in texts(telegram))


async def test_an_accepted_rework_settles_the_original_as_accepted_via_the_new_report(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker)
    await finish(owner_sessionmaker, task, REPORT)
    await reviews.tick(sessionmaker)
    await verdict(owner_sessionmaker, (await reviewer_of(sessionmaker, task))["review_task_id"], "rework", "Мало цитат")
    await reviews.tick(sessionmaker)
    rework_id = (await reviewer_of(sessionmaker, task))["rework_task_id"]
    await finish(owner_sessionmaker, rework_id, REPORT)
    await reviews.tick(sessionmaker)
    await verdict(owner_sessionmaker, (await reviewer_of(sessionmaker, rework_id))["review_task_id"], "accept")
    await reviews.tick(sessionmaker)
    await reviews.tick(sessionmaker)
    original = await reviewer_of(sessionmaker, task)
    assert original["state"] == "superseded" and original["final"] == "accepted" and original["via"] == rework_id


async def test_subtasks_and_reviewer_tasks_do_not_notify_the_owner(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        parent = (await tasks.create_task(session, goal="Родитель", created_by=OWNER, role="researcher")).task_id
    async with transaction(owner_sessionmaker) as session:
        child = uuid.uuid4()
        await session.execute(text(
            "INSERT INTO tasks (id, parent_id, root_id, depth, role, source, goal, created_by, state, priority) "
            "VALUES (:c, :p, :p, 1, 'browser', 'spawn', 'Подзадача', :o, 'queued', 1)"), {"c": child, "p": uuid.UUID(parent), "o": OWNER})
    await finish(owner_sessionmaker, str(child), "Страница прочитана")
    await finish(owner_sessionmaker, parent, "Итог без шаблона")
    telegram = Telegram()
    await delivery(sessionmaker, telegram).tick()
    sent = texts(telegram)
    assert len(sent) == 1 and parent[:8] in sent[0] and str(child)[:8] not in sent[0]


async def test_a_long_report_full_of_markup_characters_still_fits_into_one_telegram_message(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker)
    await finish(owner_sessionmaker, task, "Итог\n\n" + REPORT.replace("Acme", "A&B <i>") + "\n" + "& < > " * 1500)
    await reviews.tick(sessionmaker)
    await verdict(owner_sessionmaker, (await reviewer_of(sessionmaker, task))["review_task_id"], "accept")
    await reviews.tick(sessionmaker)
    telegram = Telegram()
    await delivery(sessionmaker, telegram).tick()
    sent = texts(telegram)
    assert len(sent) == 1 and len(sent[0]) <= 4096 and "&amp;" in sent[0]


async def test_an_oversized_message_goes_out_as_trimmed_plain_text_instead_of_failing(sessionmaker, owner_sessionmaker):
    worker = delivery(sessionmaker, telegram := Telegram())
    await worker._send_fitting("<b>Заголовок</b> &amp; " + "я" * 6000, None)
    sent = telegram.sent("sendMessage")
    assert len(sent) == 1 and len(sent[0]["text"]) <= 4096 and "<b>" not in sent[0]["text"] and "parse_mode" not in sent[0]


async def test_a_rework_that_ends_without_the_template_is_not_sent_raw_and_the_original_follows_it(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker)
    await finish(owner_sessionmaker, task, REPORT)
    await reviews.tick(sessionmaker)
    await verdict(owner_sessionmaker, (await reviewer_of(sessionmaker, task))["review_task_id"], "rework", "Мало цитат")
    await reviews.tick(sessionmaker)
    rework_id = (await reviewer_of(sessionmaker, task))["rework_task_id"]
    await finish(owner_sessionmaker, rework_id, "Сырой итог без шаблона")
    telegram = Telegram()
    worker = delivery(sessionmaker, telegram)
    await worker.tick()
    assert texts(telegram) == []  # до такта ревью сырой итог не уходит
    for _ in range(3):
        await reviews.tick(sessionmaker)
    await worker.tick()
    sent = texts(telegram)
    assert len(sent) == 1 and "не прошёл ревью" in sent[0] and "Сырой итог без шаблона" in sent[0]
    assert (await reviewer_of(sessionmaker, task))["state"] == "superseded"


async def test_the_reviewer_uses_the_other_model_tier_than_the_author(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        important_author = (await tasks.create_task(session, goal="Важная", created_by=OWNER, role="researcher", important=True)).task_id
    normal_author = await new_task(sessionmaker)
    for task in (important_author, normal_author):
        await finish(owner_sessionmaker, task, REPORT)
    await reviews.tick(sessionmaker)
    async with transaction(sessionmaker) as session:
        flags = {
            task: (await session.get(reviews.Task, uuid.UUID((await reviewer_of(sessionmaker, task))["review_task_id"]))).important
            for task in (important_author, normal_author)
        }
    assert flags == {important_author: False, normal_author: True}


async def test_a_recruiter_summary_is_reviewed_without_the_report_template_and_never_reworked(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker, role="recruiter")
    await finish(owner_sessionmaker, task, "Что просили: тарифы Acme.\nИтог: найдено две части из трёх.")
    telegram = Telegram()
    worker = delivery(sessionmaker, telegram)
    await worker.tick()
    assert texts(telegram) == []  # сводка ждёт ревью

    assert await reviews.tick(sessionmaker) == (1, 0)
    review = await reviewer_of(sessionmaker, task)
    assert review["state"] == "pending"
    await verdict(owner_sessionmaker, review["review_task_id"], "rework", "не хватает ссылок")
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, task)
    assert review["state"] == "exhausted" and "rework_task_id" not in review
    await worker.tick()
    sent = "\n".join(texts(telegram))
    assert "не прошёл ревью" in sent and "не хватает ссылок" in sent and "найдено две части из трёх" in sent


async def task_count(sessionmaker) -> int:
    async with transaction(sessionmaker) as session:
        return await session.scalar(text("SELECT count(*) FROM tasks"))


async def test_a_task_split_by_the_reviewer_is_not_self_reviewed_but_escalated(sessionmaker, owner_sessionmaker):
    # задачу разбивал тот, кто стал бы её ревьюером (params.split_by == "reviewer"): ревью не назначается — эскалация владельцу с пометкой
    async with transaction(sessionmaker) as session:
        task = (await tasks.create_task(
            session, goal="Найти тарифы Acme", created_by=OWNER, role="researcher", params={"split_by": "reviewer"},
        )).task_id
    await finish(owner_sessionmaker, task, REPORT)
    before = await task_count(sessionmaker)
    assert await reviews.tick(sessionmaker) == (0, 0)  # ревью-задача не создана
    assert await task_count(sessionmaker) == before
    review = await reviewer_of(sessionmaker, task)
    assert review["state"] == "exhausted" and "review_task_id" not in review
    assert any("саморевью" in r for r in review["remarks"])
    telegram = Telegram()
    await delivery(sessionmaker, telegram).tick()
    sent = texts(telegram)
    assert len(sent) == 1 and "не прошёл ревью" in sent[0] and "саморевью" in sent[0]


async def test_a_task_split_by_another_role_is_reviewed_as_usual(sessionmaker, owner_sessionmaker):
    # разбивка третьей стороной (recruiter): саморевью нет, ревью назначается штатно
    async with transaction(sessionmaker) as session:
        task = (await tasks.create_task(
            session, goal="Найти тарифы Acme", created_by=OWNER, role="researcher", params={"split_by": "recruiter"},
        )).task_id
    await finish(owner_sessionmaker, task, REPORT)
    assert await reviews.tick(sessionmaker) == (1, 0)
    assert (await reviewer_of(sessionmaker, task))["state"] == "pending"


async def test_a_rework_verdict_sends_the_report_back_to_the_author_exactly_once(sessionmaker, owner_sessionmaker):
    # один вердикт rework порождает ровно одну задачу-доработку той же роли — не более
    task = await new_task(sessionmaker)
    await finish(owner_sessionmaker, task, REPORT)
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, task)
    before = await task_count(sessionmaker)
    await verdict(owner_sessionmaker, review["review_task_id"], "rework", "Нет шагов")
    await reviews.tick(sessionmaker)
    assert await task_count(sessionmaker) == before + 1
    review = await reviewer_of(sessionmaker, task)
    assert review["state"] == "rework"
    async with transaction(sessionmaker) as session:
        rework = await session.get(reviews.Task, uuid.UUID(review["rework_task_id"]))
    assert rework.role == "researcher" and rework.params["rework_of"] == task and rework.params["review_round"] == 1
    await reviews.tick(sessionmaker)  # повторный такт без нового вердикта ничего не порождает
    assert await task_count(sessionmaker) == before + 1


async def test_a_repeated_rework_is_final_and_spawns_no_new_tasks(sessionmaker, owner_sessionmaker):
    # круги доработки исчерпаны (MAX_REWORK_ROUNDS): повторный rework финален — новой доработки нет
    current = await new_task(sessionmaker)
    await finish(owner_sessionmaker, current, REPORT)
    for round_no in (1, 2):
        await reviews.tick(sessionmaker)
        await verdict(owner_sessionmaker, (await reviewer_of(sessionmaker, current))["review_task_id"], "rework", f"Круг {round_no}")
        await reviews.tick(sessionmaker)
        assert (await reviewer_of(sessionmaker, current))["state"] == "rework"
        current = (await reviewer_of(sessionmaker, current))["rework_task_id"]
        await finish(owner_sessionmaker, current, REPORT)
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, current)
    before = await task_count(sessionmaker)
    await verdict(owner_sessionmaker, review["review_task_id"], "rework", "Всё ещё без шагов")
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, current)
    assert review["state"] == "exhausted" and "rework_task_id" not in review
    await reviews.tick(sessionmaker)
    assert await task_count(sessionmaker) == before  # финальный rework не породил новых задач


async def test_an_accept_verdict_spawns_no_new_tasks(sessionmaker, owner_sessionmaker):
    task = await new_task(sessionmaker)
    await finish(owner_sessionmaker, task, REPORT)
    await reviews.tick(sessionmaker)
    review = await reviewer_of(sessionmaker, task)
    before = await task_count(sessionmaker)
    await verdict(owner_sessionmaker, review["review_task_id"], "accept")
    await reviews.tick(sessionmaker)
    assert (await reviewer_of(sessionmaker, task))["state"] == "accepted"
    await reviews.tick(sessionmaker)
    assert await task_count(sessionmaker) == before  # accept не порождает детей
