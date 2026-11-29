"""Sandbox actuator: контейнер запускается только по серверной спецификации coder."""

from __future__ import annotations

import json
import logging
import os
import stat
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import open_regular_file, safe_relative_name
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.agents.adapters.registry import parse_chain
from swarmdeck.agents.contracts import parse_bootstrap
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.runtime.containers import (
    ContainerCommandTimeout,
    ContainerRuntime,
    ContainerState,
    SandboxMount,
    SandboxSpec,
)
from swarmdeck.runtime.seed import copy_seed, seed_name
from swarmdeck.services import leases, patches, prompts, resources
from swarmdeck.services import tasks as task_service
from swarmdeck.services.orchestrator import Candidate, LaunchOutcome
from swarmdeck.services.patch_capture import diff_against_seed
from swarmdeck.services.recovery import ContainerInfo
from swarmdeck.wire.c01_lease import StartedTaskRun
from swarmdeck.wire.c12_resource import ResourceKind
from swarmdeck.wire.enums import RunStatus
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

log = logging.getLogger("swarmdeck.sandbox")
RESULT_LIMIT = 128 * 1024
_ENDED = {RunStatus.finished.value, RunStatus.failed.value, RunStatus.cancelled.value, RunStatus.lost.value}


def _json_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate result field")
        value[key] = item
    return value


def _read_result(taskdir: Path, *, run_id: str, task_id: str) -> dict[str, Any]:
    root_fd = os.open(taskdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = open_regular_file(root_fd, ".swarmdeck/result.json")
        try:
            info = os.fstat(fd)
            if info.st_size > RESULT_LIMIT:
                raise ValueError("result too large")
            raw = bytearray()
            while chunk := os.read(fd, min(8192, RESULT_LIMIT + 1 - len(raw))):
                raw.extend(chunk)
                if len(raw) > RESULT_LIMIT:
                    raise ValueError("result too large")
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)
    result = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_json_no_duplicates)
    expected = {"run_id", "task_id", "outcome", "summary", "limitations", "files"}
    if not isinstance(result, dict) or set(result) != expected:
        raise ValueError("invalid result shape")
    if result["run_id"] != run_id or result["task_id"] != task_id:
        raise ValueError("result identity mismatch")
    if result["outcome"] not in {"completed", "partial", "failed"}:
        raise ValueError("invalid result outcome")
    if not isinstance(result["summary"], str) or not result["summary"].strip() or len(result["summary"]) > 2000:
        raise ValueError("invalid summary")
    if not isinstance(result["limitations"], list) or len(result["limitations"]) > 32 or any(
        not isinstance(item, str) or len(item) > 500 for item in result["limitations"]
    ):
        raise ValueError("invalid limitations")
    if not isinstance(result["files"], list) or len(result["files"]) > 5000:
        raise ValueError("invalid file list")
    if len(result["files"]) != len(set(result["files"])):
        raise ValueError("duplicate result path")
    for name in result["files"]:
        safe_relative_name(name)
        if name == ".swarmdeck" or name.startswith(".swarmdeck/"):
            raise ValueError("sandbox metadata is not an output file")
    assert_no_secrets(result)
    return result


def _write_file(path: Path, content: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("bootstrap file is not regular")
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        os.close(fd)


class SandboxActuator:
    """Контракт Launcher + ContainerInventory, совместимый с InProcessActuator."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        runtime: ContainerRuntime,
        *,
        image_digest: str,
        network: str = "none",
        workroot: Path,
        internal_networks: tuple[str, ...] = (),
        gateway_url: str = "http://gateway:8000",
        chain_config: Mapping[str, Any] | None = None,
        user: str = "1000:1000",
        tmpfs_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self._sm, self._runtime = sessionmaker, runtime
        self._image, self._network, self._workroot = image_digest, network, Path(workroot)
        self._internal_networks, self._gateway_url = tuple(internal_networks), gateway_url
        self._chain_config = dict(chain_config or {})
        self._user, self._tmpfs_bytes = user, tmpfs_bytes
        self._refs: dict[str, str] = {}
        self._task_ids: dict[str, str] = {}
        self._taskdirs: dict[str, Path] = {}
        self._tokens: dict[str, str] = {}
        self._live: set[str] = set()
        self._removed: set[str] = set()
        # Запуски, физически созданные этой песочницей: reaper не трогает
        # lease'ы/остановки, принадлежащие другому actuator'у.
        self._owned: set[str] = set()

    async def launch(self, started: StartedTaskRun, candidate: Candidate) -> LaunchOutcome:
        if candidate.role != "coder":
            return LaunchOutcome("not_started", "песочница запускает только роль coder")
        try:
            spec, taskdir = await self._prepare(started, candidate)
        except Exception:
            log.warning("запуск %s песочницы не подготовлен", started.run_id)
            return LaunchOutcome("not_started", "не удалось подготовить песочницу")
        try:
            ref = await self._runtime.start(spec)
        except ContainerCommandTimeout:
            # Ответ потерян, а контейнер мог создаться. Исход выясняем по инвентарю (у запуска своя метка): нашли — принимаем,
            # нет — доказанный отказ. «unknown» оставляем лишь когда инвентарь недоступен: у такого ожидания нет настоящей операции сверки.
            try:
                found = await self._runtime.list_by_label(f"swarmdeck.run_id={started.run_id}")
            except Exception:
                return LaunchOutcome("unknown", "исход запуска контейнера неизвестен", operation_id=uuid.uuid4())
            if not found:
                return LaunchOutcome("not_started", "контейнер не создан (проверено по инвентарю)")
            ref = found[0].physical_ref
        except Exception:
            return LaunchOutcome("not_started", "runtime отказал в запуске песочницы")
        try:
            async with transaction(self._sm) as session:
                leases_for_run = await resources.list_leases(session, run_id=started.run_id)
                executor = [lease for lease in leases_for_run if lease.kind is ResourceKind.executor]
                if len(executor) != 1 or executor[0].state.value != "reserved":
                    raise SwarmError(ErrorCode.state_conflict)
                lease = executor[0]
                await resources.activate(
                    session,
                    lease.resource_lease_id,
                    expected_revision=lease.revision,
                    physical_ref=ref,
                )
        except Exception:
            stopped = await self._remove_ref(ref)
            if not stopped:
                return LaunchOutcome("unknown", "контейнер не удалось убрать после ошибки lease", operation_id=uuid.uuid4())
            return LaunchOutcome("not_started", "не удалось активировать lease песочницы")
        self._refs[started.run_id] = ref
        self._owned.add(started.run_id)
        self._task_ids[started.run_id] = started.task_id
        self._taskdirs[started.run_id] = taskdir
        self._tokens[started.run_id] = started.run_token
        self._live.add(started.run_id)
        return LaunchOutcome("started")

    async def _prepare(self, started: StartedTaskRun, candidate: Candidate) -> tuple[SandboxSpec, Path]:
        async with transaction(self._sm) as session:
            run = await session.get(AgentRun, uuid.UUID(started.run_id), populate_existing=True)
            task = await session.get(Task, uuid.UUID(started.task_id), populate_existing=True)
            if (
                run is None or task is None or task.role != "coder" or task.role != candidate.role
                or str(task.id) != candidate.task_id or run.task_id != task.id or run.lease_id != uuid.UUID(started.lease_id)
                or run.status != RunStatus.starting.value
            ):
                raise ValueError("run role mismatch")
            bundle_id = uuid.UUID(str(run.prompt_bundle["prompt_bundle_id"]))
            bundle = await prompts.get_bundle(session, bundle_id)
            for lease in await resources.list_leases(session, run_id=started.run_id):
                if lease.kind is ResourceKind.executor and lease.state.value == "reserved":
                    executor = lease
                    break
            else:
                raise ValueError("executor lease missing")
            raw_bootstrap = {
                "schema_version": "0.2",
                "task_id": started.task_id,
                "run_id": started.run_id,
                "run_epoch": started.run_epoch,
                "task_revision": int_to_rev(task.revision),
                "role": "coder",
                "subrole": (task.params or {}).get("subrole"),
                "goal": task.goal,
                "workspace_ref": started.task_id,
                "prompt_bundle": bundle.model_dump(mode="json"),
                "adapter_ref": {
                    "name": "opencode",
                    "version": "1",
                    "image_digest": run.adapter["digest"],
                },
                "capabilities": list(run.capabilities),
                "checkpoint_artifact_id": await self._latest_checkpoint(session, task),
            }
            bootstrap = parse_bootstrap(raw_bootstrap)
            assert_no_secrets(bootstrap.model_dump(mode="json"))
            chain = dict(self._chain_config)
            assert_no_secrets(chain)
            parse_chain(chain)
            chain_json = json.dumps(chain, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(chain_json) > 256 * 1024:
                raise ValueError("CLI chain configuration is too large")
            bootstrap_json = json.dumps(bootstrap.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            goal_bytes = task.goal.encode("utf-8")
            executor_values = (executor.ram_bytes, executor.cpu_millicores, executor.pids)

        run_uuid = uuid.UUID(started.run_id)
        taskdir = self._task_directory(run_uuid)
        meta = taskdir / ".swarmdeck"
        meta.mkdir(mode=0o700)
        _write_file(meta / "bootstrap.json", bootstrap_json)
        _write_file(meta / "goal.txt", goal_bytes)
        _write_file(meta / "chain.json", chain_json)
        name = seed_name(task.goal)
        if name is not None:
            copy_seed(self._workroot.parent / "seeds", name, taskdir)  # SeedError → запуск не подготовлен, задача остаётся в очереди
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": "/work",
            "SWARMDECK_GATEWAY_URL": self._gateway_url,
            "SWARMDECK_RUN_TOKEN": started.run_token,
        }
        spec = SandboxSpec(
            image_digest=self._image,
            name=f"swarmdeck-{run_uuid.hex}",
            network=self._network,
            internal_networks=self._internal_networks,
            user=self._user,
            memory_bytes=executor_values[0],
            cpu_millicores=executor_values[1],
            pids_limit=executor_values[2],
            tmpfs_bytes=self._tmpfs_bytes,
            workroot=self._workroot,
            mounts=(SandboxMount("bind", taskdir, "/work"),),
            env=env,
            labels={
                "swarmdeck.run_id": started.run_id,
                "swarmdeck.task_id": started.task_id,
                "swarmdeck.lease": str(executor.resource_lease_id),
            },
            argv=("python", "-m", "swarmdeck.sandbox.entry"),
        )
        return spec, taskdir

    def _task_directory(self, run_uuid: uuid.UUID) -> Path:
        try:
            self._workroot.mkdir(mode=0o700, parents=True, exist_ok=True)
            root = self._workroot.resolve(strict=True)
            if self._workroot.absolute() != root or self._workroot.is_symlink():
                raise ValueError("workroot symlink")
            relative = safe_relative_name(str(run_uuid))
            path = root / relative
            path.mkdir(mode=0o700)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("unsafe task directory")
            os.chmod(path, 0o700)
            if path.resolve(strict=True).parent != root:
                raise ValueError("task directory escaped workroot")
            return path
        except FileExistsError as exc:
            raise ValueError("task directory already exists") from exc

    @staticmethod
    async def _latest_checkpoint(session: AsyncSession, task: Task) -> str | None:
        from swarmdeck.core.models.core import TaskWait

        wait = await session.scalar(
            select(TaskWait)
            .where(TaskWait.task_id == task.id, TaskWait.satisfied.is_(True), TaskWait.checkpoint_artifact_id.is_not(None))
            .order_by(TaskWait.generation.desc())
            .limit(1)
        )
        return None if wait is None else str(wait.checkpoint_artifact_id)

    async def reap(self) -> dict[str, list[str]]:
        report: dict[str, list[str]] = {"stopped": [], "released": [], "finished": []}
        try:
            containers = await self._runtime.list_by_label("swarmdeck.run_id")
        except Exception:
            return report
        by_run = {item.run_id: item for item in containers if item.run_id}
        async with transaction(self._sm) as session:
            stopping = [
                str(run_id)
                for run_id in await session.scalars(
                    select(AgentRun.run_id).where(AgentRun.status == RunStatus.stopping.value, AgentRun.finished_at.is_(None))
                )
                if str(run_id) in self._owned
            ]
            all_leases = await resources.list_leases(session)
            releasing = [
                lease for lease in all_leases
                if lease.state.value == "releasing" and lease.run_id is not None
                and str(lease.run_id) in self._owned
            ]
        for run_id in stopping:
            info = by_run.get(run_id)
            ref = info.physical_ref if info else self._refs.get(run_id)
            if ref is not None and not await self._remove_ref(ref):
                continue
            try:
                async with transaction(self._sm) as session:
                    run = await session.get(AgentRun, uuid.UUID(run_id), populate_existing=True)
                    expected_revision = None
                    if run is not None:
                        task = await session.get(Task, run.task_id, populate_existing=True)
                        if task is not None and task.active_run_id == run.run_id:
                            expected_revision = int_to_rev(task.revision)
                    await leases.confirm_run_stopped(session, run_id, expected_revision=expected_revision)
                report["stopped"].append(run_id)
                self._live.discard(run_id)
                self._tokens.pop(run_id, None)
            except SwarmError:
                continue

        for run_id, info in by_run.items():
            if run_id in stopping:
                continue
            try:
                state = await self._runtime.inspect(info.physical_ref)
            except Exception:
                continue
            if state.status in {"running", "created"}:
                self._live.add(run_id)
                continue
            if state.status == "missing":
                self._live.discard(run_id)
                continue
            self._live.discard(run_id)
            outcome, summary, limitations = self._result_for(run_id, info, state)
            token = self._tokens.get(run_id)
            if token is not None:
                try:
                    if await self._finish(run_id, token, outcome, summary, limitations):
                        report["finished"].append(run_id)
                except (SwarmError, ValueError, OSError):
                    pass
            if await self._remove_ref(info.physical_ref):
                self._refs.pop(run_id, None)
                self._task_ids.pop(run_id, None)
                self._taskdirs.pop(run_id, None)
                self._tokens.pop(run_id, None)

        for lease in releasing:
            try:
                if lease.physical_ref is None:
                    candidates = await self._runtime.list_by_label(f"swarmdeck.run_id={lease.run_id}") if lease.run_id else []
                    absent = not candidates
                else:
                    state = await self._runtime.inspect(lease.physical_ref)
                    absent = state.status == "missing"
                    if not absent and lease.physical_ref in self._removed:
                        absent = True
                if not absent:
                    continue
                async with transaction(self._sm) as session:
                    await resources.confirm_released(
                        session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True
                    )
                report["released"].append(str(lease.resource_lease_id))
            except Exception:
                continue
        occupied = {str(lease.run_id) for lease in all_leases if lease.run_id is not None}
        for run_id in [r for r in self._owned if r not in self._live and r not in occupied]:
            self._owned.discard(run_id)
        return report

    def _result_for(self, run_id: str, info: ContainerInfo, state: ContainerState) -> tuple[str, str, list[str]]:
        if state.status == "oom":
            return "failed", "Песочница завершилась из-за OOM.", ["oom"]
        try:
            result = _read_result(self._taskdirs[run_id], run_id=run_id, task_id=self._task_ids[run_id])
        except (KeyError, OSError, ValueError, TypeError, GuardViolation, json.JSONDecodeError):
            return "failed", "Песочница завершилась без проверяемого результата.", ["invalid_result"]
        taskdir = self._taskdirs[run_id]
        root_fd = os.open(taskdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in result["files"]:
                fd = open_regular_file(root_fd, name)
                os.close(fd)
        except (OSError, GuardViolation):
            return "failed", "Песочница вернула недопустимый список файлов.", ["invalid_result"]
        finally:
            os.close(root_fd)
        if result["outcome"] == "completed" and state.exit_code == 0:
            return "completed", result["summary"], result["limitations"]
        if result["outcome"] == "partial":
            return "partial", result["summary"], result["limitations"]
        if result["outcome"] == "failed":
            return "failed", result["summary"], result["limitations"]
        return "failed", "Песочница завершилась с ошибкой.", ["executor_error"]

    async def _finish(self, run_id: str, token: str, outcome: str, summary: str, limitations: list[str]) -> bool:
        async with transaction(self._sm) as session:
            run = await session.get(AgentRun, uuid.UUID(run_id), populate_existing=True)
            if run is None or run.status in _ENDED or run.status == RunStatus.stopping.value:
                return False
            task = await session.get(Task, run.task_id, populate_existing=True)
            if task is None or task.active_run_id != run.run_id:
                return False
            heartbeat = await leases.heartbeat(session, token)
            task = await session.get(Task, run.task_id, populate_existing=True)
            await task_service.finish_task(
                session,
                task.id,
                run_id=run_id,
                run_token=token,
                expected_revision=heartbeat.task_revision,
                outcome=outcome,
                summary=summary[:2000],
                reason=summary[:2000] if outcome == "failed" else None,
                limitations=limitations,
                artifact_ids=(),
            )
            if "oom" in limitations:
                await self._retry_after_oom(session, task.id)
            goal, task_id = task.goal, task.id
        if outcome in {"completed", "partial"}:
            await self._propose_patch(run_id, goal, task_id, summary)
        return True

    async def _propose_patch(self, run_id: str, goal: str, task_id: uuid.UUID, summary: str) -> None:
        """Результат кодера на `@seed` становится предложенным патчем (принимает владелец). Любой сбой запуск не трогает."""
        name = seed_name(goal)
        taskdir = self._taskdirs.get(run_id)
        if name is None or taskdir is None:
            return
        try:
            diff = diff_against_seed(self._workroot.parent / "seeds" / name, taskdir)
            if not diff:
                return
            async with transaction(self._sm) as session:
                await patches.propose_patch(
                    session, diff=diff, base_label=f"seed:{name}", summary=(summary.strip().splitlines() or ["результат кодера"])[0][:300] or "результат кодера",
                    task_id=task_id, run_id=uuid.UUID(run_id),
                )
        except Exception as exc:  # noqa: BLE001 — патч — удобство для владельца, а не часть результата запуска
            log.info("патч кодера %s не предложен: %s", run_id, type(exc).__name__)

    @staticmethod
    async def _retry_after_oom(session: AsyncSession, task_id: uuid.UUID) -> None:
        """План 04: OOM → `failed(oom)` и ровно одна автоматическая повторная попытка (новая задача со ссылкой `retry_of`).
        Признак `oom_retried` копируется в повтор, поэтому цепочка из OOM-повторов не растёт; пауза системы повтор не создаёт."""
        task = await session.get(Task, task_id, populate_existing=True)
        if task is None or (task.params or {}).get("oom_retried"):
            return
        try:
            async with session.begin_nested():
                created = await task_service.retry_task(session, task_id, expected_revision=int_to_rev(task.revision))
                retry = await session.get(Task, uuid.UUID(created.task_id), populate_existing=True)
                retry.params = {**(retry.params or {}), "oom_retried": True}
        except SwarmError as exc:
            log.warning("повтор после OOM не создан: %s", exc.code.value)

    async def _remove_ref(self, ref: str) -> bool:
        try:
            state = await self._runtime.inspect(ref)
            if state.status == "running":
                if not await self._runtime.kill(ref):
                    return False
            removed = await self._runtime.remove(ref)
            if not removed:
                return False
            final = await self._runtime.inspect(ref)
            if final.status != "missing":
                return False
            self._removed.add(ref)
            return True
        except Exception:
            return False

    async def renew(self) -> int:
        renewed = 0
        try:
            containers = await self._runtime.list_by_label("swarmdeck.run_id")
        except Exception:
            return 0
        live = {item.run_id for item in containers if item.run_id}
        for run_id in live:
            info = next(item for item in containers if item.run_id == run_id)
            try:
                state = await self._runtime.inspect(info.physical_ref)
                if state.status not in {"running", "created"}:
                    continue
                async with transaction(self._sm) as session:
                    for lease in await resources.list_leases(session, run_id=run_id):
                        if lease.kind is ResourceKind.executor and lease.state.value == "active":
                            await resources.renew(session, lease.resource_lease_id)
                            renewed += 1
                self._live.add(run_id)
            except Exception:
                continue
            await self._beat(run_id)
        return renewed

    async def _beat(self, run_id: str) -> None:
        """CLI в контейнере сам heartbeat не шлёт: пока контейнер жив, запуск держит actuator. Без этого lease запуска (60 с) истекал бы,
        задача до конца оставалась `starting`, а итог долгой задачи не мог быть принят."""
        token = self._tokens.get(run_id)
        if token is None:
            return
        try:
            async with transaction(self._sm) as session:
                await leases.heartbeat(session, token)
        except SwarmError as exc:
            log.info("heartbeat запуска %s отклонён: %s", run_id, exc.code.value)

    def live_run_ids(self) -> list[str]:
        return sorted(self._live)

    async def shutdown(self) -> None:
        try:
            containers = await self._runtime.list_by_label("swarmdeck.run_id")
        except Exception:
            return
        for item in containers:
            await self._remove_ref(item.physical_ref)
            if item.run_id:
                self._live.discard(item.run_id)

    async def list_containers(self) -> list[ContainerInfo]:
        return await self._runtime.list_by_label("swarmdeck.run_id")

    async def kill(self, physical_ref: str) -> bool:
        return await self._remove_ref(physical_ref)


__all__ = ["SandboxActuator"]
