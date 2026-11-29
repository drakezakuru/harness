"""Вопрос агента владельцу и ответ: проверки входа, повторный ответ, текстовый ответ, чужой вопрос."""

import uuid

import pytest
from sqlalchemy import text
from test_tasks_lifecycle import _create_task, _prepare_dispatch, _start

from swarmdeck.core.db import transaction
from swarmdeck.services import leases, system, tasks
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
SECRET = "sk-" + "a" * 40


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def running(session, holder):
    await _prepare_dispatch(session, holder)
    created = await _create_task(session)
    started = await _start(session, created.task_id, created.revision, holder)
    await leases.heartbeat(session, started.run_token)
    return created, started, await tasks.get_task_snapshot(session, created.task_id)


async def ask(session, created, started, revision, **over):
    kwargs = {"question": "Какой вариант?", "choices": [], "checkpoint_artifact_id": uuid.uuid4(), **over}
    return await tasks.ask_owner(session, created.task_id, run_id=started.run_id, run_token=started.run_token, expected_revision=revision, **kwargs)


def choice(label="A"):
    return {"choice_id": str(uuid.uuid4()), "label": label}


async def code_of(awaitable):
    with pytest.raises(SwarmError) as info:
        await awaitable
    return info.value.code


async def test_question_input_is_validated_before_anything_is_written(sessionmaker):
    async with sessionmaker() as session, session.begin():
        created, started, current = await running(session, uuid.uuid4())
        same = choice()
        bad_inputs = [
            {"question": "   "}, {"question": f"ключ {SECRET}"}, {"question": "x" * 4097},
            {"choices": [choice(str(n)) for n in range(5)]}, {"choices": [same, same]}, {"choices": [choice(SECRET)]},
            {"choices": [{"label": "без id"}]},
        ]
        for over in bad_inputs:
            assert await code_of(ask(session, created, started, current.revision, **over)) in {
                ErrorCode.validation_error, ErrorCode.payload_too_large,
            }, over
        after = await tasks.get_task_snapshot(session, created.task_id)
        assert after.state == "running" and after.revision == current.revision  # ничего не записано
        assert await tasks.get_owner_question(session, created.task_id) is None


async def test_question_needs_a_current_revision_a_running_task_and_a_live_system(sessionmaker):
    async with sessionmaker() as session, session.begin():
        created, started, current = await running(session, uuid.uuid4())
        assert await code_of(ask(session, created, started, "999")) == ErrorCode.stale_revision
        control = await system.get_system_control(session)
        paused = await system.pause_system(session, expected_revision=control.revision, reason="тест")
        assert await code_of(ask(session, created, started, current.revision)) == ErrorCode.system_paused
        await system.resume_system(session, expected_revision=paused.revision)


async def test_answer_by_choice_text_and_the_ways_it_is_refused(sessionmaker):
    async with sessionmaker() as session, session.begin():
        created, started, current = await running(session, uuid.uuid4())
        option = choice("Вариант A")
        waiting = await ask(session, created, started, current.revision, choices=[option])
        question_id = waiting.wait.question_id
        shown = await tasks.get_owner_question(session, created.task_id)
        assert shown["question_id"] == question_id and shown["choices"] == [{"choice_id": option["choice_id"], "label": "Вариант A"}]

        def answer(**over):
            kwargs = {"expected_revision": waiting.revision, "question_id": question_id, **over}
            return tasks.answer_owner(session, created.task_id, **kwargs)

        assert await code_of(answer(expected_revision="999", text="да")) == ErrorCode.stale_revision
        assert await code_of(answer(question_id=uuid.uuid4(), text="да")) == ErrorCode.state_conflict  # чужой вопрос
        assert await code_of(answer()) == ErrorCode.validation_error  # ни выбора, ни текста
        assert await code_of(answer(text="   ")) == ErrorCode.validation_error
        assert await code_of(answer(choice_id=uuid.uuid4())) == ErrorCode.validation_error  # нет такого варианта
        assert await code_of(answer(text=f"ключ {SECRET}"))  # секрет в ответе не принимается
        still = await tasks.get_task_snapshot(session, created.task_id)
        assert still.state == "waiting" and not still.wait.satisfied

        done = await answer(text="Берём вариант А")
        assert done.state == "queued" and done.wait.satisfied
        assert await tasks.get_owner_question(session, created.task_id) is None  # вопрос закрыт
        assert await code_of(tasks.answer_owner(session, created.task_id, expected_revision=done.revision, question_id=question_id, text="ещё раз")) == ErrorCode.state_conflict


async def _answered_by(sessionmaker, owner_sessionmaker, *, actor_id=None, by="owner"):
    """Один ответ на вопрос и строка истории по нему."""
    async with sessionmaker() as session, session.begin():
        created, started, current = await running(session, uuid.uuid4())
        waiting = await ask(session, created, started, current.revision, choices=[choice("A")])
        question_id = waiting.wait.question_id
        await tasks.answer_owner(
            session, created.task_id, expected_revision=waiting.revision, question_id=question_id,
            text="ответ", actor_id=actor_id, by=by,
        )
    async with transaction(owner_sessionmaker) as session:
        return (await session.execute(text(
            "SELECT actor_id, payload FROM decision_history WHERE subject_kind = 'ask' AND subject_id = :q"
        ), {"q": question_id})).one()


async def test_the_history_says_a_human_answered(sessionmaker, owner_sessionmaker):
    """История решений должна отличать ответ владельца от автоответчика: иначе разбор «кто это решил» невозможен."""
    owner = uuid.uuid4()
    row = await _answered_by(sessionmaker, owner_sessionmaker, actor_id=owner, by="owner")
    assert row.actor_id == owner
    assert row.payload["by"] == "owner"


async def test_the_history_says_an_auto_responder_answered(sessionmaker, owner_sessionmaker):
    row = await _answered_by(sessionmaker, owner_sessionmaker, by="auto:browser")
    assert row.actor_id is None and row.payload["by"] == "auto:browser"


async def test_getting_a_question_for_an_unknown_task_is_not_found(sessionmaker):
    async with sessionmaker() as session, session.begin():
        assert await code_of(tasks.get_owner_question(session, uuid.uuid4())) == ErrorCode.not_found


async def test_list_owner_questions_collects_open_asks_and_drops_answered_ones(sessionmaker):
    async with sessionmaker() as session, session.begin():
        created, started, current = await running(session, uuid.uuid4())
        assert await tasks.list_owner_questions(session) == []

        option = choice("Вариант A")
        waiting = await ask(session, created, started, current.revision, choices=[option])
        (item,) = await tasks.list_owner_questions(session)
        assert item["task_id"] == created.task_id
        assert item["question_id"] == waiting.wait.question_id
        assert item["question"] == "Какой вариант?"
        assert item["choices"] == [{"choice_id": option["choice_id"], "label": "Вариант A"}]
        assert item["revision"] == waiting.revision and item["goal_preview"]

        done = await tasks.answer_owner(
            session, created.task_id, expected_revision=waiting.revision,
            question_id=waiting.wait.question_id, text="Берём А",
        )
        assert done.state == "queued"
        assert await tasks.list_owner_questions(session) == []  # отвеченный вопрос из списка уходит
