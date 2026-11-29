"""agent-registry: реестр агентов (РОЛИ-2026-10-17) — валидация, хвост лога, стоп по pid, steer, HTTP.

Таблица `agent_registry` приезжает миграцией (см. REPORT.md агента P); чтобы тесты работали уже
сейчас, схема создаётся здесь идемпотентно тем же DDL, что предложен сборщику для миграции.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from sqlalchemy import text

from swarmdeck.api.app import authenticate, authenticate_service, error_response
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes import agent_registry as registry_routes
from swarmdeck.api.service_channel import build_service_app
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_registry, steering
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.testing.factories import make_task
from swarmdeck.wire.errors import ErrorCode, SwarmError

ROY_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "roy"
CHI1 = uuid.UUID(int=101)
LON1 = uuid.UUID(int=102)

DDL = """
CREATE TABLE IF NOT EXISTS agent_registry (
    agent_id      uuid PRIMARY KEY,
    name          text NOT NULL,
    role          text NOT NULL,
    goal          text NOT NULL DEFAULT '',
    launch_method text NOT NULL,
    status        text NOT NULL,
    task_id       uuid,
    node_id       uuid,
    log_path      text,
    pid           integer,
    heartbeat_at  timestamptz,
    registered_at timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    last_steer_at timestamptz,
    revision      bigint NOT NULL DEFAULT 1,
    CONSTRAINT ck_agent_registry_launch CHECK (launch_method IN ('roy-bash', 'backend', 'scheduler', 'event-bus')),
    CONSTRAINT ck_agent_registry_status CHECK (status IN ('queued', 'running', 'stopping', 'stopped', 'done', 'failed')),
    CONSTRAINT ck_agent_registry_revision CHECK (revision >= 1)
)
"""
NODE_COLUMN = "ALTER TABLE agent_registry ADD COLUMN IF NOT EXISTS node_id uuid"
GRANT = "GRANT SELECT, INSERT, UPDATE ON agent_registry TO swarmdeck_runtime"

pytestmark_pg = pytest.mark.pg


@pytest.fixture
async def registry_ready(owner_engine):
    """Таблица создаётся миграцией 0063; здесь только грант роли времени выполнения
    (в тестовой БД миграции накатаны, грант выдаём идемпотентно)."""
    async with owner_engine.begin() as conn:
        await conn.execute(text(DDL))  # IF NOT EXISTS — no-op после миграции
        await conn.execute(text(NODE_COLUMN))  # миграция 0069; здесь — до её применения в тестовом кластере
        await conn.execute(
            text("INSERT INTO roy_nodes (node_id, name, token_hash) VALUES (:id, :name, '') ON CONFLICT (name) DO NOTHING"),
            [{"id": CHI1, "name": "chi1"}, {"id": LON1, "name": "lon1"}],
        )
        await conn.execute(text(GRANT))


# ---- чистые функции (без БД) ---------------------------------------------------------------------------------


def test_log_path_accepts_only_absolute_paths_under_allowed_roots(tmp_path):
    roots = ("/srv/work/", str(tmp_path) + "/")
    inside = str(tmp_path / "roy-x" / "agent.log")
    assert agent_registry._log_path(inside, roots=roots) == inside
    assert agent_registry._log_path(None, roots=roots) is None
    for bad in ("etc/passwd", "/etc/passwd", str(tmp_path / "x" / ".." / ".." / "etc" / "passwd"),
                "/srv/work/../../etc/shadow", "/srv/workx/agent.log", "/srv\0work/a"):
        with pytest.raises(SwarmError) as caught:
            agent_registry._log_path(bad, roots=roots)
        assert caught.value.code == ErrorCode.validation_error


def test_pid_validation_rejects_init_zero_negative_strings_and_huge():
    assert agent_registry._pid(None) is None
    assert agent_registry._pid(12345) == 12345
    for bad in (0, 1, -7, 5_000_000, "4242", True):
        with pytest.raises(SwarmError):
            agent_registry._pid(bad)


def test_name_is_single_line_and_stripped():
    assert agent_registry._text("  roy-p  ", limit=120, field="name") == "roy-p"
    with pytest.raises(SwarmError):
        agent_registry._text("bad\x07name", limit=120, field="name")
    with pytest.raises(SwarmError):
        agent_registry._text("   ", limit=120, field="name")


def test_read_tail_missing_file_is_explicit(tmp_path):
    view = agent_registry.read_tail(tmp_path / "nope.log")
    assert view["missing"] is True and view["lines"] == [] and view["truncated"] is False


def test_read_tail_small_file_reads_everything(tmp_path):
    p = tmp_path / "agent.log"
    p.write_text("строка 1\nстрока 2\n", encoding="utf-8")
    view = agent_registry.read_tail(p)
    assert view["lines"] == ["строка 1", "строка 2"] and view["truncated"] is False


def test_read_tail_big_file_is_truncated_and_never_shows_half_line(tmp_path):
    p = tmp_path / "agent.log"
    with p.open("w", encoding="utf-8") as fh:
        for i in range(3000):
            fh.write(f"строка журнала номер {i:05d} с длинным хвостом\n")
    view = agent_registry.read_tail(p, max_lines=50)
    assert view["truncated"] is True
    assert len(view["lines"]) == 50
    assert view["lines"][-1].startswith("строка журнала номер 02999")
    assert all(line.startswith("строка журнала") for line in view["lines"])  # первая обрезанная строка выкинута


def test_pid_workdir_reads_proc_cwd(tmp_path):
    fake_proc = tmp_path / "proc"
    (fake_proc / "4242").mkdir(parents=True)
    (fake_proc / "4242" / "cwd").symlink_to("/srv/work/roy-x")
    assert agent_registry._pid_workdir(4242, proc_root=str(fake_proc)) == "/srv/work/roy-x"
    assert agent_registry._pid_workdir(4243, proc_root=str(fake_proc)) is None


# ---- сервис на PostgreSQL ------------------------------------------------------------------------------------


@pytestmark_pg
async def test_register_heartbeat_and_list(registry_ready, sessionmaker):
    async with transaction(sessionmaker) as s:
        first = await agent_registry.register(
            s, name="roy-a", role="coder", goal="первая", launch_method="roy-bash", pid=None,
            node_id="chi1",
        )
        second = await agent_registry.register(
            s, name="roy-b", role="researcher", goal="вторая", launch_method="backend",
            task_id=None, pid=4242, node_id="lon1",
        )
    assert first["status"] == "queued"  # без pid запуск ещё не поднялся
    assert first["node_id"] == str(CHI1) and second["node_id"] == str(LON1)
    assert second["status"] == "running" and second["alive"] is True
    async with transaction(sessionmaker) as s:
        items = await agent_registry.list_agents(s)
    assert [i["name"] for i in items] == ["roy-b", "roy-a"]  # свежая регистрация выше
    async with transaction(sessionmaker) as s:
        view = await agent_registry.heartbeat(s, first["agent_id"], status="running")
    assert view["alive"] is True and view["heartbeat_age_seconds"] == 0
    async with transaction(sessionmaker) as s:
        done = await agent_registry.heartbeat(s, first["agent_id"], status="done")
    assert done["status"] == "done" and done["finished_at"] is not None
    with pytest.raises(SwarmError) as caught:
        async with transaction(sessionmaker) as s:
            await agent_registry.heartbeat(s, first["agent_id"])
    assert caught.value.code == ErrorCode.state_conflict


@pytestmark_pg
async def test_register_rejects_bad_input(registry_ready, sessionmaker):
    with pytest.raises(SwarmError) as caught:
        async with transaction(sessionmaker) as s:
            await agent_registry.register(s, name="x", role="coder", launch_method="moon")
    assert caught.value.code == ErrorCode.validation_error
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as s:
            await agent_registry.register(
                s, name="x", role="coder", launch_method="roy-bash", log_path="/etc/passwd"
            )
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as s:
            await agent_registry.register(s, name="x", role="coder", launch_method="roy-bash", pid=1)
    for bad_node in ("chi1\nlon1", "x" * (agent_registry.MAX_NODE + 1), "bad\x07node"):
        with pytest.raises(SwarmError):
            async with transaction(sessionmaker) as s:
                await agent_registry.register(
                    s, name="x", role="coder", launch_method="roy-bash", node_id=bad_node
                )


@pytestmark_pg
async def test_latest_by_name_and_get_entry_find_the_run_for_the_launcher(registry_ready, sessionmaker):
    async with transaction(sessionmaker) as s:
        old = await agent_registry.register(
            s, name="roy-lookup", role="coder", launch_method="roy-bash", pid=None
        )
    async with transaction(sessionmaker) as s:
        fresh = await agent_registry.register(
            s, name="roy-lookup", role="coder", launch_method="roy-bash", pid=4242, node_id="chi1"
        )
        found = await agent_registry.latest_by_name(s, " roy-lookup ")
        assert found["agent_id"] == fresh["agent_id"] and found["node_id"] == str(CHI1)
        assert (await agent_registry.latest_by_name(s, "нет-такого")) is None
        assert (await agent_registry.get_entry(s, fresh["agent_id"]))["pid"] == 4242
        assert (await agent_registry.get_entry(s, old["agent_id"]))["status"] == "queued"
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as s:
            await agent_registry.latest_by_name(s, "")


@pytestmark_pg
async def test_steer_rejects_output_log_as_delivery_channel(registry_ready, sessionmaker, tmp_path):
    log = tmp_path / "agent.log"
    await asyncio.to_thread(log.write_text, "шаг 1\n", encoding="utf-8")
    roots = (str(tmp_path) + "/",)
    async with transaction(sessionmaker) as s:
        view = await agent_registry.register(
            s, name="roy-x", role="coder", launch_method="roy-bash", log_path=str(log), pid=4242,
            log_roots=roots,
        )
    with pytest.raises(SwarmError) as caught:
        async with transaction(sessionmaker) as s:
            await agent_registry.steer(s, view["agent_id"], "сначала REPORT, потом красивости")
    assert caught.value.code == ErrorCode.unsupported_feature
    assert await asyncio.to_thread(log.read_text, encoding="utf-8") == "шаг 1\n"
    async with transaction(sessionmaker) as s:
        items = await agent_registry.list_agents(s)
    assert items[0]["last_steer_at"] is None


@pytestmark_pg
async def test_log_tail_without_path_is_explicit(registry_ready, sessionmaker):
    async with transaction(sessionmaker) as s:
        view = await agent_registry.register(s, name="roy-nolog", role="coder", launch_method="roy-bash")
        tail = await agent_registry.get_log_tail(s, view["agent_id"])
    assert tail == {
        "agent_id": view["agent_id"], "path": None, "missing": True, "truncated": False, "lines": []
    }


def _spawn_sleep(cwd: Path | None = None) -> subprocess.Popen:
    return subprocess.Popen(["sleep", "300"], cwd=cwd)


def _free_pid() -> int:
    proc = _spawn_sleep()
    pid = proc.pid
    proc.terminate()
    proc.wait()
    return pid


@pytestmark_pg
async def test_stop_dead_pid_is_confirmed_stopped(registry_ready, sessionmaker):
    pid = _free_pid()
    async with transaction(sessionmaker) as s:
        view = await agent_registry.register(s, name="roy-dead", role="coder", launch_method="roy-bash", pid=pid)
        stopped = await agent_registry.stop(s, view["agent_id"])
    assert stopped["status"] == "stopped" and stopped["finished_at"] is not None


@pytestmark_pg
async def test_stop_live_process_sends_sigterm_and_second_stop_confirms(registry_ready, sessionmaker, tmp_path):
    workdir = tmp_path / "roy-live"
    await asyncio.to_thread(workdir.mkdir)
    await asyncio.to_thread((workdir / "agent.log").write_text, "старт\n", encoding="utf-8")
    proc = await asyncio.to_thread(_spawn_sleep, workdir)
    try:
        roots = (str(tmp_path) + "/",)
        async with transaction(sessionmaker) as s:
            view = await agent_registry.register(
                s, name="roy-live", role="coder", launch_method="roy-bash",
                log_path=str(workdir / "agent.log"), pid=proc.pid, log_roots=roots,
            )
            stopping = await agent_registry.stop(s, view["agent_id"])
        assert stopping["status"] == "stopping"
        await asyncio.to_thread(proc.wait, 10)
        assert proc.returncode == -15  # SIGTERM
        async with transaction(sessionmaker) as s:
            confirmed = await agent_registry.stop(s, view["agent_id"])
        assert confirmed["status"] == "stopped"
    finally:
        if proc.poll() is None:
            proc.kill()


@pytestmark_pg
async def test_stop_refuses_pid_reused_by_another_process(registry_ready, sessionmaker, tmp_path):
    my_dir = tmp_path / "roy-victim"
    stranger_dir = tmp_path / "stranger"
    await asyncio.to_thread(my_dir.mkdir)
    await asyncio.to_thread(stranger_dir.mkdir)
    stranger = await asyncio.to_thread(_spawn_sleep, stranger_dir)
    try:
        async with transaction(sessionmaker) as s:
            view = await agent_registry.register(
                s, name="roy-victim", role="coder", launch_method="roy-bash",
                log_path=str(my_dir / "agent.log"), pid=stranger.pid, log_roots=(str(tmp_path) + "/",),
            )
            with pytest.raises(SwarmError) as caught:
                await agent_registry.stop(s, view["agent_id"])
        assert caught.value.code == ErrorCode.state_conflict
        assert stranger.poll() is None  # чужой процесс не пострадал
    finally:
        stranger.kill()


@pytestmark_pg
async def test_stop_backend_task_cancels_it(registry_ready, sessionmaker, owner_sessionmaker, recorded_events):
    async with owner_sessionmaker() as session, session.begin():
        task_id = await make_task(session, state="queued")
    async with transaction(sessionmaker) as s:
        view = await agent_registry.register(
            s, name="Трудяжка", role="researcher", launch_method="backend", task_id=str(task_id)
        )
        stopped = await agent_registry.stop(s, view["agent_id"])
    assert stopped["status"] == "stopped"
    async with sessionmaker() as s:
        state = await s.scalar(text("SELECT state FROM tasks WHERE id = :id"), {"id": task_id})
    assert state == "cancelled"


@pytestmark_pg
async def test_steer_backend_task_lands_in_task_overrides(registry_ready, sessionmaker, owner_sessionmaker):
    async with owner_sessionmaker() as session, session.begin():
        task_id = await make_task(session, state="running")
    async with transaction(sessionmaker) as s:
        view = await agent_registry.register(
            s, name="Бублик", role="coder", launch_method="backend", task_id=str(task_id)
        )
        result = await agent_registry.steer(s, view["agent_id"], "добавь тест на откат")
    assert result["delivered"] == ["task"]
    async with transaction(sessionmaker) as s:
        items = await steering.list_for_task(s, task_id)
    assert len(items) == 1 and items[0]["pending"] is True and items[0]["text"] == "добавь тест на откат"


@pytestmark_pg
async def test_steer_without_any_channel_fails(registry_ready, sessionmaker):
    async with transaction(sessionmaker) as s:
        view = await agent_registry.register(s, name="roy-mute", role="coder", launch_method="roy-bash", pid=None)
        with pytest.raises(SwarmError) as caught:
            await agent_registry.steer(s, view["agent_id"], "никто не услышит")
    assert caught.value.code == ErrorCode.unsupported_feature


@pytestmark_pg
async def test_sync_task_status_maps_states_and_never_revives_terminal(registry_ready, sessionmaker, owner_sessionmaker):
    async with owner_sessionmaker() as session, session.begin():
        task_id = await make_task(session, state="queued")
    async with transaction(sessionmaker) as s:
        await agent_registry.register(
            s, name="Колобок", role="coder", launch_method="backend", task_id=str(task_id)
        )
        moved = await agent_registry.sync_task_status(s, task_id, "running")
    assert moved == 1
    async with transaction(sessionmaker) as s:
        items = await agent_registry.list_agents(s)
    assert items[0]["status"] == "running" and items[0]["alive"] is True
    async with transaction(sessionmaker) as s:
        assert await agent_registry.sync_task_status(s, task_id, "done") == 1
        assert await agent_registry.sync_task_status(s, task_id, "running") == 0  # терминал не откатывается
        assert await agent_registry.sync_task_status(s, task_id, "bogus") == 0
        assert await agent_registry.sync_task_status(s, uuid.uuid4(), "running") == 0
    async with transaction(sessionmaker) as s:
        items = await agent_registry.list_agents(s)
    assert items[0]["status"] == "done" and items[0]["finished_at"] is not None


# ---- HTTP поверхность -----------------------------------------------------------------------------------------

OWNER = uuid.UUID(int=77)


def _ctx_owner() -> AuthContext:
    return AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.owner, owner_id=OWNER)


def _ctx_service(kind: str) -> AuthContext:
    return AuthContext(
        principal_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"service:{kind}"),
        principal_kind=PrincipalKind.service, service_kind=kind,
    )


def _app(sessionmaker, *, owner: bool = True, service: str | None = None) -> FastAPI:
    app = FastAPI()
    app.state.sessionmaker = sessionmaker
    app.include_router(registry_routes.router)

    @app.exception_handler(SwarmError)
    async def _on_error(request, err):
        return error_response(request, err)

    if owner:
        app.dependency_overrides[authenticate] = _ctx_owner
    else:
        async def _deny():
            raise SwarmError(ErrorCode.unauthenticated)

        app.dependency_overrides[authenticate] = _deny
    if service is not None:
        app.dependency_overrides[authenticate_service] = lambda: _ctx_service(service)
    return app


def _mkdir(path: Path) -> None:
    path.mkdir(exist_ok=True)


def _cleanup(log_file: Path) -> None:
    log_file.unlink(missing_ok=True)
    log_file.parent.rmdir()


@pytestmark_pg
async def test_http_owner_flow_and_internal_launcher_channel(registry_ready, sessionmaker, tmp_path, monkeypatch):
    original = agent_registry._log_path
    monkeypatch.setattr(agent_registry, "_log_path", lambda value, *, roots: original(value, roots=(str(tmp_path) + "/",)))
    log_file = tmp_path / "http" / "agent.log"
    await asyncio.to_thread(_mkdir, log_file.parent)
    try:
        await _http_owner_flow(sessionmaker, log_file)
    finally:
        await asyncio.to_thread(_cleanup, log_file)


async def _http_owner_flow(sessionmaker, log_file: Path) -> None:
    app = _app(sessionmaker, service="roy")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        denied = await c.get("/api/agent-registry")
        assert denied.status_code == 200 and denied.json()["items"] == []

        register = await c.post("/internal/agent-registry/register", json={
            "name": "roy-http", "role": "coder", "goal": "по http", "launch_method": "roy-bash",
            "log_path": str(log_file), "pid": None, "node_id": "chi1",
        })
        assert register.status_code == 200, register.text
        agent = register.json()["agent"]
        assert agent["status"] == "queued" and agent["node_id"] == str(CHI1)

        lookup = await c.get("/internal/agent-registry/lookup", params={"name": "roy-http"})
        assert lookup.status_code == 200 and lookup.json()["agent"]["agent_id"] == agent["agent_id"]
        fetched = await c.get(f"/internal/agent-registry/{agent['agent_id']}")
        assert fetched.status_code == 200 and fetched.json()["agent"]["pid"] is None
        missing = await c.get(f"/internal/agent-registry/{uuid.uuid4()}")
        assert missing.status_code == 404

        beat = await c.post("/internal/agent-registry/heartbeat", json={
            "agent_id": agent["agent_id"], "status": "running",
        })
        assert beat.status_code == 200 and beat.json()["agent"]["alive"] is True

        items = (await c.get("/api/agent-registry")).json()["items"]
        assert [i["name"] for i in items] == ["roy-http"]

        log = await c.get(f"/api/agent-registry/{agent['agent_id']}/log")
        assert log.status_code == 200 and log.json()["missing"] is True  # файл ещё не создан

        steer = await c.post(f"/api/agent-registry/{agent['agent_id']}/steer", json={"text": "смотри в лог"})
        assert steer.json()["error"]["code"] == "unsupported_feature"
        internal_steer = await c.post(
            f"/internal/agent-registry/{agent['agent_id']}/steer", json={"text": "и ещё раз"}
        )
        assert internal_steer.json()["error"]["code"] == "unsupported_feature"
        assert not await asyncio.to_thread(log_file.exists)

        stop = await c.post(f"/api/agent-registry/{agent['agent_id']}/stop")
        assert stop.status_code == 409  # ни pid, ни задачи — останавливать нечего
        internal_stop = await c.post(f"/internal/agent-registry/{agent['agent_id']}/stop")
        assert internal_stop.status_code == 409

        # повторная регистрация с pid уже мёртвого процесса → стоп подтверждается сразу
        register2 = await c.post("/internal/agent-registry/register", json={
            "name": "roy-http2", "role": "coder", "launch_method": "roy-bash", "pid": _free_pid(),
        })
        stop2 = await c.post(f"/internal/agent-registry/{register2.json()['agent']['agent_id']}/stop")
        assert stop2.status_code == 200 and stop2.json()["agent"]["status"] == "stopped"


@pytestmark_pg
async def test_http_surfaces_are_closed_for_strangers(registry_ready, sessionmaker):
    app = _app(sessionmaker, owner=False, service="hostctl")  # hostctl — не лаунчер роя
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/api/agent-registry")).status_code == 401
        internal = await c.post("/internal/agent-registry/register", json={
            "name": "x", "role": "coder", "launch_method": "roy-bash",
        })
        assert internal.status_code == 403
        assert (await c.get("/internal/agent-registry/lookup", params={"name": "x"})).status_code == 403
        assert (await c.post(f"/internal/agent-registry/{uuid.uuid4()}/stop")).status_code == 403


@pytestmark_pg
async def test_http_rejects_invalid_bodies(registry_ready, sessionmaker):
    app = _app(sessionmaker, service="roy")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        bad = await c.post("/internal/agent-registry/register", json={
            "name": "x", "role": "coder", "launch_method": "roy-bash", "unexpected": 1,
        })
        assert bad.status_code == 422 or bad.status_code == 400
        bad2 = await c.post("/internal/agent-registry/heartbeat", json={"agent_id": "не-uuid"})
        assert bad2.status_code in (400, 422)


@pytestmark_pg
async def test_roy_bash_beat_registers_heartbeats_and_finalizes(registry_ready, sessionmaker, tmp_path, monkeypatch):
    """Synthetic local launcher, private Unix socket and disposable sleep processes."""
    original = agent_registry._log_path
    monkeypatch.setattr(agent_registry, "_log_path", lambda value, *, roots: original(value, roots=(str(tmp_path) + "/",)))
    workdir = tmp_path / "beat"
    await asyncio.to_thread(workdir.mkdir)
    log = workdir / "agent.log"
    await asyncio.to_thread(log.write_text, "старт\n", encoding="utf-8")
    await asyncio.to_thread((workdir / "PROMPT.txt").write_text, "сделай X\n", encoding="utf-8")
    sock = workdir / "roy.sock"
    server = uvicorn.Server(
        uvicorn.Config(
            build_service_app(sessionmaker, "roy"), uds=str(sock),
            log_level="warning", lifespan="off", access_log=False,
        )
    )
    serving = asyncio.create_task(server.serve())
    proc = None
    try:
        for _ in range(100):
            if sock.is_socket():
                break
            await asyncio.sleep(0.05)
        assert sock.is_socket(), "сокет службы roy не поднялся"

        proc = await asyncio.to_thread(subprocess.Popen, ["sleep", "60"], cwd=str(workdir))
        env = {**os.environ, "ROY_SOCKET": str(sock), "ROY_BEAT_SEC": "1"}
        await asyncio.to_thread(subprocess.Popen, [
            "bash", str(ROY_SCRIPT), "_beat", "roy-beat", str(workdir), str(proc.pid),
            str(log), "chi1", "coder",
        ], env=env)

        view = None
        for _ in range(100):
            async with transaction(sessionmaker) as s:
                view = await agent_registry.latest_by_name(s, "roy-beat")
            if view is not None:
                break
            await asyncio.sleep(0.1)
        assert view is not None, "агент не появился в реестре"
        assert view["status"] == "running" and view["pid"] == proc.pid
        assert view["node_id"] == str(CHI1) and view["log_path"] == str(log)
        assert view["goal"] == "сделай X"

        await asyncio.sleep(1.5)  # пульс успевает обновить heartbeat_at
        async with transaction(sessionmaker) as s:
            beaten = await agent_registry.get_entry(s, view["agent_id"])
        assert beaten["alive"] is True and beaten["heartbeat_age_seconds"] <= 2

        await asyncio.to_thread((workdir / "REPORT.md").write_text, "готово\n", encoding="utf-8")
        proc.terminate()
        await asyncio.to_thread(proc.wait, 10)
        for _ in range(100):
            async with transaction(sessionmaker) as s:
                final = await agent_registry.get_entry(s, view["agent_id"])
            if final["status"] in agent_registry.TERMINAL_STATUSES:
                break
            await asyncio.sleep(0.1)
        assert final["status"] == "done" and final["finished_at"] is not None

        # `roy stop <имя>`: поиск по имени → стоп по pid через реестр → финал stopped
        await asyncio.to_thread((workdir / ".roy-agent-id").unlink, missing_ok=True)
        proc2 = await asyncio.to_thread(subprocess.Popen, ["sleep", "60"], cwd=str(workdir))
        await asyncio.to_thread(subprocess.Popen, [
            "bash", str(ROY_SCRIPT), "_beat", "roy-beat-stop", str(workdir), str(proc2.pid),
            str(log), "chi1", "coder",
        ], env={**env, "ROY_BEAT_SEC": "1"})
        second = None
        for _ in range(100):
            async with transaction(sessionmaker) as s:
                second = await agent_registry.latest_by_name(s, "roy-beat-stop")
            if second is not None:
                break
            await asyncio.sleep(0.1)
        assert second is not None and second["pid"] == proc2.pid
        stopped = await asyncio.to_thread(subprocess.run, [
            "bash", str(ROY_SCRIPT), "stop", "roy-beat-stop",
        ], env=env, capture_output=True, text=True, timeout=10)
        assert stopped.returncode == 0, stopped.stderr
        await asyncio.to_thread(proc2.wait, 10)
        for _ in range(100):
            async with transaction(sessionmaker) as s:
                final2 = await agent_registry.get_entry(s, second["agent_id"])
            if final2["status"] in agent_registry.TERMINAL_STATUSES:
                break
            await asyncio.sleep(0.1)
        assert final2["status"] == "stopped"
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
        server.should_exit = True
        try:
            await asyncio.wait_for(serving, 5)
        except Exception:
            serving.cancel()
        for name in ("agent.log", "PROMPT.txt", "REPORT.md", "roy.sock", ".roy-agent-id"):
            await asyncio.to_thread((workdir / name).unlink, missing_ok=True)
        await asyncio.to_thread(workdir.rmdir)
