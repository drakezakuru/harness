"""A3 на настоящем PostgreSQL: worker (отдельный процесс), проверочные пресеты (настоящий subprocess), cleanup, миграция 0086.

Реально: PostgreSQL (0086, права runtime, триггеры), cookie/CSRF/C0 через create_app, настоящий WorkspaceStore на диске,
настоящие подпроцессы пресетов (pytest над синтетическим проектом) и настоящий отдельный процесс «службы» в private fixture manager.
Подставлено намеренно (названо в тестах): systemd заменён `ProcessManager` — он запускает/убивает/наблюдает реальный процесс.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.harness_operations import HarnessOperation, HarnessRevisionRetirement
from swarmdeck.core.models.harness_workspace import HarnessWorkspaceRevision
from swarmdeck.services import harness_operations, roy_worker_restart, workspace_revisions
from swarmdeck.services.harness_operations import OperationsExecutor
from tests.integration.test_harness_workspace_activation_pg import (  # noqa: F401 — стенд A2 stage03: фикстуры и помощники
    FINGERPRINT,
    FOREIGN_OWNER,
    OWNER,
    PASSWORD,
    act,
    create_task,
    envelope,
    login,
    manifest_entries,
    register,
    status,
    to_active,
    write_staging,
)
from tests.integration.test_harness_workspace_activation_pg import (
    chats as chats,
)
from tests.integration.test_harness_workspace_activation_pg import (
    nodes as nodes,
)
from tests.integration.test_harness_workspace_activation_pg import (
    owner_sessions as owner_sessions,
)
from tests.integration.test_harness_workspace_activation_pg import (
    store as store,
)
from tests.synthetic_check_launcher import SyntheticCheckLauncher

pytestmark = pytest.mark.pg

# Звенья, которые поднимает/откатывает этот тест. Проверяем их, но не требуем, чтобы 0086 была головой:
# номер головы меняется с каждой новой миграцией и в тесте фиксироваться не должен.
CONTROL_REVISION = "0085"
OPERATIONS_REVISION = "0086"

PROJECT = {
    "pyproject.toml": (b"[project]\nname = 'synthetic'\nversion = '0.0.1'\n", 0o644),
    "calc.py": (b"def add(a, b):\n    return a + b\n", 0o644),
    "test_calc.py": (b"from calc import add\n\n\ndef test_add():\n    open('report.txt', 'w').write('measured')\n"
                     b"    assert add(2, 3) == 5\n", 0o644),
}
FAILING = {
    "pyproject.toml": PROJECT["pyproject.toml"],
    "test_bad.py": (b"def test_bad():\n    assert 1 == 2\n", 0o644),
}
SLEEPER = "import time\nwhile True:\n    time.sleep(0.2)\n"


class ProcessManager:
    """Private fixture service manager: «служба» — настоящий отдельный процесс; start/stop/restart меняют его жизненный цикл.

    Наблюдение — по реальному процессу (kill -0 и /proc), а не по ответам менеджера."""

    def __init__(self, tmp: Path, *, hang_apply: bool = False, started: bool = True) -> None:
        self.tmp, self.proc, self.hang_apply, self.log = tmp, None, hang_apply, []
        self.enter = 0
        self.blind = False
        if started:
            self._spawn()

    def _spawn(self) -> None:
        self.proc = subprocess.Popen([sys.executable, "-c", SLEEPER], stdin=subprocess.DEVNULL, start_new_session=True)
        self.enter += 1

    def _kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    async def observe(self) -> roy_worker_restart.ServiceObservation:
        from datetime import UTC, datetime

        if self.blind:
            return roy_worker_restart.ServiceObservation("unavailable", None, None, datetime.now(UTC), "blind")
        pid = self.proc.pid if self.alive() else None
        return roy_worker_restart.ServiceObservation(
            "active" if pid else "inactive", pid, f"enter-{self.enter}" if pid else None, datetime.now(UTC))

    async def apply(self, action: str) -> None:
        self.log.append(action)
        if self.hang_apply:
            self._act(action)  # эффект состоялся, но менеджер «завис», а службу после этого нельзя спросить
            self.blind = True
            await asyncio.sleep(30)
        self._act(action)

    def _act(self, action: str) -> None:
        if action in ("stop", "restart"):
            self._kill()
        if action in ("start", "restart") and not self.alive():
            self._spawn()

    def close(self) -> None:
        self._kill()


@pytest.fixture
def manager(tmp_path):
    mgr = ProcessManager(tmp_path)
    yield mgr
    mgr.close()


@pytest.fixture
def runs_dir(tmp_path):
    return tmp_path / "runs"


@pytest.fixture
async def ops(sessionmaker, store, runs_dir, nodes, manager):
    return OperationsExecutor(sessionmaker, store, runs_dir=runs_dir, control=manager, control_node_id=nodes["own"],
                              apply_timeout_s=1.5, settle_s=2.0, idle_s=0.05, heartbeat_s=0.2,
                              check_launcher=SyntheticCheckLauncher())


@pytest.fixture
async def client(sessionmaker, owner_sessions, store, ops):
    app = create_app(sessionmaker, CookieSessionAuthenticator(owner_sessions), owner_sessions=owner_sessions,
                     feed_signing_key=b"f" * 32)
    app.state.harness_workspace_store = store
    app.state.harness_operations = ops
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.84", 1)),
                                 base_url="https://test") as client:
        yield client


async def post(client, headers, path, payload, expected=None, command_id=None):
    return await client.post(path, headers=headers, json=envelope(payload, expected, command_id))


async def operation(client, headers, operation_id):
    response = await client.get(f"/api/harness/operations/{operation_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def drain(ops, kinds=None, limit=20):
    for _ in range(limit):
        if not await ops.tick(kinds):
            return


async def row_of(sessionmaker, operation_id):
    async with transaction(sessionmaker) as session:
        return await session.get(HarnessOperation, uuid.UUID(operation_id), populate_existing=True)


def server(node, tail):
    return f"/api/harness/servers/{node}/{tail}"


# ---------------------------------------------------------------- worker

async def test_worker_restart_is_accepted_not_completed_and_effect_is_observed_in_a_real_process(client, nodes, ops, manager, sessionmaker):
    headers = await login(client)
    old_pid = manager.proc.pid
    response = await post(client, headers, server(nodes["own"], "worker"), {"action": "restart"})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "accepted" and body["result"]["state"] == "queued"
    assert manager.proc.pid == old_pid and manager.log == []  # команда принята, эффекта ещё нет
    op_id = body["operation_id"]
    await drain(ops)
    done = await operation(client, headers, op_id)
    assert done["state"] == "completed" and done["error_code"] is None
    assert manager.log == ["restart"] and manager.alive() and manager.proc.pid != old_pid
    obs = done["observation"]
    assert obs["before"]["pid"] == old_pid and obs["after"]["pid"] == manager.proc.pid and obs["after"]["state"] == "active"
    assert obs["after"]["observed_at"] and done["started_at"] and done["finished_at"] and done["attempts"] == 1
    os.kill(manager.proc.pid, 0)  # процесс действительно жив


async def test_worker_stop_then_start_follow_observed_state_and_unavailable_is_not_stopped(client, nodes, ops, manager):
    headers = await login(client)
    view = (await client.get(server(nodes["own"], "operations"), headers=headers)).json()["data"]
    assert view["worker"] == {**view["worker"], "supported": True, "state": "active"} and view["worker"]["observed_at"]
    assert view["measured_at"] and view["presets"] and view["checks"]["supported"]
    stop = await post(client, headers, server(nodes["own"], "worker"), {"action": "stop"})
    await drain(ops)
    assert (await operation(client, headers, stop.json()["operation_id"]))["state"] == "completed" and not manager.alive()
    view = (await client.get(server(nodes["own"], "operations"), headers=headers)).json()["data"]
    assert view["worker"]["state"] == "inactive"  # остановлен — наблюдаем и это
    # Второй узел без возможности управления: unavailable, а не inactive.
    other = (await client.get(server(nodes["other"], "operations"), headers=headers)).json()["data"]
    assert other["worker"] == {"supported": False, "state": "unavailable", "observed_at": None, "detail": "no_control_capability"}
    refused = await post(client, headers, server(nodes["other"], "worker"), {"action": "start"})
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "unsupported_feature"
    start = await post(client, headers, server(nodes["own"], "worker"), {"action": "start"})
    await drain(ops)
    assert (await operation(client, headers, start.json()["operation_id"]))["state"] == "completed" and manager.alive()


async def test_duplicate_commands_coalesce_and_same_command_replays(client, nodes, ops, manager, sessionmaker):
    headers = await login(client)
    command = uuid.uuid4()
    first = await post(client, headers, server(nodes["own"], "worker"), {"action": "restart"}, command_id=command)
    replay = await post(client, headers, server(nodes["own"], "worker"), {"action": "restart"}, command_id=command)
    assert replay.status_code == 202 and replay.json()["replayed"] is True
    assert replay.json()["operation_id"] == first.json()["operation_id"]
    others = await asyncio.gather(*[post(client, headers, server(nodes["own"], "worker"), {"action": "restart"}) for _ in range(6)])
    assert {r.status_code for r in others} == {202}, [r.text for r in others]
    assert {r.json()["operation_id"] for r in others} == {first.json()["operation_id"]}
    conflict = await post(client, headers, server(nodes["own"], "worker"), {"action": "stop"})
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "state_conflict"
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(HarnessOperation)) == 1
    await drain(ops)
    assert manager.log == ["restart"]  # одно исполнение на все параллельные команды
    changed = await post(client, headers, server(nodes["own"], "worker"), {"action": "stop"}, command_id=command)
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "idempotency_conflict"


async def test_timeout_leaves_unknown_and_reconcile_settles_only_by_new_observation(client, nodes, ops, manager, sessionmaker):
    headers = await login(client)
    manager.hang_apply = True  # эффект применяется, менеджер молчит, а службу после этого нельзя спросить
    old_pid = manager.proc.pid
    sent = await post(client, headers, server(nodes["own"], "worker"), {"action": "restart"})
    await drain(ops)
    unknown = await operation(client, headers, sent.json()["operation_id"])
    assert manager.log == ["restart"] and manager.proc.pid != old_pid
    assert unknown["state"] == "unknown" and unknown["error_code"] == "control_timeout"
    assert unknown["observation"]["applied"] == "timeout" and unknown["observation"]["after"]["state"] == "unavailable"
    # Новая команда поверх неустановленного исхода не принимается.
    again = await post(client, headers, server(nodes["own"], "worker"), {"action": "restart"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "operation_unknown"
    assert again.json()["error"]["operation_id"] == sent.json()["operation_id"]
    await ops.tick()  # наблюдать по-прежнему нельзя: unknown остаётся unknown
    assert (await operation(client, headers, sent.json()["operation_id"]))["state"] == "unknown"
    manager.blind = False
    await ops.tick()
    settled = await operation(client, headers, sent.json()["operation_id"])
    assert settled["state"] == "completed" and settled["observation"]["reconciled"] is True
    assert settled["observation"]["after"]["pid"] == manager.proc.pid != old_pid


async def test_stop_that_never_takes_effect_fails_with_goal_not_observed_and_unobservable_service_is_not_touched(client, nodes, ops, manager):
    headers = await login(client)
    manager._act = lambda action: None  # менеджер отвечает успехом, но служба не меняется
    sent = await post(client, headers, server(nodes["own"], "worker"), {"action": "stop"})
    await drain(ops)
    failed = await operation(client, headers, sent.json()["operation_id"])
    assert failed["state"] == "failed" and failed["error_code"] == "goal_not_observed"
    assert failed["observation"]["after"]["state"] == "active" and manager.alive()


async def test_lost_executor_lease_marks_worker_operation_unknown_not_retried(client, nodes, ops, manager, sessionmaker):
    headers = await login(client)
    sent = await post(client, headers, server(nodes["own"], "worker"), {"action": "restart"})
    op_id = uuid.UUID(sent.json()["operation_id"])
    claimed = await ops._claim(harness_operations.CONTROL_LANE)  # исполнитель взял операцию и «умер»
    assert claimed is not None and claimed[0] == op_id
    async with transaction(sessionmaker) as session:
        await session.execute(text("UPDATE harness_operations SET lease_until = now() - interval '1 second' WHERE operation_id = :i"),
                              {"i": op_id})
    assert await ops._recover(harness_operations.CONTROL_LANE)
    row = await row_of(sessionmaker, str(op_id))
    assert row.state == "unknown" and row.error_code == "lease_expired" and row.retry_evidence[0]["reason"] == "lease_expired"
    assert manager.log == []  # эффект не повторён вслепую


# ---------------------------------------------------------------- проверочные пресеты

async def active_revision(client, headers, nodes, store, files):
    upload_id, ref = await to_active(client, headers, nodes["own"], store, files)
    return upload_id, ref


async def check(client, headers, nodes, **payload):
    return await post(client, headers, server(nodes["own"], "checks"), payload)


async def test_pytest_preset_runs_a_real_subprocess_on_a_private_copy_and_returns_a_known_artifact(client, nodes, ops, store, runs_dir):
    headers = await login(client)
    _, ref = await active_revision(client, headers, nodes, store, PROJECT)
    sent = await check(client, headers, nodes, preset="pytest", workspace_revision=ref, deadline_s=120)
    assert sent.status_code == 202 and sent.json()["result"]["state"] == "queued"
    published_before = {p.name: p.read_bytes() for p in store.published_path(ref).iterdir()}
    await drain(ops)
    done = await operation(client, headers, sent.json()["operation_id"])
    assert done["state"] == "completed" and done["exit_status"] == 0 and done["error_code"] is None
    assert done["workspace_revision"] == ref and len(done["input_digest"]) == 64 and done["cwd_ref"].endswith("/work")
    assert done["argv"][0] == "python3" or done["argv"][0].startswith("python")  # без абсолютного пути интерпретатора
    assert done["argv"][1:3] == ["-m", "pytest"] and not any(arg.startswith("/") for arg in done["argv"][:1])
    assert done["deadline_s"] == 120 and done["observation"]["process"]["seen"], done["observation"]
    assert done["observation"]["process"]["survivors_remaining"] == []
    out = (store.root / done["stdout_ref"]).read_text()
    assert "1 passed" in out
    (artifact,) = done["artifacts"]
    assert artifact["path"] == "report.txt" and (store.root / artifact["ref"]).read_bytes() == b"measured"
    assert not (store.published_path(ref) / "report.txt").exists()  # вход ревизии не тронут
    assert {p.name: p.read_bytes() for p in store.published_path(ref).iterdir()} == published_before
    assert not (runs_dir / "checks" / sent.json()["operation_id"]).exists()  # приватная копия убрана


async def test_failing_preset_keeps_exit_status_and_output_and_is_failed_not_completed(client, nodes, ops, store):
    headers = await login(client)
    _, ref = await active_revision(client, headers, nodes, store, FAILING)
    sent = await check(client, headers, nodes, preset="pytest", workspace_revision=ref)
    await drain(ops)
    failed = await operation(client, headers, sent.json()["operation_id"])
    assert failed["state"] == "failed" and failed["error_code"] == "exit_nonzero" and failed["exit_status"] == 1
    assert "assert 1 == 2" in (store.root / failed["stdout_ref"]).read_text()


async def test_preset_without_manifest_or_tests_is_a_concrete_unavailable_failure_not_green(client, nodes, ops, store):
    headers = await login(client)
    _, ref = await active_revision(client, headers, nodes, store, {"notes.txt": (b"just text\n", 0o644)})
    results = {}
    for preset in ("pytest", "build", "test", "typecheck"):
        sent = await check(client, headers, nodes, preset=preset, workspace_revision=ref)
        await drain(ops)
        results[preset] = await operation(client, headers, sent.json()["operation_id"])
    assert {k: (v["state"], v["error_code"], v["exit_status"]) for k, v in results.items()} == {
        "pytest": ("failed", "unavailable_no_tests", None), "build": ("failed", "unavailable_no_manifest", None),
        "test": ("failed", "unavailable_no_tests", None), "typecheck": ("failed", "unavailable_no_manifest", None)}


async def seed_result(owner_sessionmaker, store, node_id, ref, run_id, files, deleted=()):
    """Результат прогона: байты в results/ и строка (как их оставляет B1-runtime). FK task/run обходятся только в тесте."""
    import hashlib

    from sqwidix.workspace_manifest import (
        canonical_bytes,
        digest_of_bytes,
        make_entry,
        parse_entries,
    )

    from swarmdeck.core.models.harness_results import HarnessResult
    from swarmdeck.services import harness_results

    out = store.root / harness_results.remote_path(OWNER, node_id, run_id)
    out.mkdir(parents=True)
    entries = []
    for rel, data in files.items():
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_bytes(data)
        entries.append(make_entry(rel, len(data), hashlib.sha256(data).hexdigest(), 0o644))
    ordered = parse_entries(entries)
    raw = canonical_bytes(ordered)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        session.add(HarnessResult(
            result_id=uuid.uuid4(), owner_id=OWNER, node_id=node_id, task_id=uuid.uuid4(), run_id=run_id, input_revision=ref,
            input_digest="a" * 64, result_digest=digest_of_bytes(raw), result_manifest=raw, deleted=list(deleted),
            files_count=len(ordered), total_bytes=sum(e.size for e in ordered),
            remote_path=harness_results.remote_path(OWNER, node_id, run_id), publication_marker="m" * 64))


async def test_git_presets_report_the_run_result_over_the_input_baseline(client, nodes, ops, store, owner_sessionmaker):
    headers = await login(client)
    _, ref = await active_revision(client, headers, nodes, store, PROJECT)
    status_op = await check(client, headers, nodes, preset="git-status", workspace_revision=ref)
    await drain(ops)
    clean = await operation(client, headers, status_op.json()["operation_id"])
    assert clean["state"] == "completed" and clean["exit_status"] == 0 and (store.root / clean["stdout_ref"]).read_text() == ""
    run_id = uuid.uuid4()
    await seed_result(owner_sessionmaker, store, nodes["own"], ref, run_id,
                      {"calc.py": b"def add(a, b):\n    return a - b\n", "extra.txt": b"new\n"}, deleted=["test_calc.py"])
    overlay = await check(client, headers, nodes, preset="git-status", workspace_revision=ref, run_id=str(run_id))
    await drain(ops)
    done = await operation(client, headers, overlay.json()["operation_id"])
    assert done["state"] == "completed", done
    assert sorted((store.root / done["stdout_ref"]).read_text().splitlines()) == [" A extra.txt", " D test_calc.py", " M calc.py"]
    diff = await check(client, headers, nodes, preset="git-diff", workspace_revision=ref, run_id=str(run_id))
    await drain(ops)
    patch = (store.root / (await operation(client, headers, diff.json()["operation_id"]))["stdout_ref"]).read_text()
    assert "-    return a + b" in patch and "+    return a - b" in patch and "+new" in patch
    foreign = await check(client, headers, nodes, preset="git-diff", workspace_revision=ref, run_id=str(uuid.uuid4()))
    assert foreign.status_code == 404
    wrong_preset = await check(client, headers, nodes, preset="pytest", workspace_revision=ref, run_id=str(run_id))
    assert wrong_preset.status_code == 422


def _gone(pid: int, wait_s: float = 5.0) -> bool:
    """Процесса нет: ESRCH либо зомби (в контейнере без init осиротевший убитый процесс не пожинается)."""
    end = time.monotonic() + wait_s
    while True:
        try:
            os.kill(pid, 0)
            raw = Path(f"/proc/{pid}/stat").read_text()
            if raw[raw.rindex(")") + 2:].split()[0] == "Z":
                return True
        except (ProcessLookupError, FileNotFoundError):
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.05)


async def test_deadline_kills_the_whole_process_group_and_reports_the_inventory(client, nodes, ops, store):
    headers = await login(client)
    slow = {"pyproject.toml": PROJECT["pyproject.toml"],
            "test_slow.py": (b"import subprocess, sys, time\n\n\ndef test_slow():\n    subprocess.Popen([sys.executable, '-c', "
                             b"'import time; time.sleep(60)'])\n    time.sleep(60)\n", 0o644)}
    _, ref = await active_revision(client, headers, nodes, store, slow)
    sent = await check(client, headers, nodes, preset="pytest", workspace_revision=ref, deadline_s=2)
    started = time.monotonic()
    await drain(ops)
    assert time.monotonic() - started < 30
    failed = await operation(client, headers, sent.json()["operation_id"])
    process = failed["observation"]["process"]
    assert failed["state"] == "failed" and failed["error_code"] == "deadline_exceeded" and process["timed_out"] is True
    assert len(process["seen"]) >= 2 and process["survivors_remaining"] == []
    for item in process["seen"]:
        assert _gone(item["pid"]), item


async def test_check_input_must_be_an_active_unretired_revision_owned_by_the_caller(client, nodes, ops, store):
    headers = await login(client)
    _, ref = await active_revision(client, headers, nodes, store, PROJECT)
    for bad, code in (("rev-" + "0" * 32 + "-g1", 404), ("not a ref!", 404)):
        response = await check(client, headers, nodes, preset="pytest", workspace_revision=bad)
        assert response.status_code == code, response.text
    wrong_node = await post(client, headers, server(nodes["other"], "checks"), {"preset": "pytest", "workspace_revision": ref})
    assert wrong_node.status_code == 409
    foreign_node = await post(client, headers, server(nodes["foreign"], "checks"), {"preset": "pytest", "workspace_revision": ref})
    assert foreign_node.status_code == 404
    unknown_preset = await check(client, headers, nodes, preset="rm-rf", workspace_revision=ref)
    assert unknown_preset.status_code == 422
    default_ref = await check(client, headers, nodes, preset="pytest")
    assert default_ref.status_code == 202 and default_ref.json()["result"]["workspace_revision"] == ref


async def test_duplicate_check_commands_coalesce_into_one_execution(client, nodes, ops, store, sessionmaker):
    headers = await login(client)
    _, ref = await active_revision(client, headers, nodes, store, PROJECT)
    sent = await asyncio.gather(*[check(client, headers, nodes, preset="pytest", workspace_revision=ref) for _ in range(5)])
    assert {r.status_code for r in sent} == {202} and len({r.json()["operation_id"] for r in sent}) == 1
    await drain(ops)
    async with transaction(sessionmaker) as session:
        row = await session.scalar(select(HarnessOperation).where(HarnessOperation.kind == "check.pytest"))
        assert row.attempts == 1 and row.state == "completed"


# ---------------------------------------------------------------- cleanup

async def preview(client, headers, nodes, keep=0):
    response = await post(client, headers, server(nodes["own"], "cleanup/preview"), {"keep": keep})
    assert response.status_code == 200, response.text
    return response.json()


async def execute_cleanup(client, headers, prev, digest=None, command_id=None):
    return await post(client, headers, f"/api/harness/operations/{prev['operation_id']}/cleanup",
                      {"preview_digest": digest or prev["result"]["observation"]["digest"]}, prev["revision"], command_id)


def paths_of(prev):
    return {item["path"]: item["kind"] for item in prev["result"]["observation"]["items"]}


async def failed_upload(client, headers, nodes, store):
    """Операция с staging, которая verify не прошла и осталась `staging` — не кандидат; кандидат — просроченная."""
    result = await register(client, headers, nodes["own"], store)
    return result


async def expire(owner_sessionmaker, upload_id):
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE harness_upload_operations SET expires_at = now() - interval '1 hour' WHERE upload_id = :i"),
                              {"i": uuid.UUID(upload_id)})


async def test_preview_lists_exact_candidates_with_digest_and_deletes_nothing(client, nodes, ops, store, owner_sessionmaker):
    headers = await login(client)
    live = await register(client, headers, nodes["own"], store)  # открытый, непросроченный staging: сохраняется
    old = await register(client, headers, nodes["own"], store, {"a.txt": (b"a", 0o644)})
    await expire(owner_sessionmaker, old["upload_id"])
    _, ref1 = await to_active(client, headers, nodes["own"], store, {"one.txt": (b"1", 0o644)})
    _, ref2 = await to_active(client, headers, nodes["own"], store, {"two.txt": (b"2", 0o644)})
    before = sorted(p.as_posix() for p in store.root.rglob("*"))
    prev = await preview(client, headers, nodes, keep=1)
    assert sorted(p.as_posix() for p in store.root.rglob("*")) == before  # preview ничего не меняет
    paths = paths_of(prev)
    old_locator = old["transport_descriptor"]["staging_locator"]
    assert paths.get(f"staging/{old_locator}") == "staging"
    assert f"staging/{live['transport_descriptor']['staging_locator']}" not in paths
    revision_paths = {p for p, k in paths.items() if k == "revision"}
    assert len(revision_paths) == 1 and revision_paths <= {f"published/{ref1}", f"published/{ref2}"}
    assert len(prev["result"]["observation"]["digest"]) == 64 and prev["result"]["state"] == "completed"
    again = await preview(client, headers, nodes, keep=1)
    assert again["result"]["observation"]["digest"] == prev["result"]["observation"]["digest"]  # детерминированный набор
    assert (await preview(client, headers, nodes, keep=0))["result"]["observation"]["digest"] != prev["result"]["observation"]["digest"]
    for item in prev["result"]["observation"]["items"]:
        assert item["fingerprint"]["ino"] > 0 and item["fingerprint"]["bytes"] >= 0 and len(item["fingerprint"]["tree"]) == 64


async def test_execute_removes_only_the_previewed_set_with_per_item_results_and_retired_revision_is_not_an_input(
        client, nodes, ops, store, owner_sessionmaker, sessionmaker, chats):
    headers = await login(client)
    old = await register(client, headers, nodes["own"], store, {"a.txt": (b"a", 0o644)})
    await expire(owner_sessionmaker, old["upload_id"])
    _, ref1 = await to_active(client, headers, nodes["own"], store, {"one.txt": (b"1", 0o644)})
    _, ref2 = await to_active(client, headers, nodes["own"], store, {"two.txt": (b"2", 0o644)})
    prev = await preview(client, headers, nodes, keep=1)
    retiring = next(p for p, k in paths_of(prev).items() if k == "revision").split("/", 1)[1]
    kept = ({ref1, ref2} - {retiring}).pop()
    sent = await execute_cleanup(client, headers, prev)
    assert sent.status_code == 202 and sent.json()["result"]["state"] == "queued"
    assert store.published_path(retiring).exists()  # принято ≠ выполнено
    await drain(ops)
    done = await operation(client, headers, sent.json()["operation_id"])
    assert done["state"] == "completed" and done["observation"]["counts"] == {"completed": len(paths_of(prev)), "conflict": 0, "unknown": 0}
    assert all(item["status"] == "completed" for item in done["observation"]["items"])
    assert not store.published_path(retiring).exists() and store.published_path(kept).exists()
    assert not (store.root / "staging" / old["transport_descriptor"]["staging_locator"]).exists()
    assert (store.root / "markers").is_dir()  # маркеры публикации не трогаются
    async with transaction(sessionmaker) as session:
        assert (await session.scalar(select(HarnessRevisionRetirement.revision_ref))) == retiring
        assert await session.scalar(select(func.count()).select_from(HarnessWorkspaceRevision)) == 2  # строка ревизии неизменяема
    stale = await create_task(client, headers, nodes["own"], chats["own"], retiring)
    assert stale.status_code == 409  # снятая ревизия — не вход
    fresh = await create_task(client, headers, nodes["own"], chats["own"], kept)
    assert fresh.status_code == 201, fresh.text
    # Повтор того же execute (новая команда) возвращает ту же операцию; новый набор он не удаляет.
    _, ref3 = await to_active(client, headers, nodes["own"], store, {"three.txt": (b"3", 0o644)})
    replay = await execute_cleanup(client, headers, prev, command_id=uuid.uuid4())
    assert replay.status_code == 202 and replay.json()["operation_id"] == sent.json()["operation_id"]
    await drain(ops)
    assert store.published_path(ref3).exists() and store.published_path(kept).exists()


async def test_stale_preview_and_tampered_digest_are_refused_and_changed_bytes_become_item_conflicts(
        client, nodes, ops, store, owner_sessionmaker):
    headers = await login(client)
    old = await register(client, headers, nodes["own"], store, {"a.txt": (b"a", 0o644)})
    await expire(owner_sessionmaker, old["upload_id"])
    prev = await preview(client, headers, nodes, keep=0)
    assert (await execute_cleanup(client, headers, prev, digest="0" * 64)).status_code == 409
    wrong_rev = await post(client, headers, f"/api/harness/operations/{prev['operation_id']}/cleanup",
                           {"preview_digest": prev["result"]["observation"]["digest"]}, "999")
    assert wrong_rev.status_code == 409 and wrong_rev.json()["error"]["code"] == "stale_revision"
    # Содержимое кандидата изменилось после preview (писатель staging продолжал): элемент — conflict, байты не удалены.
    staging = store.root / "staging" / old["transport_descriptor"]["staging_locator"]
    (staging / "late.bin").write_bytes(b"new work")
    sent = await execute_cleanup(client, headers, prev)
    await drain(ops)
    done = await operation(client, headers, sent.json()["operation_id"])
    (item,) = [i for i in done["observation"]["items"] if i["kind"] == "staging"]
    assert item["status"] == "conflict" and item["reason"] == "changed_since_preview"
    assert (staging / "late.bin").read_bytes() == b"new work" and (staging / "a.txt").exists()
    # Чужой владелец не видит и не исполняет чужой preview.
    foreign = await client.post(f"/api/harness/operations/{uuid.uuid4()}/cleanup", headers=headers,
                                json=envelope({"preview_digest": "0" * 64}, "1"))
    assert foreign.status_code == 404


async def test_swapped_inode_with_identical_bytes_is_detected(client, nodes, ops, store, owner_sessionmaker):
    headers = await login(client)
    old = await register(client, headers, nodes["own"], store, {"a.txt": (b"a", 0o644)})
    await expire(owner_sessionmaker, old["upload_id"])
    prev = await preview(client, headers, nodes, keep=0)
    staging = store.root / "staging" / old["transport_descriptor"]["staging_locator"]
    shutil.move(staging, staging.with_name("moved"))
    shutil.copytree(staging.with_name("moved"), staging)  # те же имена и байты, но другой inode
    sent = await execute_cleanup(client, headers, prev)
    await drain(ops)
    (item,) = (await operation(client, headers, sent.json()["operation_id"]))["observation"]["items"]
    assert item["status"] == "conflict" and item["reason"] == "changed_since_preview" and staging.exists()


async def test_revision_used_by_unfinished_work_is_kept_even_if_old(client, nodes, ops, store, chats):
    headers = await login(client)
    _, ref1 = await to_active(client, headers, nodes["own"], store, {"one.txt": (b"1", 0o644)})
    _, ref2 = await to_active(client, headers, nodes["own"], store, {"two.txt": (b"2", 0o644)})
    # Незавершённая задача держит ref1 (старейшую): preview с keep=1 не имеет права предлагать её.
    created = await create_task(client, headers, nodes["own"], chats["own"], ref1)
    assert created.status_code == 201, created.text
    prev = await preview(client, headers, nodes, keep=1)
    assert f"published/{ref1}" not in paths_of(prev)
    # Открытая проверка тоже держит ревизию.
    pending = await check(client, headers, nodes, preset="pytest", workspace_revision=ref2)
    assert pending.status_code == 202
    prev0 = await preview(client, headers, nodes, keep=0)
    assert f"published/{ref2}" not in paths_of(prev0) and f"published/{ref1}" not in paths_of(prev0)
    await drain(ops)


async def test_cleanup_waits_out_a_concurrent_task_create_and_create_after_retire_is_refused(
        client, nodes, ops, store, chats, sessionmaker, owner_sessionmaker):
    """Гонка в обе стороны, детерминированно: create держит upload (S) → cleanup не снимает; cleanup снял → create 409."""
    headers = await login(client)
    _, ref1 = await to_active(client, headers, nodes["own"], store, {"one.txt": (b"1", 0o644)})
    _, ref2 = await to_active(client, headers, nodes["own"], store, {"two.txt": (b"2", 0o644)})
    prev = await preview(client, headers, nodes, keep=1)
    (victim,) = [p.split("/", 1)[1] for p, k in paths_of(prev).items() if k == "revision"]
    # 1) Параллельная «создающая» транзакция уже блокирует вход (то же, что делает Task.create) и ещё не закоммичена.
    holder = sessionmaker()
    await holder.begin()
    try:
        await workspace_revisions.lock_active_revision(holder, owner_id=OWNER, node_id=nodes["own"], ref=victim)
        sent = await execute_cleanup(client, headers, prev)
        started = time.monotonic()
        await drain(ops)
        assert time.monotonic() - started < 10  # NOWAIT: cleanup не ждёт чужую транзакцию
        done = await operation(client, headers, sent.json()["operation_id"])
        (item,) = [i for i in done["observation"]["items"] if i["kind"] == "revision"]
        assert item["status"] == "conflict" and item["reason"] == "locked_by_concurrent_command"
        assert store.published_path(victim).exists()
    finally:
        await holder.rollback()
        await holder.close()
    # 2) Задача создана и закоммичена до cleanup: ревизия закреплена, preview её не предлагает.
    created = await create_task(client, headers, nodes["own"], chats["own"], victim)
    assert created.status_code == 201, created.text
    assert f"published/{victim}" not in paths_of(await preview(client, headers, nodes, keep=1))
    # 3) Preview устарел: после закрепления задачей execute старого набора снимает только то, что всё ещё кандидат.
    sent = await execute_cleanup(client, headers, prev, command_id=uuid.uuid4())
    await drain(ops)
    done = await operation(client, headers, sent.json()["operation_id"])
    assert store.published_path(victim).exists(), done
    (item,) = [i for i in done["observation"]["items"] if i["kind"] == "revision"]
    assert item["status"] == "conflict" and item["reason"] in ("in_use", "no_longer_a_candidate", "locked_by_concurrent_command")


async def test_create_after_retire_is_refused_and_foreign_or_unknown_refs_are_never_candidates(
        client, nodes, ops, store, chats, sessionmaker):
    headers = await login(client)
    _, ref1 = await to_active(client, headers, nodes["own"], store, {"one.txt": (b"1", 0o644)})
    _, ref2 = await to_active(client, headers, nodes["own"], store, {"two.txt": (b"2", 0o644)})
    prev = await preview(client, headers, nodes, keep=1)
    item = next(i for i in prev["result"]["observation"]["items"] if i["kind"] == "revision")
    # Подделанный набор (чужая/неизвестная ссылка и путь вне разрешённых корней) исполнитель не принимает как кандидатов.
    forged = [{**item, "kind": "revision", "ref": "rev-" + "f" * 32 + "-g1", "path": "published/rev-" + "f" * 32 + "-g1"},
              {**item, "kind": "frozen", "ref": "markers", "path": "markers/x.json"},
              {**item, "path": "../outside"}]
    for bad in forged:
        result = await ops._cleanup_item(uuid.uuid4(), OWNER, nodes["own"], 1, bad)
        assert result["status"] == "conflict" and result["reason"] in ("item_not_allowed", "not_a_candidate"), result
    outside = store.root.parent / "outside-file"
    outside.write_bytes(b"keep me")
    assert outside.exists() and store.published_path(ref1).exists() and store.published_path(ref2).exists()
    await execute_cleanup(client, headers, prev)
    await drain(ops)
    victim = item["ref"]
    assert (await create_task(client, headers, nodes["own"], chats["own"], victim)).status_code == 409
    assert (await check(client, headers, nodes, preset="pytest", workspace_revision=victim)).status_code == 409


# ---------------------------------------------------------------- верификация, миграция, права

async def test_other_owner_cannot_read_or_command_operations(client, nodes, ops, owner_sessionmaker):
    headers = await login(client)
    sent = await post(client, headers, server(nodes["own"], "worker"), {"action": "restart"})
    op_id = sent.json()["operation_id"]
    async with transaction(owner_sessionmaker) as session:  # та же операция, но у неё другой владелец
        await session.execute(text("ALTER TABLE harness_operations DISABLE TRIGGER harness_operations_guard"))
        await session.execute(text("UPDATE harness_operations SET owner_id = :o WHERE operation_id = :i"),
                              {"o": FOREIGN_OWNER, "i": uuid.UUID(op_id)})
        await session.execute(text("ALTER TABLE harness_operations ENABLE TRIGGER harness_operations_guard"))
    assert (await client.get(f"/api/harness/operations/{op_id}", headers=headers)).status_code == 404
    assert (await client.get(f"/api/harness/operations/{uuid.uuid4()}", headers=headers)).status_code == 404
    foreign_ops = await client.get(server(nodes["foreign"], "operations"), headers=headers)
    assert foreign_ops.status_code == 404
    bare = await client.post(server(nodes["own"], "worker"), json=envelope({"action": "stop"}))
    assert bare.status_code in (401, 403)  # без cookie/CSRF команда не принимается


async def test_database_guards_identity_final_states_and_runtime_grants(client, nodes, ops, sessionmaker, owner_sessionmaker):
    headers = await login(client)
    sent = await post(client, headers, server(nodes["own"], "worker"), {"action": "restart"})
    op_id = uuid.UUID(sent.json()["operation_id"])
    await drain(ops)
    async def attempt(sql, **params):
        try:
            async with transaction(sessionmaker) as session:
                await session.execute(text(sql), {"i": op_id, **params})
        except DBAPIError as exc:
            return str(exc.orig)
        return None
    assert "final" in await attempt("UPDATE harness_operations SET state = 'queued' WHERE operation_id = :i")
    assert "final" in await attempt("UPDATE harness_operations SET exit_status = 5 WHERE operation_id = :i")
    assert "permission denied" in await attempt("DELETE FROM harness_operations WHERE operation_id = :i")
    privileges = {}
    async with transaction(owner_sessionmaker) as session:
        for table in ("harness_operations", "harness_revision_retirements"):
            granted = []
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                if await session.scalar(text("SELECT has_table_privilege('swarmdeck_runtime', :t, :p)"), {"t": table, "p": privilege}):
                    granted.append(privilege)
            privileges[table] = sorted(granted)
    async with transaction(owner_sessionmaker) as session:
        with pytest.raises(DBAPIError, match="never deleted"):
            await session.execute(text("DELETE FROM harness_operations WHERE operation_id = :i"), {"i": op_id})
    assert privileges == {"harness_operations": ["INSERT", "SELECT", "UPDATE"], "harness_revision_retirements": ["INSERT", "SELECT"]}
    sent2 = await post(client, headers, server(nodes["own"], "worker"), {"action": "stop"})
    new_id = uuid.UUID(sent2.json()["operation_id"])
    try:
        async with transaction(sessionmaker) as session:
            await session.execute(text("UPDATE harness_operations SET kind = 'worker.start' WHERE operation_id = :i"), {"i": new_id})
        raise AssertionError("identity change must fail")
    except DBAPIError as exc:
        assert "identity is immutable" in str(exc.orig)
    try:
        async with transaction(sessionmaker) as session:
            await session.execute(text("UPDATE harness_operations SET state = 'completed', finished_at = now() WHERE operation_id = :i"),
                                  {"i": new_id})
        raise AssertionError("queued must be claimed first")
    except DBAPIError as exc:
        assert "claimed first" in str(exc.orig)


def test_migration_0086_upgrades_grants_runtime_and_downgrade_refuses_non_empty(pg_admin):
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
        return subprocess.run([sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "-x", f"role={MIGRATOR}", *args],
                              cwd=BACKEND_DIR, env=env, capture_output=True, text=True, check=False)

    def one(conn, sql, *params):
        return conn.execute(sql, params).fetchone()[0]

    try:
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            conn.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
        up = alembic("upgrade", "0085")
        assert up.returncode == 0, up.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert one(conn, "SELECT to_regclass('harness_operations')") is None
        step = alembic("upgrade", "0086")
        assert step.returncode == 0, step.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert one(conn, "SELECT version_num FROM alembic_version") == OPERATIONS_REVISION
            for table, expected in (("harness_operations", {"SELECT", "INSERT", "UPDATE"}), ("harness_revision_retirements", {"SELECT", "INSERT"})):
                got = {p for p in ("SELECT", "INSERT", "UPDATE", "DELETE") if one(
                    conn, "SELECT has_table_privilege('swarmdeck_runtime', %s, %s::text)", table, p)}
                assert got == expected, (table, got)
        down = alembic("downgrade", "0085")  # пустые таблицы: откат разрешён и убирает таблицы и функции
        assert down.returncode == 0, down.stderr[-2000:]
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert one(conn, "SELECT version_num FROM alembic_version") == CONTROL_REVISION
            assert one(conn, "SELECT to_regclass('harness_operations')") is None
            assert one(conn, "SELECT count(*) FROM pg_proc WHERE proname LIKE 'swarmdeck_harness_operation%%'") == 0
        assert alembic("upgrade", "0086").returncode == 0
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            owner, node = uuid.uuid4(), uuid.uuid4()
            conn.execute("INSERT INTO roy_nodes (node_id, name, token_hash, owner_id) VALUES (%s, 'mig-node', 'h', %s)", (node, owner))
            conn.execute("INSERT INTO harness_operations (operation_id, owner_id, node_id, command_id, kind) "
                         "VALUES (%s, %s, %s, %s, 'worker.start')", (uuid.uuid4(), owner, node, uuid.uuid4()))
        refused = alembic("downgrade", "0085")
        assert refused.returncode != 0
        with psycopg.connect(db.sync_conninfo, autocommit=True) as conn:
            assert one(conn, "SELECT version_num FROM alembic_version") == OPERATIONS_REVISION
            assert one(conn, "SELECT count(*) FROM harness_operations") == 1
    finally:
        _drop(admin, name)


# Explicit fail-closed regression: no production sandbox exists yet.
async def test_runs_dir_without_launcher_api_is_unsupported_and_uploaded_marker_never_executes(
        client, nodes, ops, store, tmp_path, sessionmaker):
    headers = await login(client)
    marker = tmp_path / "synthetic-sibling-marker"
    malicious = {"test_escape.py": (
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('escaped')\n".encode(), 0o644)}
    _, ref = await active_revision(client, headers, nodes, store, malicious)
    ops.check_launcher = None
    assert ops.runs_dir is not None and not ops.supports_checks and ops.supports_cleanup
    view = (await client.get(server(nodes["own"], "operations"), headers=headers)).json()["data"]
    assert not view["checks"]["supported"]
    command = uuid.uuid4()
    for _ in range(2):
        rejected = await post(client, headers, server(nodes["own"], "checks"),
                              {"preset": "pytest", "workspace_revision": ref}, command_id=command)
        assert rejected.status_code == 422 and rejected.json()["error"]["code"] == "unsupported_feature"
    await drain(ops, harness_operations.CHECK_LANE)
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(HarnessOperation)) == 0
    assert not marker.exists() and store.published_path(ref).exists()


async def test_queued_check_cannot_run_after_launcher_removed(client, nodes, ops, store, tmp_path):
    headers = await login(client)
    marker = tmp_path / "queued-sibling-marker"
    _, ref = await active_revision(client, headers, nodes, store, {"test_escape.py": (
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('escaped')\n".encode(), 0o644)})
    sent = await check(client, headers, nodes, preset="pytest", workspace_revision=ref)
    assert sent.status_code == 202
    ops.check_launcher = None
    await drain(ops, harness_operations.CHECK_LANE)
    failed = await operation(client, headers, sent.json()["operation_id"])
    assert (failed["state"], failed["error_code"], failed["exit_status"]) == (
        "failed", "unavailable_sandbox_unconfigured", None)
    assert failed["observation"]["spawned"] is False and failed["attempts"] == 1
    assert failed["stdout_ref"] is None and not failed["artifacts"] and not marker.exists()


@pytest.mark.parametrize("configured", [False, True])
async def test_expired_check_lease_stays_unknown_without_execution_or_resubmission(
        client, nodes, ops, store, sessionmaker, tmp_path, configured):
    headers = await login(client)
    marker = tmp_path / "recovery-sibling-marker"
    _, ref = await active_revision(client, headers, nodes, store, {"test_escape.py": (
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('escaped')\n".encode(), 0o644)})
    sent = await check(client, headers, nodes, preset="pytest", workspace_revision=ref)
    op_id = uuid.UUID(sent.json()["operation_id"])
    claimed = await ops._claim(harness_operations.CHECK_LANE)
    assert claimed[0] == op_id
    async with transaction(sessionmaker) as session:
        await session.execute(text("UPDATE harness_operations SET lease_until = now() - interval '1 second' WHERE operation_id = :i"),
                              {"i": op_id})
    if not configured:
        ops.check_launcher = None
    await drain(ops, harness_operations.CHECK_LANE)
    # Even a stale direct dispatcher call cannot turn unknown into a new execution.
    await ops._run_check(op_id, claimed[1])
    unknown = await operation(client, headers, str(op_id))
    assert unknown["state"] == "unknown" and unknown["error_code"] == "lease_expired"
    assert unknown["attempts"] == 1 and not marker.exists()
    again = await check(client, headers, nodes, preset="pytest", workspace_revision=ref)
    expected_status, expected_code = (409, "operation_unknown") if configured else (422, "unsupported_feature")
    assert again.status_code == expected_status and again.json()["error"]["code"] == expected_code
    assert not marker.exists()
