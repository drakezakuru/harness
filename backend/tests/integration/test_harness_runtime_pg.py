"""B1 на настоящем PostgreSQL: C01-диспетчер, реальный Worker, `HarnessActuator`, поток `harness.loop`, файловая система.

Реально: cookie/CSRF-приложение (вход, активация ревизии, создание задачи), диспетчер и lease'ы, bind/begin_execution,
копия неизменяемого входа, цикл харнесса, публикация результата, шлюз моделей с резервом и учётом, rsync.
Подставлено только: источник модели (httpx.MockTransport, детерминированный СИНТЕТИЧЕСКИЙ endpoint — это не прогон
настоящей настроенной модели и не JEV) и ssh (локальный путь rsync; ssh покрыт loopback-тестом harness).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
from sqwidix.owner_client import HttpSwarmdeckClient
from sqwidix.sync_transport import TransportError, download_run_result
from sqwidix.workspace_manifest import make_entry, parse_canonical_bytes
from sqlalchemy import func, select, text

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, ExternalOperation, Task
from swarmdeck.core.models.harness_results import HarnessResult
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.core.models.royal import ChatSession
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.runtime import sqwidix as harness_module
from swarmdeck.runtime.actuator import InProcessActuator
from swarmdeck.runtime.composite import CompositeActuator
from swarmdeck.runtime.harness import HarnessActuator
from swarmdeck.runtime.worker import Worker
from swarmdeck.services import harness_bindings, harness_runtime, leases, prompts, system
from swarmdeck.services.harness_workspace_store import WorkspaceStore
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.services.planning import RolePlanner
from swarmdeck.testing.gateway import Upstream, completion, free_spec, source_of
from swarmdeck.wire.errors import SwarmError
from tests.integration.test_harness_upload_transport_pg import HOST_FP, HOST_LINE, Bridge, make_cfg
from tests.integration.test_harness_workspace_activation_pg import (
    OLD,
    OWNER,
    PASSWORD,
    envelope,
    login,
    to_active,
)
from tests.integration.test_orchestrator import boot

pytestmark = pytest.mark.pg
# Звенья цепочки, которые проверяет тест миграции. Головой 0083 быть не обязана: номер головы
# меняется с каждой новой миграцией, поэтому он нигде не фиксируется.
WORKSPACE_REVISIONS_REVISION = "0082"
RESULTS_REVISION = "0083"
FOREIGN = uuid.UUID(int=9102)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def owner_sessions(sessionmaker):
    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"e" * 32)
    async with transaction(sessionmaker) as session:
        await sessions.set_password(session, PASSWORD)
    return sessions


@pytest.fixture
def store(tmp_path):
    return WorkspaceStore(tmp_path / "ws")


@pytest.fixture
async def app_client(sessionmaker, owner_sessions, store):
    app = create_app(sessionmaker, CookieSessionAuthenticator(owner_sessions), owner_sessions=owner_sessions,
                     feed_signing_key=b"f" * 32)
    app.state.harness_workspace_store = store
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.83", 1)),
                                 base_url="https://test") as client:
        yield client


@pytest.fixture
async def node_id(owner_sessionmaker):
    node = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        session.add(RoyNode(node_id=node, name="b1-own", owner_id=OWNER, host="203.0.113.10", api_base="http://127.0.0.1:8000",
                            roles=["swarmdeck"], max_agents=2, token_hash="synthetic-node-hash", ssh_port=2222,
                            ssh_user="worker", ssh_fingerprint=HOST_FP, enabled=True))
    return node


@pytest.fixture
async def chat_id(owner_sessionmaker):
    chat = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        session.add(ChatSession(id=chat, created_by=OWNER, title="B1"))
    return chat


class Resolver:
    """Какая модель по роли: бесплатная или платная (важная задача)."""

    def __init__(self, free="free-m", paid="paid-m"):
        self.free, self.paid = free, paid

    async def resolve(self, role, important):
        return self.paid if important else self.free


def act(name, **params):
    return json.dumps({"action": name, "params": params}, ensure_ascii=False)


class Model:
    """Детерминированный СИНТЕТИЧЕСКИЙ endpoint: ответы по очереди; `gate` задерживает ответ (модель «думает»)."""

    def __init__(self, replies, *, usage=(100, 20)):
        self.replies, self.usage, self.gate, self.entered = list(replies), usage, None, 0

    async def __call__(self, request):
        self.entered += 1
        if self.gate is not None:
            await self.gate.wait()
        text_ = self.replies.pop(0) if self.replies else act("finish", summary="конец", partial=True)
        body = completion(*(self.usage if self.usage else (None, None)))
        body["choices"][0]["message"]["content"] = text_
        return httpx.Response(200, json=body)


class Stack:
    def __init__(self, sessionmaker, store, tmp_path, model, specs, **kw):
        self.model, self.sm, self.store = model, sessionmaker, store
        self.upstream = Upstream(model)
        self.gateway = Gateway(sessionmaker, StaticSources(source_of(*specs)), transport=self.upstream.transport())
        self.holder = uuid.uuid4()
        self.kw = kw
        self.tmp = tmp_path
        self.harness = self.new_actuator()
        self.worker = self.new_worker(self.harness)

    def new_actuator(self, cls=HarnessActuator, **kw):
        return cls(self.sm, self.gateway, self.store, self.tmp / "runs", Resolver(), heartbeat_every=0.1,
                   max_steps=20, **{**self.kw, **kw})

    def new_worker(self, harness, holder=None):
        composite = CompositeActuator(InProcessActuator(self.sm, lambda *a: None), None, harness)
        planner = RolePlanner(self.sm, adapter_digest="sha256:" + "a" * 64, supported_roles=frozenset(),
                              harness_adapter_digest=harness_runtime.ADAPTER_DIGEST)
        return Worker(self.sm, planner, composite, holder_id=holder or self.holder)

    async def close(self):
        await self.gateway.registry.wait_idle(5)
        await self.gateway.aclose()


@pytest.fixture
async def make_stack(sessionmaker, store, tmp_path):
    stacks = []

    async def factory(replies, *specs, usage=(100, 20), **kw):
        await boot(sessionmaker)
        async with transaction(sessionmaker) as session:
            await prompts.seed_defaults(session, author_id=OWNER)
        stack = Stack(sessionmaker, store, tmp_path, Model(replies, usage=usage), specs or (free_spec(),), **kw)
        stacks.append(stack)
        return stack

    yield factory
    for stack in stacks:
        for actuator in {stack.harness, *[w._actuator.harness for w in [stack.worker]]}:
            for live in actuator._live.values():
                live.stop.set()
            await actuator.shutdown()
        await stack.close()


async def new_task(client, headers, node, chat, ref, *, important=False, goal="Stage05 task", role="coder"):
    body = envelope(OLD | dict(goal=goal, important=important, role=role, execution="harness", server_id=str(node),
                               chat_session_id=str(chat), workspace_revision=ref))
    response = await client.post("/api/tasks", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["entity_ref"]["id"])


@pytest.fixture
async def ready(app_client, node_id, chat_id, store):
    headers = await login(app_client)
    upload_id, ref = await to_active(app_client, headers, node_id, store)
    return headers, ref


async def settle(worker, predicate, *, wait_seconds=25.0):
    end = time.monotonic() + wait_seconds
    while time.monotonic() < end:
        await worker.tick()
        if await predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("не дождались условия")


async def task_row(sm, task_id):
    async with transaction(sm) as session:
        return await session.get(Task, task_id, populate_existing=True)


async def runs_of(sm, task_id):
    async with transaction(sm) as session:
        rows = (await session.scalars(select(AgentRun).where(AgentRun.task_id == task_id).order_by(AgentRun.attempt_no)
                                      .execution_options(populate_existing=True))).all()
        return list(rows)


def all_quiescent(sm, task_id):
    """Квитанции закрывает хвост `_run`/reap уже ПОСЛЕ finish_task: перед проверкой receipt ждём физического подтверждения."""
    async def check():
        runs = await runs_of(sm, task_id)
        return bool(runs) and all(harness_bindings.NAMESPACE in r.adapter and harness_bindings.Receipt.model_validate(
            r.adapter[harness_bindings.NAMESPACE]).state == "quiescent" for r in runs)
    return check


def tree(root: Path):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mode & 0o777) for p in sorted(root.rglob("*")) if p.is_file()}


def done(sm, task_id, *states):
    async def check():
        return (await task_row(sm, task_id)).state in (states or ("done", "failed"))
    return check


SCRIPT = [act("write", path="src/new.py", content="print('b1')\n"), act("write", path="docs/readme", content="changed"),
          act("finish", summary="готово: файлы записаны")]


# ---- сквозной прогон ---------------------------------------------------------------------------------------------

async def test_end_to_end_run_publishes_verified_result_and_input_stays_immutable(
    make_stack, ready, app_client, node_id, chat_id, store, sessionmaker, owner_sessionmaker, tmp_path
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    before = tree(store.published_path(ref))
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await app_client.post("/api/auth/logout", headers=headers)  # клиент владельца ушёл: runtime принадлежит серверу
    await settle(stack.worker, done(sessionmaker, task_id))
    task = await task_row(sessionmaker, task_id)
    assert task.state == "done" and task.result_outcome == "completed" and "готово" in task.result["summary"]
    assert stack.model.entered == 3 and stack.upstream.sent == 3
    assert tree(store.published_path(ref)) == before  # вход неизменяем

    await settle(stack.worker, all_quiescent(sessionmaker, task_id))
    (run,) = await runs_of(sessionmaker, task_id)
    assert run.status == "finished" and run.adapter["digest"] == harness_runtime.ADAPTER_DIGEST  # соседний ключ JSONB жив
    receipt = harness_bindings.Receipt.model_validate(run.adapter[harness_bindings.NAMESPACE])
    assert receipt.state == "quiescent" and receipt.receipt_id and receipt.physical_ack_id  # физическое отсутствие подтверждено
    async with transaction(sessionmaker) as session:
        result = await session.scalar(select(HarnessResult))
        assert (result.owner_id, result.node_id, result.task_id, result.run_id) == (OWNER, node_id, task_id, run.run_id)
        assert result.input_revision == ref and result.files_count == 2
        assert result.evidence["unknown_usage_calls"] == 0 and result.evidence["model_calls"] == 3
    published = store.root / result.remote_path
    assert tree(published) == {"src/new.py": (b"print('b1')\n", 0o600), "docs/readme": (b"changed", 0o600)}
    assert (tmp_path / "runs" / str(task_id) / f"attempt-{run.attempt_no}" / "work" / "src" / "new.py").exists()  # копия входа попытки

    # маршрут и клиент: манифест проверен строго; скачанные байты сверены по sha256
    client = HttpSwarmdeckClient("https://owner.invalid")
    client._opener.add_handler(Bridge(app_client, asyncio.get_running_loop()))
    await asyncio.to_thread(client.login, PASSWORD)
    got = await asyncio.to_thread(client.run_result, str(run.run_id))
    assert got.result_digest == result.result_digest and got.input_digest == result.input_digest
    assert [f.path for f in got.files] == ["docs/readme", "src/new.py"] and got.deleted == ()
    cfg, work, key = make_cfg(tmp_path, store, node_id)

    def local(argv, **kw):
        argv = [a for a in argv if not a.startswith("--rsh=")]
        argv[-2] = argv[-2].split(":", 1)[1]
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)

    out = await asyncio.to_thread(download_run_result, cfg, owner_id="owner-c1", result=got, staging_id="dl1",
                                  key_resolver=lambda r: key, known_hosts_lines=[HOST_LINE], runner=local)
    downloaded = Path(out.download.local_staging_dir)
    assert tree(downloaded) == tree(published) and out.result_digest == result.result_digest
    # подмена байт на сервере после публикации: скачивание отклоняется и нового staging не остаётся
    target = published / "src" / "new.py"
    os.chmod(target, 0o644)
    target.write_bytes(b"TAMPERED")
    with pytest.raises(TransportError):
        await asyncio.to_thread(download_run_result, cfg, owner_id="owner-c1", result=got, staging_id="dl2",
                                key_resolver=lambda r: key, known_hosts_lines=[HOST_LINE], runner=local)
    assert not (work / ".harness-staging" / "downloads" / "dl2").exists()


async def test_result_route_is_owner_scoped_and_absent_before_a_result_exists(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await settle(stack.worker, done(sessionmaker, task_id))
    (run,) = await runs_of(sessionmaker, task_id)
    ok = await app_client.get(f"/api/harness/runs/{run.run_id}/result", headers=headers)
    assert ok.status_code == 200 and ok.json()["data"]["download"]["node_id"] == str(node_id)
    assert (await app_client.get(f"/api/harness/runs/{uuid.uuid4()}/result", headers=headers)).status_code == 404
    jar = dict(app_client.cookies)
    app_client.cookies.clear()
    assert (await app_client.get(f"/api/harness/runs/{run.run_id}/result")).status_code in (401, 403)
    for name, value in jar.items():
        app_client.cookies.set(name, value)
    async with transaction(owner_sessionmaker) as session:  # результат чужого владельца неотличим от отсутствующего
        await session.execute(text("ALTER TABLE harness_results DISABLE TRIGGER harness_results_guard"))
        await session.execute(text("UPDATE harness_results SET owner_id = :o"), {"o": FOREIGN})
        await session.execute(text("ALTER TABLE harness_results ENABLE TRIGGER harness_results_guard"))
    assert (await app_client.get(f"/api/harness/runs/{run.run_id}/result", headers=headers)).status_code == 404


async def test_results_are_immutable_and_recorded_once_per_run(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker
):
    from swarmdeck.services import harness_results

    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await settle(stack.worker, done(sessionmaker, task_id))
    (run,) = await runs_of(sessionmaker, task_id)
    async with transaction(sessionmaker) as session:
        row = await session.scalar(select(HarnessResult))
        with pytest.raises(Exception, match="permission denied"):  # у runtime нет UPDATE/DELETE
            await session.execute(text("UPDATE harness_results SET files_count = 0"))
    async with transaction(owner_sessionmaker) as session:
        with pytest.raises(Exception, match="immutable"):  # и владелец БД упирается в триггер
            await session.execute(text("UPDATE harness_results SET files_count = 0"))
    async with transaction(sessionmaker) as session:
        files = parse_canonical_bytes(bytes(row.result_manifest))
        again = await harness_results.record_result(
            session, owner_id=OWNER, node_id=node_id, task_id=task_id, run_id=run.run_id, input_revision=ref,
            input_digest=row.input_digest, files=files, deleted=(), evidence={})
        assert again.result_id == row.result_id  # идемпотентно
        other = (make_entry("x.txt", 1, "0" * 64, 0o644),)
        with pytest.raises(SwarmError):
            await harness_results.record_result(
                session, owner_id=OWNER, node_id=node_id, task_id=task_id, run_id=run.run_id, input_revision=ref,
                input_digest=row.input_digest, files=other, deleted=(), evidence={})
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(HarnessResult)) == 1
    assert row.files_count == 2


# ---- begin_execution: один вход, commit до runtime ---------------------------------------------------------------

async def start_one(stack, task_id):
    """Один проход диспетчера БЕЗ launcher'а: C01 создал AgentRun, исполнитель ещё не входил."""
    from swarmdeck.services import orchestrator

    class Capture:
        supports_harness = True
        got = []

        async def launch(self, started, candidate):
            self.got.append((started, candidate))
            return orchestrator.LaunchOutcome("started")

    capture = Capture()
    lead = await stack.worker._lead()
    await orchestrator.dispatch_cycle(stack.sm, lead, stack.worker._planner, capture)
    (started, candidate), = capture.got
    return started, candidate


async def test_two_workers_for_one_attempt_make_exactly_one_runtime_entry(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, monkeypatch
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    started, candidate = await start_one(stack, task_id)
    entries = []
    real = harness_module.run_server_task

    def counting(**kw):
        entries.append(kw["session_id"])
        return real(**kw)

    monkeypatch.setattr(harness_module, "run_server_task", counting)
    second = stack.new_actuator()
    outcomes = await asyncio.gather(stack.harness.launch(started, candidate), second.launch(started, candidate),
                                    stack.harness.launch(started, candidate))
    assert [o.kind for o in outcomes] == ["started"] * 3
    await settle(stack.worker, done(sessionmaker, task_id))
    assert len(entries) == 1 and stack.model.entered == 3  # один runtime, один набор вызовов модели
    assert not second._live and (await task_row(sessionmaker, task_id)).state == "done"
    (run,) = await runs_of(sessionmaker, task_id)
    assert run.status == "finished"


async def test_commit_failure_of_begin_execution_enters_nothing_and_the_retry_runs(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, tmp_path, monkeypatch
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    real = harness_bindings.begin_execution
    failing = {"on": True}

    async def broken(*a, **kw):
        result = await real(*a, **kw)
        if failing["on"]:
            raise RuntimeError("commit lost")  # транзакция откатывается: квитанции нет
        return result

    monkeypatch.setattr(harness_bindings, "begin_execution", broken)
    await stack.worker.tick()
    first = (await runs_of(sessionmaker, task_id))[0]
    assert first.status == "failed" and harness_bindings.NAMESPACE not in first.adapter  # ничего не зафиксировано
    assert stack.model.entered == 0 and not (tmp_path / "runs" / str(task_id)).exists()
    assert (await task_row(sessionmaker, task_id)).state == "queued"
    failing["on"] = False
    await settle(stack.worker, done(sessionmaker, task_id))
    assert (await task_row(sessionmaker, task_id)).state == "done" and stack.model.entered == 3


async def test_failure_after_commit_before_runtime_closes_the_receipt_and_allows_a_new_run(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, tmp_path, monkeypatch
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    calls = {"n": 0}
    real = HarnessActuator._prepare_dir

    def broken(self, revision_ref, work):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("диск недоступен")
        return real(self, revision_ref, work)

    monkeypatch.setattr(HarnessActuator, "_prepare_dir", broken)
    await stack.worker.tick()
    first = (await runs_of(sessionmaker, task_id))[0]
    receipt = harness_bindings.Receipt.model_validate(first.adapter[harness_bindings.NAMESPACE])
    assert first.status == "failed" and receipt.state == "quiescent"  # receipt закоммичен, runtime не входил, отсутствие наблюдено
    assert stack.model.entered == 0 and not (tmp_path / "runs" / str(task_id)).exists()
    await settle(stack.worker, done(sessionmaker, task_id))
    assert (await task_row(sessionmaker, task_id)).state == "done" and len(await runs_of(sessionmaker, task_id)) == 2


async def test_launcher_crash_after_commit_is_unknown_and_never_blindly_restarted(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker, monkeypatch
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)

    class Crashing(HarnessActuator):
        async def _launch(self, started, run_id):
            async with transaction(self._sm) as session:
                prepared = await harness_runtime.prepare(session, run_id)
            async with transaction(self._sm) as session:
                await harness_runtime.begin(session, prepared, started.run_token)  # receipt закоммичен
            raise RuntimeError("процесс упал до входа в runtime")

    crashed = stack.new_actuator(Crashing)
    worker = stack.new_worker(crashed)
    await worker.tick()
    (first,) = await runs_of(sessionmaker, task_id)
    task = await task_row(sessionmaker, task_id)
    assert stack.model.entered == 0
    assert task.state == "waiting" and first.status in ("stopping", "cancelled")  # неизвестный исход ждёт сверки, не очередь
    receipt = harness_bindings.Receipt.model_validate(first.adapter[harness_bindings.NAMESPACE])
    assert receipt.state == "execution_unknown"
    # без доказанного отсутствия новый запуск bind'а не получит, даже когда задача снова в очереди
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE tasks SET state = 'queued', wait_id = NULL, active_run_id = NULL WHERE id = :t"), {"t": task_id})
    for _ in range(4):
        await worker.tick()
    assert stack.model.entered == 0
    assert all(r.status in ("failed", "cancelled", "stopping") for r in await runs_of(sessionmaker, task_id))
    # доверенная сверка: процесса нет (он «упал»), срок ожидания вышел — квитанция закрывается и задача исполняется
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE agent_runs SET finished_at = now() - interval '10 minutes' WHERE run_id = :r"), {"r": first.run_id})
    await settle(stack.worker, done(sessionmaker, task_id), wait_seconds=40)
    assert (await task_row(sessionmaker, task_id)).state == "done" and stack.model.entered == 3
    reopened = (await runs_of(sessionmaker, task_id))[0]
    assert harness_bindings.Receipt.model_validate(reopened.adapter[harness_bindings.NAMESPACE]).state == "quiescent"


# ---- сбой публикации, перезапуск процесса, эпохи ------------------------------------------------------------------

def no_result_files(store):
    return not (store.root / "results").exists() or not list((store.root / "results").glob("*/*/*/*"))


async def _results(sm):
    async with transaction(sm) as session:
        return await session.scalar(select(func.count()).select_from(HarnessResult))


@pytest.mark.parametrize("broken", ["compute_result", "record_result"])
async def test_crash_after_runtime_before_result_fails_the_task_and_leaves_no_trace(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, store, monkeypatch, broken
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    if broken == "compute_result":
        def boom(*a, **kw):
            raise OSError("диск недоступен при публикации")
        monkeypatch.setattr(harness_module, "compute_result", boom)
    else:
        async def boom(*a, **kw):  # байты уже скопированы, строка результата не записывается: транзакция откатывается
            raise RuntimeError("запись результата потеряна")
        monkeypatch.setattr(harness_module.harness_results, "record_result", boom)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await settle(stack.worker, done(sessionmaker, task_id, "failed"))
    await settle(stack.worker, all_quiescent(sessionmaker, task_id))
    task = await task_row(sessionmaker, task_id)
    assert task.state == "failed" and stack.model.entered == 3  # runtime отработал, результата нет
    assert await _results(sessionmaker) == 0 and no_result_files(store)  # ни строки, ни байт «опубликованного» результата
    (run,) = await runs_of(sessionmaker, task_id)
    receipt = harness_bindings.Receipt.model_validate(run.adapter[harness_bindings.NAMESPACE])
    assert run.status == "failed" and receipt.state == "quiescent" and not stack.harness.live_run_ids()
    # квитанция закрыта: bind новой попытки возможен (не заблокирован висящим запуском)
    async with transaction(sessionmaker) as session:
        assert not await harness_runtime.has_unreconciled_run(session, task_id)


async def test_lease_revoked_between_loop_end_and_publish_publishes_nothing(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, store, monkeypatch
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    real = HarnessActuator._publish
    seen = []

    async def revoke_first(self, started, prepared, report, run_dir):
        seen.append(prepared.run_id)
        async with transaction(self._sm) as session:
            assert await leases.revoke_lease(session, prepared.run_id)
            control = await system.get_system_control(session)  # повтор запрещён: проверяем именно остановленный запуск
            await system.pause_system(session, expected_revision=control.revision, reason="тест B1: публикация после отзыва")
        return await real(self, started, prepared, report, run_dir)

    monkeypatch.setattr(HarnessActuator, "_publish", revoke_first)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    for _ in range(60):
        await stack.worker.tick()
        if seen and not stack.harness.live_run_ids():
            break
        await asyncio.sleep(0.1)
    assert len(seen) == 1 and not stack.harness.live_run_ids()
    assert await _results(sessionmaker) == 0 and no_result_files(store)
    assert (await task_row(sessionmaker, task_id)).state != "done"
    (run, *_) = await runs_of(sessionmaker, task_id)
    assert run.status != "finished" or (await task_row(sessionmaker, task_id)).result_outcome is None


async def test_process_restart_recovers_the_lost_run_and_enters_runtime_only_after_the_receipt_is_reconciled(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker
):
    """Настоящий перезапуск: процесс умер сразу после commit receipt (run `starting`, потока нет). Новые Worker и actuator
    (пустой `_live`, тот же holder) поднимаются recovery; вход в runtime только после закрытия квитанции сверкой."""
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    started, _candidate = await start_one(stack, task_id)
    async with transaction(sessionmaker) as session:
        prepared = await harness_runtime.prepare(session, started.run_id if isinstance(started.run_id, uuid.UUID) else uuid.UUID(started.run_id))
    async with transaction(sessionmaker) as session:
        await harness_runtime.begin(session, prepared, started.run_token)
    # --- процесс «умер»: старый actuator не вызывается никогда; новый стек с тем же holder ---
    fresh = stack.new_actuator()
    assert fresh._live == {}
    worker = stack.new_worker(fresh)
    await worker.tick()  # recover_after_boot → recover_lost_run
    (first,) = await runs_of(sessionmaker, task_id)
    assert first.status == "lost"  # recover_lost_run: процесса нет, исход неизвестен
    assert harness_bindings.Receipt.model_validate(first.adapter[harness_bindings.NAMESPACE]).state != "quiescent"
    async with transaction(sessionmaker) as session:
        assert await harness_runtime.has_unreconciled_run(session, task_id)  # plan заблокирован
    for _ in range(5):
        await worker.tick()
    assert stack.model.entered == 0 and len(await runs_of(sessionmaker, task_id)) == 1  # runtime не входил, новой попытки нет
    # физическое отсутствие доказано сроком двух lease: reap закрывает квитанцию, и только тогда новый запуск входит
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE agent_runs SET finished_at = now() - interval '10 minutes' WHERE run_id = :r"), {"r": first.run_id})
    # Перевыдача после потери аренды идёт с паузой backoff; тест про порядок reap → новый вход, а не про паузу.
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE tasks SET retry_after = now() - interval '1 second' WHERE id = :t"), {"t": task_id})
    await settle(worker, done(sessionmaker, task_id), wait_seconds=40)
    assert (await task_row(sessionmaker, task_id)).state == "done" and stack.model.entered == 3
    runs = await runs_of(sessionmaker, task_id)
    await settle(worker, all_quiescent(sessionmaker, task_id))
    runs = await runs_of(sessionmaker, task_id)
    assert len(runs) == 2 and await _results(sessionmaker) == 1  # ровно один вход в runtime — у второй попытки
    for run in runs:
        assert harness_bindings.Receipt.model_validate(run.adapter[harness_bindings.NAMESPACE]).state == "quiescent"


@pytest.mark.parametrize("fails", [False, True])
async def test_long_input_copy_keeps_the_lease_alive_and_a_late_copy_failure_is_not_not_started(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, tmp_path, monkeypatch, fails
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    stack.harness._copy_beat_after = 0.1
    real = HarnessActuator._prepare_dir
    beats = []
    real_beat = HarnessActuator._heartbeat

    async def counting(self, token):
        beats.append(time.monotonic())
        return await real_beat(self, token)

    def slow(self, prepared, work):
        time.sleep(0.6)  # неотменяемая копия большого входа
        if fails:
            raise OSError("диск недоступен")
        return real(self, prepared, work)

    monkeypatch.setattr(HarnessActuator, "_prepare_dir", slow)
    monkeypatch.setattr(HarnessActuator, "_heartbeat", counting)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await settle(stack.worker, done(sessionmaker, task_id, "done", "failed"))
    await settle(stack.worker, all_quiescent(sessionmaker, task_id))
    assert len(beats) >= 3  # продлевали во время копии, а не только после неё
    (run, *_) = await runs_of(sessionmaker, task_id)
    task = await task_row(sessionmaker, task_id)
    if fails:  # run уже `running`: честный провал, а не возврат в очередь и не молчаливое «не запущен»
        assert task.state == "failed" and stack.model.entered == 0 and len(await runs_of(sessionmaker, task_id)) == 1
        assert not (tmp_path / "runs" / str(task_id)).exists()
        assert harness_bindings.Receipt.model_validate(run.adapter[harness_bindings.NAMESPACE]).state == "quiescent"
    else:
        assert task.state == "done" and stack.model.entered == 3


@pytest.mark.parametrize("epoch", ["restore_epoch", "stop_epoch"])
async def test_stale_epochs_refuse_entry_and_stop_a_running_runtime(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker, tmp_path, epoch
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    started, candidate = await start_one(stack, task_id)
    async with transaction(owner_sessionmaker) as session:  # эпоха ушла вперёд после создания AgentRun (restore / СТОП)
        await session.execute(text(f"UPDATE system_control SET {epoch} = {epoch} + 1"))
    outcome = await stack.harness.launch(started, candidate)
    assert outcome.kind == "not_started" and "stale" in (outcome.reason or "")
    (run,) = await runs_of(sessionmaker, task_id)
    assert harness_bindings.NAMESPACE not in (run.adapter or {})  # bind/begin не выполнялись
    assert stack.model.entered == 0 and not (tmp_path / "runs" / str(task_id)).exists() and not stack.harness.live_run_ids()


async def test_stop_epoch_bump_while_running_stops_the_thread_without_a_result(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, store
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    stack.model.gate = asyncio.Event()
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await stack.worker.tick()
    for _ in range(100):
        if stack.model.entered:
            break
        await asyncio.sleep(0.05)
    assert stack.model.entered == 1
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.bump_stop_epoch(session, expected_revision=control.revision)
    for _ in range(80):
        if not stack.harness.live_run_ids():
            break
        await asyncio.sleep(0.1)
    assert stack.harness.live_run_ids() == []  # heartbeat отклонён fencing'ом эпохи — поток остановлен
    stack.model.gate.set()
    assert await _results(sessionmaker) == 0 and no_result_files(store)
    assert (await task_row(sessionmaker, task_id)).state != "done"


# ---- остановка, отзыв, чужие узел/чат -----------------------------------------------------------------------------

async def test_revoked_lease_stops_the_thread_cancels_the_model_call_and_writes_no_result(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, store
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    stack.model.gate = asyncio.Event()  # модель «думает»
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await stack.worker.tick()
    for _ in range(100):
        if stack.model.entered:
            break
        await asyncio.sleep(0.05)
    assert stack.model.entered == 1
    (run,) = await runs_of(sessionmaker, task_id)
    async with transaction(sessionmaker) as session:
        assert await leases.revoke_lease(session, run.run_id)
    first = run.run_id

    async def first_gone():
        (one, *_) = await runs_of(sessionmaker, task_id)
        return one.status == "cancelled" and str(first) not in stack.harness.live_run_ids()

    await settle(stack.worker, first_gone, wait_seconds=25)
    async with transaction(sessionmaker) as session:  # отозванный запуск сделал ровно один вызов модели и больше ни одного
        calls = await session.scalar(select(func.count()).select_from(ExternalOperation).where(ExternalOperation.origin_run_id == first))
        assert calls == 1 and await session.scalar(select(func.count()).select_from(HarnessResult)) == 0
    async with transaction(sessionmaker) as session:  # задача вернулась в очередь: новый запуск может стартовать только после сверки
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="тест B1: остановить повторный запуск")
    stack.model.gate.set()
    for _ in range(40):
        if not stack.harness.live_run_ids():
            break
        await stack.worker.tick()
        await asyncio.sleep(0.1)
    assert stack.harness.live_run_ids() == []
    (one, *_) = await runs_of(sessionmaker, task_id)
    assert one.status == "cancelled"
    receipt = harness_bindings.Receipt.model_validate(one.adapter[harness_bindings.NAMESPACE])
    assert receipt.state == "quiescent"
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(HarnessResult)) == 0
    assert not (store.root / "results").exists() or not list((store.root / "results").glob("*/*/*/*"))


async def _flag(value):
    return value


async def test_system_pause_stop_stops_the_runtime_without_a_result(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    stack.model.gate = asyncio.Event()
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await stack.worker.tick()
    for _ in range(100):
        if stack.model.entered:
            break
        await asyncio.sleep(0.05)
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="тест B1")
    for _ in range(60):
        if not stack.harness.live_run_ids():
            break
        await asyncio.sleep(0.1)
    assert stack.harness.live_run_ids() == []
    stack.model.gate.set()
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(HarnessResult)) == 0
    assert (await task_row(sessionmaker, task_id)).state != "done"


@pytest.mark.parametrize("damage", ["node_disabled", "chat_missing_owner", "adapter_mismatch", "revision_forged"])
async def test_wrong_node_chat_adapter_or_revision_never_enters_runtime(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker, damage
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    async with transaction(owner_sessionmaker) as session:
        if damage == "node_disabled":
            await session.execute(text("UPDATE roy_nodes SET enabled = false WHERE node_id = :n"), {"n": node_id})
        elif damage == "chat_missing_owner":
            await session.execute(text("UPDATE chat_sessions SET created_by = :o WHERE id = :c"), {"o": FOREIGN, "c": chat_id})
        elif damage == "revision_forged":
            forged = {"harness_v1": {"execution": "harness", "server_id": str(node_id), "chat_session_id": str(chat_id),
                                     "workspace_revision": f"rev-{uuid.uuid4().hex}-g2"}}
            await session.execute(text("UPDATE tasks SET params = CAST(:p AS jsonb) WHERE id = :t"),
                                  {"p": json.dumps(forged), "t": task_id})
    harness = stack.new_actuator(adapter_digest="sha256:" + "b" * 64) if damage == "adapter_mismatch" else stack.harness
    worker = stack.new_worker(harness)
    for _ in range(3):
        await worker.tick()
    assert stack.model.entered == 0 and not list((stack.tmp / "runs").iterdir())
    assert (await task_row(sessionmaker, task_id)).state in ("queued", "failed")
    for run in await runs_of(sessionmaker, task_id):
        assert run.status in ("failed", "cancelled", "stopping") and harness_bindings.NAMESPACE not in (run.adapter or {})


async def test_queue_keeps_harness_task_when_no_adapter_is_installed(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, store, tmp_path
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    composite = CompositeActuator(InProcessActuator(sessionmaker, lambda *a: None), None)
    planner = RolePlanner(sessionmaker, adapter_digest="sha256:" + "a" * 64, supported_roles=frozenset())
    bare = Worker(sessionmaker, planner, composite, holder_id=stack.holder)
    for _ in range(3):
        await bare.tick()
    assert (await task_row(sessionmaker, task_id)).state == "queued" and not await runs_of(sessionmaker, task_id)
    assert stack.model.entered == 0


async def test_harness_reap_leaves_foreign_stopping_runs_to_their_own_actuator(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker
):
    """`stopping`-запуск без привязки harness и без потока (как внутрипроцессный/песочница) harness-часть не подтверждает:
    физическое отсутствие доказывает их собственный actuator до `confirm_run_stopped`."""
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    started, _candidate = await start_one(stack, task_id)  # AgentRun есть, harness в него не входил: привязки нет
    async with transaction(sessionmaker) as session:
        assert await leases.revoke_lease(session, started.run_id)
    (run,) = await runs_of(sessionmaker, task_id)
    assert run.status == "stopping" and harness_bindings.NAMESPACE not in (run.adapter or {})
    report = await stack.harness.reap()
    assert report["stopped"] == []
    (run,) = await runs_of(sessionmaker, task_id)
    assert run.status == "stopping" and run.finished_at is None


def test_migration_0083_upgrades_grants_runtime_and_downgrade_refuses_non_empty_results(pg_admin):
    import secrets

    import psycopg

    from swarmdeck.db.roles import MIGRATOR
    from swarmdeck.testing.pg import _PREFIX, BACKEND_DIR, PgDb, _drop

    parts, admin = pg_admin
    name = f"{_PREFIX}mig_{int(time.time())}_{os.getpid()}_{secrets.token_hex(3)}"
    admin.execute(f'CREATE DATABASE "{name}"')
    db = PgDb(name, parts)

    def alembic(*args):
        env = {**os.environ, "SWARMDECK_MIGRATION_DSN": db.sync_conninfo}
        return subprocess.run([sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "-x",
                               f"role={MIGRATOR}", *args], cwd=BACKEND_DIR, env=env, capture_output=True, text=True, check=False)

    def one(conn, sql, *params):
        return conn.execute(sql, params).fetchone()[0]

    try:
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            conn.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
        up = alembic("upgrade", "0082")
        assert up.returncode == 0, up.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert one(conn, "SELECT to_regclass('harness_results')") is None
        step = alembic("upgrade", "0083")
        assert step.returncode == 0, step.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert one(conn, "SELECT version_num FROM alembic_version") == RESULTS_REVISION
            privileges = {p for p in ("SELECT", "INSERT", "UPDATE", "DELETE") if one(
                conn, "SELECT has_table_privilege('swarmdeck_runtime', 'harness_results', %s::text)", p)}
            assert privileges == {"SELECT", "INSERT"}
        down = alembic("downgrade", "0082")  # пустая таблица: откат разрешён, таблица и функция удалены
        assert down.returncode == 0, down.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert one(conn, "SELECT version_num FROM alembic_version") == WORKSPACE_REVISIONS_REVISION
            assert one(conn, "SELECT to_regclass('harness_results')") is None
            assert one(conn, "SELECT count(*) FROM pg_proc WHERE proname = 'swarmdeck_harness_results_guard'") == 0
        again = alembic("upgrade", "0083")
        assert again.returncode == 0, again.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            owner, node, task, run = (uuid.uuid4() for _ in range(4))
            conn.execute("INSERT INTO roy_nodes (node_id, name, token_hash, owner_id) VALUES (%s, 'mig-node', 'h', %s)",
                         (node, owner))
            conn.execute("ALTER TABLE harness_results DISABLE TRIGGER ALL")
            conn.execute("SET session_replication_role = replica")  # проверка только откатного guard: FK тестовой строки не нужны
            conn.execute(
                "INSERT INTO harness_results (result_id, owner_id, node_id, task_id, run_id, input_revision, input_digest, "
                "result_digest, result_manifest, files_count, total_bytes, remote_path, publication_marker) "
                "VALUES (%s, %s, %s, %s, %s, 'rev', %s, %s, %s, 0, 0, %s, 'm')",
                (uuid.uuid4(), owner, node, task, run, "a" * 64, "b" * 64, b"[]", f"results/{owner}/{task}/{run}/files"))
            conn.execute("SET session_replication_role = DEFAULT")
            conn.execute("ALTER TABLE harness_results ENABLE TRIGGER ALL")
        refused = alembic("downgrade", "0082")
        assert refused.returncode != 0
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert one(conn, "SELECT version_num FROM alembic_version") == RESULTS_REVISION
            assert one(conn, "SELECT count(*) FROM harness_results") == 1
    finally:
        _drop(admin, name)


async def test_waiting_children_resumes_from_checkpoint_while_worker_crash_starts_clean_attempt_2(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker
):
    """Текущая семантика crash-recovery: `waiting_children` переносит work/session в attempt-2,
    а крэш воркера без `waiting_children` запускает attempt-2 с чистого входа без повторного коммита."""
    from swarmdeck.services import tasks

    headers, ref = ready
    stack = await make_stack([act("finish", summary="attempt-2 clean")])
    crashed_task = await new_task(app_client, headers, node_id, chat_id, ref)
    started, _ = await start_one(stack, crashed_task)
    attempt1_work = stack.tmp / "runs" / str(crashed_task) / "attempt-1" / "work"
    attempt1_work.mkdir(parents=True, exist_ok=True)
    (attempt1_work / "stale_dirty.txt").write_text("from crashed attempt-1\n", encoding="utf-8")
    async with transaction(sessionmaker) as session:
        await leases.revoke_lease(session, started.run_id)
        snap = await tasks.get_task_snapshot(session, crashed_task)
        await leases.confirm_run_stopped(session, started.run_id, expected_revision=snap.revision)
    async with owner_sessionmaker.begin() as session:
        await session.execute(text("UPDATE tasks SET state = 'queued', active_run_id = NULL WHERE id = :id"),
                              {"id": crashed_task})
    await settle(stack.worker, done(sessionmaker, crashed_task, "done"))

    async def attempt2_quiescent():
        rs = await runs_of(sessionmaker, crashed_task)
        return (
            len(rs) == 2
            and harness_bindings.NAMESPACE in (rs[1].adapter or {})
            and harness_bindings.Receipt.model_validate(rs[1].adapter[harness_bindings.NAMESPACE]).state == "quiescent"
        )

    await settle(stack.worker, attempt2_quiescent)
    runs = await runs_of(sessionmaker, crashed_task)
    assert len(runs) == 2
    assert not (stack.tmp / "runs" / str(crashed_task) / "attempt-2" / "work" / "stale_dirty.txt").exists()
    async with transaction(sessionmaker) as session:
        res_rows = (await session.scalars(select(HarnessResult).where(HarnessResult.task_id == crashed_task))).all()
    assert len(res_rows) == 1 and res_rows[0].run_id == runs[1].run_id

    # Ветка 2: waiting_children с quiescent квитанцией переносит work/session в attempt-2
    gate = asyncio.Event()
    calls_before = stack.model.entered
    orig_call = stack.model.__call__

    async def gated_call(request):
        if stack.model.entered - calls_before >= 1:
            stack.model.gate = gate
        return await orig_call(request)

    stack.model.replies = [act("write", path="src/part1.py", content="p1=1\n")]
    stack.model.__call__ = gated_call
    waiting_task = await new_task(app_client, headers, node_id, chat_id, ref)
    while stack.model.entered - calls_before < 2:
        await stack.worker.tick()
        await asyncio.sleep(0.05)
    runs_w = await runs_of(sessionmaker, waiting_task)
    async with transaction(sessionmaker) as session:
        await leases.revoke_lease(session, runs_w[0].run_id)
    async with owner_sessionmaker.begin() as session:
        await session.execute(
            text("UPDATE tasks SET state = 'failed', active_run_id = NULL, result_outcome = 'failed' WHERE id = :id"),
            {"id": waiting_task},
        )
    gate.set()
    for _ in range(60):
        await stack.worker.tick()
        if not stack.harness.live_run_ids():
            break
        await asyncio.sleep(0.05)
    await stack.harness.reap()
    await settle(stack.worker, all_quiescent(sessionmaker, waiting_task))
    stack.model.__call__ = orig_call
    stack.model.gate = None
    stack.model.replies = [act("write", path="src/part2.py", content="p2=2\n"), act("finish", summary="resumed")]

    sess_root = stack.tmp / "runs" / str(waiting_task) / "attempt-1" / "session"
    cp_path = next(sess_root.glob("*/checkpoint.json"))
    assert (stack.tmp / "runs" / str(waiting_task) / "attempt-1" / "work" / "src" / "part1.py").is_file()
    cp_data = json.loads(cp_path.read_text(encoding="utf-8"))
    cp_data["stop_reason"] = "waiting_children"
    cp_data["finished"] = False
    cp_path.write_text(json.dumps(cp_data), encoding="utf-8")

    async with owner_sessionmaker.begin() as session:
        await session.execute(
            text("UPDATE tasks SET state = 'queued', active_run_id = NULL, result_outcome = NULL WHERE id = :id"),
            {"id": waiting_task},
        )
    await settle(stack.worker, done(sessionmaker, waiting_task, "done"))
    await settle(stack.worker, all_quiescent(sessionmaker, waiting_task))
    assert len(await runs_of(sessionmaker, waiting_task)) == 2
    assert (stack.tmp / "runs" / str(waiting_task) / "attempt-2" / "work" / "src" / "part1.py").is_file()
    assert (stack.tmp / "runs" / str(waiting_task) / "attempt-2" / "work" / "src" / "part2.py").is_file()
