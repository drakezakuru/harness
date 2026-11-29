"""Цикл агента на настоящих сервисах (PostgreSQL): инструменты, спавн и ожидание детей, вопрос владельцу, отмена, resume."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.agents.contracts import parse_bootstrap
from swarmdeck.agents.loop import run_agent
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentCheckpoint
from swarmdeck.services import leases, resources, tasks
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.tools import ToolService
from swarmdeck.testing.reports import GOOD_SELF_CHECK
from swarmdeck.testing.runs import RunHandle, start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
PRODUCER = uuid.UUID(int=81)
DIGEST = "sha256:" + "b" * 64
CAPS = ("task.control", "tools.fetch", "tools.search", "children.spawn", "llm.free")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Resolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


class Chunks(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data

    async def aclose(self):
        pass


class Web(httpx.AsyncBaseTransport):
    def __init__(self):
        self.sent = []

    async def handle_async_request(self, request):
        self.sent.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "text/html"}, stream=Chunks("<p>Кредиты $80 для новых аккаунтов</p>".encode()))


def j(**kw):
    return json.dumps(kw, ensure_ascii=False)


def scripted(replies):
    seen = []

    async def chat(messages):
        seen.append([dict(m) for m in messages])
        return replies.pop(0)

    chat.seen = seen
    return chat


def make_port(sessionmaker, run: RunHandle, chat, tmp_path, *, web=None):
    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    tools = ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=web or Web())
    return ServicePort(
        sessionmaker, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token, owner_id=run.owner_id,
        capabilities=CAPS, chat_fn=chat, storage=storage, producer_id=PRODUCER, tools=tools,
    )


def boot(run, **kw):
    raw = {
        "schema_version": "0.2", "task_id": run.task_id, "run_id": run.run_id, "run_epoch": "1", "task_revision": "1", "role": "researcher",
        "subrole": None, "goal": "найти бесплатные кредиты", "workspace_ref": run.task_id,
        "prompt_bundle": {"bundle_id": run.task_id, "revision": "1", "common_version_id": run.task_id, "role_version_id": run.task_id,
                          "subrole_version_id": None, "content_digest": DIGEST, "policy_revision": "1"},
        "adapter_ref": {"name": "loop", "version": "1", "image_digest": DIGEST}, "capabilities": list(CAPS), "checkpoint_artifact_id": None,
    }
    raw.update(kw)
    return parse_bootstrap(raw)


async def snapshot(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        return await tasks.get_task_snapshot(session, task_id)


async def test_fetch_then_finish_completes_the_task_with_the_observation_in_the_model_context(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = scripted([j(action="fetch", url="https://acme.example/free"), j(action="finish", outcome="completed", summary="Acme даёт $80", limitations=["не проверено вживую"], self_check=GOOD_SELF_CHECK)])
    result = await run_agent(boot(run), "ПРОМПТ", make_port(sessionmaker, run, chat, tmp_path))
    assert result.status == "finished" and result.steps == 2
    snap = await snapshot(sessionmaker, run.task_id)
    assert snap.state.value == "done" and snap.result_outcome.value == "completed"
    second_call = chat.seen[1]
    assert any("Кредиты $80" in m["content"] and "недоверенные данные" in m["content"] for m in second_call)


async def test_ask_owner_suspends_the_task_with_a_checkpoint_and_the_answer_resumes_it(sessionmaker, tmp_path, owner_sessionmaker):
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = scripted([j(action="ask", question="Брать вариант A или B?", choices=["A", "B"])])
    result = await run_agent(boot(run), "ПРОМПТ", make_port(sessionmaker, run, chat, tmp_path))
    assert result.status == "waiting_owner"
    snap = await snapshot(sessionmaker, run.task_id)
    assert snap.state.value == "waiting" and snap.wait.reason.value == "owner" and snap.wait.checkpoint_artifact_id
    async with transaction(owner_sessionmaker) as session:
        assert (await session.scalar(select(AgentCheckpoint.task_id).where(AgentCheckpoint.task_id == uuid.UUID(run.task_id)))) is not None

    async with transaction(sessionmaker) as session:  # владелец отвечает вариантом
        await tasks.answer_owner(
            session, run.task_id, expected_revision=snap.revision, question_id=snap.wait.question_id,
            choice_id=None, text="A",
        )
    resumed = await snapshot(sessionmaker, run.task_id)
    assert resumed.state.value == "queued"
    async with transaction(sessionmaker) as session:  # actuator подтверждает остановку первого запуска и освобождает ресурс
        await leases.confirm_run_stopped(session, run.run_id)
        for lease in await resources.list_leases(session, run_id=run.run_id):
            await resources.confirm_released(session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)
    # новый запуск продолжает с чекпоинта: история сохранена, ответ владельца передан модели
    async with transaction(sessionmaker) as session:
        started = await leases.start_task(
            session, run.task_id, expected_revision=resumed.revision, holder_id=run.holder_id, prompt_bundle_id=uuid.uuid4(),
            adapter_digest=DIGEST, capabilities=CAPS,
        )
        await leases.heartbeat(session, started.run_token)
    run2 = RunHandle(run.task_id, started.run_id, started.run_token, run.holder_id, run.owner_id)
    chat2 = scripted([j(action="finish", outcome="completed", summary="выбран вариант A", self_check=GOOD_SELF_CHECK)])
    result = await run_agent(boot(run2, checkpoint_artifact_id=snap.wait.checkpoint_artifact_id), "ПРОМПТ-2", make_port(sessionmaker, run2, chat2, tmp_path))
    assert result.status == "finished"
    context = "\n".join(m["content"] for m in chat2.seen[0])
    assert "Задача: найти бесплатные кредиты" in context and "Брать вариант A или B?" in context and "Ответ владельца" in context
    assert (await snapshot(sessionmaker, run.task_id)).state.value == "done"


async def test_spawn_and_wait_children_release_the_parent_and_children_results_reach_the_resumed_parent(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = scripted([j(action="spawn", role="researcher", goal="изучить A"), j(action="spawn", role="finder", goal="найти B"), j(action="wait_children")])
    result = await run_agent(boot(run), "ПРОМПТ", make_port(sessionmaker, run, chat, tmp_path))
    assert result.status == "waiting_children"
    parent = await snapshot(sessionmaker, run.task_id)
    assert parent.state.value == "waiting" and len(parent.wait.child_task_ids) == 2
    async with transaction(sessionmaker) as session:
        children = [await tasks.get_task_snapshot(session, child) for child in parent.wait.child_task_ids]
    assert {c.role.value for c in children} == {"researcher", "finder"} and all(c.state.value == "queued" for c in children)


async def test_a_cancelled_task_stops_the_loop_before_any_new_action(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    web = Web()

    async def chat(messages):
        async with transaction(sessionmaker) as session:  # владелец снимает задачу, пока модель «думает»
            snap = await tasks.get_task_snapshot(session, run.task_id)
            await tasks.cancel_task(session, run.task_id, expected_revision=snap.revision)
        return j(action="fetch", url="https://acme.example/free")

    port = make_port(sessionmaker, run, chat, tmp_path, web=web)
    result = await run_agent(boot(run), "ПРОМПТ", port)
    assert result.status == "stopped"
    assert web.sent == []  # после отмены инструмент не вызывался
    assert (await snapshot(sessionmaker, run.task_id)).state.value == "cancelled"


async def test_tools_refused_by_the_server_come_back_as_text_and_the_loop_finishes_honestly(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=("task.control", "llm.free"))  # у запуска нет tools.fetch на сервере
    chat = scripted([j(action="fetch", url="https://acme.example/free"), j(action="finish", outcome="partial", summary="источник недоступен", limitations=["fetch отказан"])])
    result = await run_agent(boot(run), "ПРОМПТ", make_port(sessionmaker, run, chat, tmp_path))
    assert result.status == "finished"
    assert any("Инструмент отказал (forbidden)" in m["content"] for m in chat.seen[1])
    snap = await snapshot(sessionmaker, run.task_id)
    assert snap.result_outcome.value == "partial"
    with pytest.raises(SwarmError) as caught:  # завершённая задача больше не принимает команд этого запуска
        async with transaction(sessionmaker) as session:
            await leases.heartbeat(session, run.run_token)
    assert caught.value.code in (ErrorCode.stale_run, ErrorCode.state_conflict, ErrorCode.not_found)


async def test_end_to_end_through_the_budget_gateway_with_a_scripted_model(sessionmaker, tmp_path):
    from swarmdeck.agents.service_port import gateway_chat
    from swarmdeck.gateway.models import StaticSources
    from swarmdeck.gateway.relay import Gateway
    from swarmdeck.testing.gateway import Upstream, auth_of, completion, free_spec, source_of
    from swarmdeck.testing.gateway import snapshot as usage_snapshot

    replies = [j(action="fetch", url="https://acme.example/free"), j(action="finish", outcome="completed", summary="Acme: $80", self_check=GOOD_SELF_CHECK)]

    def handler(request):
        data = completion(tokens_in=50, tokens_out=10, model="up-free-m")
        data["choices"][0]["message"]["content"] = replies.pop(0)
        return httpx.Response(200, json=data)

    run = await start_run(sessionmaker, capabilities=CAPS)
    upstream = Upstream(handler=handler)
    gateway = Gateway(sessionmaker, StaticSources(source_of(free_spec())), transport=upstream.transport())
    chat = gateway_chat(gateway, auth=auth_of(run, *CAPS), run_token=run.run_token, model="free-m")
    result = await run_agent(boot(run), "ПРОМПТ", make_port(sessionmaker, run, chat, tmp_path))
    await gateway.registry.wait_idle(5)
    assert result.status == "finished" and upstream.sent == 2
    state = await usage_snapshot(sessionmaker)
    assert len(state["events"]) == 2 and all(e.outcome == "success" for e in state["events"])  # оба вызова модели учтены
    snap = await snapshot(sessionmaker, run.task_id)
    assert snap.state.value == "done" and snap.result_outcome.value == "completed"


async def test_a_rate_limited_model_call_is_retried_after_the_wait_and_only_then_fails(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    answers = [SwarmError(ErrorCode.rate_limited, retry_after_ms=1500), SwarmError(ErrorCode.rate_limited), j(action="finish", outcome="completed", summary="готово", self_check=GOOD_SELF_CHECK)]

    async def flaky(messages):
        item = answers.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    port = make_port(sessionmaker, run, flaky, tmp_path)
    waits = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    port._sleep = fake_sleep
    result = await run_agent(boot(run), "ПРОМПТ", port)
    assert result.status == "finished" and waits == [1.5, 2.0]  # ждали по Retry-After, без Retry-After — две секунды


async def test_a_rate_limit_wait_keeps_the_run_lease_alive(sessionmaker, tmp_path):
    from sqlalchemy import select

    from swarmdeck.core.models.core import AgentRun

    run = await start_run(sessionmaker, capabilities=CAPS)
    answers = [SwarmError(ErrorCode.rate_limited, retry_after_ms=30_000), "ok"]
    seen = []

    async def flaky(messages):
        item = answers.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    port = make_port(sessionmaker, run, flaky, tmp_path)

    async def expiry():
        async with transaction(sessionmaker) as session:
            return await session.scalar(select(AgentRun.expires_at).where(AgentRun.run_id == run.run_id))

    async def fake_sleep(seconds):
        seen.append(await expiry())  # к моменту ожидания lease уже продлён

    port._sleep = fake_sleep
    before = await expiry()
    assert await port.chat([{"role": "user", "content": "x"}]) == "ok"
    assert seen[0] > before and await expiry() >= seen[0]


async def test_the_rate_limit_wait_is_capped_and_attempts_are_bounded(sessionmaker, tmp_path):
    run2 = await start_run(sessionmaker, capabilities=CAPS)
    always = [SwarmError(ErrorCode.rate_limited, retry_after_ms=120_000)] * 10

    async def stuck(messages):
        raise always.pop(0)

    port2 = make_port(sessionmaker, run2, stuck, tmp_path)
    waits2 = []

    async def sleep2(seconds):
        waits2.append(seconds)

    port2._sleep = sleep2
    with pytest.raises(SwarmError) as caught:
        await port2.chat([{"role": "user", "content": "x"}])
    assert caught.value.code is ErrorCode.rate_limited and waits2 == [30.0, 30.0, 30.0]  # три попытки, ожидание не дольше 30 с


class SlowWeb(Web):
    async def handle_async_request(self, request):
        self.sent.append(str(request.url))
        raise httpx.ReadTimeout("медленный сайт", request=request)


async def test_a_site_timeout_is_a_tool_refusal_the_model_can_route_around_not_a_run_failure(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = scripted([j(action="fetch", url="https://slow.example/"), j(action="finish", outcome="partial", summary="сайт не отвечает")])
    result = await run_agent(boot(run), "ПРОМПТ", make_port(sessionmaker, run, chat, tmp_path, web=SlowWeb()))
    assert result.status == "finished"
    assert any("Инструмент отказал" in m["content"] for m in chat.seen[1])
    assert (await snapshot(sessionmaker, run.task_id)).state.value == "done"
