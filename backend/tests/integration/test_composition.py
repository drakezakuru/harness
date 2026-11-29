"""Сборка процесса целиком (`serve.Runtime`): настройки → рабочий цикл с режимом без hostctl → шлюз → инструменты → находка.

Подставлены внешние края: модель (Upstream), страница (Web), DNS и изменяющаяся загрузка CPU. Остальное — боевая сборка процесса.
"""

import asyncio
import json
import os
import re
import uuid

import httpx
import pytest
from test_agent_runtime import Resolver, Web, j

from swarmdeck.config import load_settings
from swarmdeck.core.db import transaction
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.runtime.local_host import measure
from swarmdeck.serve import Runtime
from swarmdeck.services import findings, official_domains, prompts, readiness, resources, tasks
from swarmdeck.testing.gateway import Upstream, completion, free_spec, source_of
from swarmdeck.testing.reports import GOOD_REPORT, GOOD_SELF_CHECK

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0x0E2E)
PRODUCER = uuid.UUID(int=0x0E2F)
TERMS = {
    "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
    "description": "Кредиты для новых аккаунтов", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
    "card_requirement": "unknown",
}


def composition_resources(data_dir):
    measured = measure(data_dir)
    # Host load average fluctuates across CI; keep the admission measurement credible and deterministic.
    measured["cpu_free_millicores"] = 1_000
    return measured


def secret(tmp_path, name, value):
    path = tmp_path / name
    path.write_bytes(value)
    os.chmod(path, 0o600)
    return str(path)


def database_url(pg_db):
    parts = pg_db.parts
    auth = parts.get("user", "") + (f":{parts['password']}" if parts.get("password") else "")
    host = parts.get("host", "")
    if host.startswith("/"):  # unix-сокет: адрес и порт — параметрами, иначе путь склеивается с именем базы
        port = f"&port={parts['port']}" if parts.get("port") else ""
        return f"postgresql+asyncpg://{auth}@/{pg_db.name}?host={host}{port}"
    return f"postgresql+asyncpg://{auth}@{host}{':' + parts['port'] if parts.get('port') else ''}/{pg_db.name}"


@pytest.fixture
async def runtime(pg_db, tmp_path):
    env = {
        "SWARMDECK_DATABASE_URL": database_url(pg_db), "SWARMDECK_OWNER_ID": str(OWNER),
        "SWARMDECK_CSRF_KEY_FILE": secret(tmp_path, "csrf", b"c" * 40), "SWARMDECK_FEED_KEY_FILE": secret(tmp_path, "feed", b"f" * 40),
        "SWARMDECK_WORKER": "1", "SWARMDECK_LOCAL_HOST": "1", "SWARMDECK_AGENT_MODEL": "free-m",
        "SWARMDECK_MASTER_KEY_FILE": secret(tmp_path, "m", b"m" * 32), "SWARMDECK_HMAC_KEY_FILE": secret(tmp_path, "h", b"h" * 32),
        "SWARMDECK_ARTIFACT_DIR": str(tmp_path / "artifacts"), "SWARMDECK_TOOLS_PRODUCER_ID": str(PRODUCER),
    }
    built = Runtime(load_settings(env))
    try:
        assert built.worker is not None and built.worker._local_host is not None
        built.worker._local_host._measure = composition_resources
        yield built
    finally:
        await built.engine.dispose()


async def test_a_task_runs_through_the_real_process_assembly_and_leaves_a_card_and_a_clean_pool(runtime):
    sm = runtime.sessionmaker
    script = [
        j(action="fetch", url="https://acme.example/free"),
        j(action="draft_finding", terms=TERMS, evidence_ids=["EVIDENCE"], expires_text=None),
        j(action="finish", outcome="completed", summary="Acme: $80 для новых аккаунтов", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK),
    ]

    def handler(request):
        text = "\n".join(m["content"] for m in json.loads(request.content)["messages"])
        match = re.search(r"evidence=([0-9a-f-]{36})", text)
        reply = script.pop(0).replace("EVIDENCE", match.group(1) if match else "none")
        data = completion(tokens_in=50, tokens_out=10, model="up-free-m")
        data["choices"][0]["message"]["content"] = reply
        return httpx.Response(200, json=data)

    upstream = Upstream(handler=handler)
    runtime.gateway = Gateway(sm, StaticSources(source_of(free_spec(max_output_cap=8192))), transport=upstream.transport())
    web = Web()
    runtime.tools._resolver, runtime.tools._transport = Resolver(), web
    async with transaction(sm) as session:
        await prompts.seed_defaults(session, author_id=OWNER)
        await official_domains.set_official(session, "acme.example", official=True)
        created = await tasks.create_task(session, goal="найти бесплатные кредиты Acme", created_by=OWNER, role="finder")

    worker = runtime.worker
    assert worker is not None
    for _ in range(40):
        report = await worker.tick()
        async with transaction(sm) as session:
            snapshot = await tasks.get_task_snapshot(session, created.task_id)
        if snapshot.state.value in ("done", "failed"):
            break
        await asyncio.sleep(0.1)
    await runtime.gateway.registry.wait_idle(5)
    for _ in range(3):
        await worker.tick()  # освобождение места подтверждается на следующих проходах

    assert snapshot.state.value == "done" and snapshot.result_outcome.value == "completed", report
    assert upstream.sent == 3 and len(web.sent) == 1 and web.sent[0].endswith("/free")  # адрес закреплён на проверенный IP
    async with transaction(sm) as session:
        (card,) = await findings.list_findings(session, owner_id=OWNER)
        record = (await readiness.evaluate(session)).readiness
        leases = await resources.list_leases(session)
    assert card.terms.service_name == "Acme" and len(card.evidence_ids) == 1
    assert record is not None and record.environment == "local_host"
    assert leases == []  # место освобождено после подтверждения


def _command(payload, *, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def test_the_owner_http_surface_creates_a_task_stops_the_system_and_resumes_without_hostctl(runtime):
    sm = runtime.sessionmaker
    runtime.gateway = Gateway(sm, StaticSources(source_of(free_spec(max_output_cap=8192))), transport=Upstream(
        handler=lambda request: httpx.Response(200, json={**completion(tokens_in=5, tokens_out=5, model="up-free-m"), "choices": [
            {"index": 0, "message": {"role": "assistant", "content": j(action="finish", outcome="completed", summary="Готово.", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)}, "finish_reason": "stop"}]})
    ).transport())
    async with transaction(sm) as session:
        await prompts.seed_defaults(session, author_id=OWNER)
        await runtime.app.state.owner_sessions.set_password(session, "correct horse battery")
    worker = runtime.worker

    async def settle(task_id):
        for _ in range(40):
            await worker.tick()
            async with transaction(sm) as session:
                state = (await tasks.get_task_snapshot(session, task_id)).state.value
            if state in ("done", "failed"):
                return state
            await asyncio.sleep(0.1)
        return state

    async with runtime.app.router.lifespan_context(runtime.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=runtime.app, client=("203.0.113.5", 1)), base_url="https://test") as client:
            login = await client.post("/api/auth/login", json={"password": "correct horse battery"})
            assert login.status_code == 200, login.text
            headers = {"X-CSRF-Token": login.json()["csrf_token"]}
            payload = {"goal": "проверить связь", "role": "finder", "important": False, "input_artifact_ids": [], "template_id": None, "template_revision": None}
            created = await client.post("/api/tasks", json=_command(payload), headers=headers)
            assert created.status_code == 201, created.text
            assert await settle(created.json()["result"]["task_id"]) == "done"

            stop = await client.post("/api/system/stop", json=_command({}), headers=headers)
            assert stop.status_code == 202, stop.text
            barrier = stop.json()["result"]
            await worker.stop_participant.start()
            view = {}
            try:
                for _ in range(60):
                    await worker.stop_participant.tick()
                    view = (await client.get("/api/system")).json()["data"]
                    if view["stop_barrier"]["state"] == "stopped":
                        break
                    await asyncio.sleep(0.2)
                assert view["stop_barrier"]["state"] == "stopped", view["stop_barrier"]
                await worker.tick()  # готовность жива и во время паузы
                view = (await client.get("/api/system")).json()["data"]
                resumed = await client.post("/api/system/resume", json=_command({"barrier_id": barrier["barrier_id"]}, revision=view["revision"]), headers=headers)
                assert resumed.status_code == 200, resumed.text
                assert resumed.json()["result"]["paused"] is False
            finally:
                await worker.stop_participant.aclose()

            again = await client.post("/api/tasks", json=_command({**payload, "goal": "после СТОП"}), headers=headers)
            assert again.status_code == 201 and await settle(again.json()["result"]["task_id"]) == "done"
