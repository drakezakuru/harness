"""Actuator harness (B1): настоящий серверный runtime `harness.loop` внутри процесса сервера. Не второй планировщик.

C01 создаёт AgentRun (`start_task`), `launch` лишь исполняет его: проверка владельца/узла/ревизии/адаптера/прав/эпох
(`harness_runtime.prepare`) → bind + begin_execution (COMMIT до любого входа в файлы или runtime) → первый heartbeat →
копия неизменяемого входа в рабочий каталог ИМЕННО ЭТОГО запуска → поток `run_server_task`. Runtime принадлежит серверу:
обрыв соединения клиента владельца его не трогает; останавливают его только отзыв lease, СТОП, пауза и закрытие процесса.

Деньги — только через шлюз (резерв → dispatch → usage/reconcile, общий лимит владельца); локальный `cost_usd` харнесса
не участвует. Результат (изменённые/новые файлы + удаления) копируется в отдельный каталог результата, манифест считается по
скопированным байтам, строка результата и `finish_task` пишутся одной транзакцией.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import itertools
import json
import logging
import os
import shutil
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

from sqwidix.model import ModelDeadline
from sqwidix.server_model import ServerChatReply, ServerModelRefused
from sqwidix.server_runtime import (
    ServerRuntimeError,
    compute_result,
    copy_tree,
    run_server_task,
    tree_manifest,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.api.auth import AuthContext
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.gateway import chat as gateway_chat
from swarmdeck.gateway.relay import JsonResult
from swarmdeck.services import (
    harness_bindings,
    harness_children,
    harness_control,
    harness_results,
    harness_runtime,
    leases,
    resources,
    tasks,
)
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.services.common import db_now
from swarmdeck.services.harness_workspace_store import WorkspaceStore
from swarmdeck.services.orchestrator import Candidate, LaunchOutcome
from swarmdeck.services.recovery import ContainerInfo
from swarmdeck.wire.c01_lease import StartedTaskRun
from swarmdeck.wire.enums import RunStatus
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

log = logging.getLogger("swarmdeck.harness_runtime")
PREFIX = "harness:"
# Имя сессии внутри каталога попытки. Постоянное, потому что каталог задачи/попытки уже уникален:
# раньше имя включало run_id, и перевыдача открывала пустую сессию, теряя работу прошлой попытки.
HARNESS_SESSION_ID = "session"
HEARTBEAT_EVERY = 15.0  # lease живёт 60 с
COPY_BEAT_AFTER = 20.0  # копия входа дольше этого срока продлевает lease (оно живёт 60 с), иначе большой вход его израсходует
STOP_WAIT = 30.0  # сколько reap ждёт выхода потока после сигнала остановки
FOREIGN_GRACE = timedelta(seconds=120)  # запуск чужого/прежнего процесса считается физически ушедшим только после двух lease
_STOP_CODES = {ErrorCode.stale_run, ErrorCode.system_paused, ErrorCode.not_found, ErrorCode.authority_unavailable}
_FAILED_STOPS = frozenset({"model_error", "protocol_errors", "crash", "child_crash"})
_FAILED_STOP_TEXT = {
    "model_error": "модель не ответила",
    "protocol_errors": "ошибки протокола",
    "crash": "падение харнесса",
    "child_crash": "дочерний агент завершился аварийно",
}
_FAILURE_REASON_MAX = 1024
_SUMMARY_TEXT_MAX = 16000
_SUMMARY_FALLBACK = "Результат без текста."
Resolver = object  # .resolve(role: str, important: bool) -> Awaitable[str]


@dataclass
class _Live:
    run_id: uuid.UUID
    stop: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task | None = None
    worker: asyncio.Future | None = None
    exited: bool = False
    model_profile: str | None = None


async def _settle_worker(future: asyncio.Future, stop: threading.Event) -> object:
    """Cancellation requests stop, but never cancels a running executor future.

    Retain the owning coroutine until the thread actually returns. Repeated
    cancellation is handled too. This yields to the event loop; callers of
    stop/shutdown still have their own bounded asyncio.wait timeout.
    """
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(future)
            break
        except asyncio.CancelledError:
            stop.set()
            cancelled = True
            if future.done():
                # A worker may itself raise CancelledError (a completed future,
                # not a cancelled wrapper). Retrieve it once instead of spinning.
                # A cancelled wrapper alone does not prove physical absence.
                future.result()
                raise
        except BaseException:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


def spawn_capable(prepared) -> bool:
    """Даёт ли запуск детям право `children.spawn` (только корень harness-задачи; у ребёнка его нет).

    Берётся из проверенного bootstrap, а не из роли: именно эта выдача прав поедет в AuthContext и в
    `tasks.spawn_child`. Тесты без bootstrap считаются неспособными порождать детей.
    """
    bootstrap = getattr(prepared, "bootstrap", None)
    return "children.spawn" in tuple(getattr(bootstrap, "capabilities", ()) or ())


def produce_parent_result(*, store_root: Path, prepared, run_dir: Path, parts) -> tuple[Any, Any, dict[str, Any] | None]:
    """Publish the parent's own result, explicitly merging any child results.

    Считать результат работы и, если у корня есть завершённые дети, ЯВНО слить его с их результатами.
    Без детей поведение прежнее: `compute_result` пишет прямо в каталог результата запуска. С детьми собственный
    результат считается в отдельный каталог `own-result`, а `harness_children.merge_publish` раскладывает объединение
    (конфликтующие версии — рядом в `conflicts/<ключ>/<путь>`); слияние возвращается как evidence. Работает в потоке.
    """
    out_dir = Path(store_root) / harness_results.remote_path(prepared.owner_id, prepared.node_id, prepared.run_id)
    if not parts:
        out_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        result = compute_result(prepared.manifest, Path(run_dir) / "work", out_dir)
        return result.files, result.deleted, None
    staging = Path(run_dir) / "own-result"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        own = compute_result(prepared.manifest, Path(run_dir) / "work", staging)
        merged = harness_children.merge_publish(
            Path(store_root), owner_id=prepared.owner_id, node_id=prepared.node_id, run_id=prepared.run_id,
            base=prepared.manifest, own=own, own_dir=staging, parts=parts)
        return merged.files, merged.deleted, merged.evidence.get("merge")
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def cleanup_published_result(out_dir: Path) -> None:
    """Убрать байты несостоявшейся публикации вместе с каталогом конфликтов слияния."""
    shutil.rmtree(out_dir, ignore_errors=True)
    shutil.rmtree(Path(out_dir).parent / "conflicts", ignore_errors=True)


def _bounded_failure_reason(stop_reason: str, summary: object) -> str:
    """Непустая безопасная причина отказа: сохраняет очищенный summary, иначе даёт текст по stop_reason."""
    text = summary.strip() if isinstance(summary, str) else ""
    if not text:
        return _FAILED_STOP_TEXT.get(stop_reason, "аварийная остановка запуска")
    return text if len(text) <= _FAILURE_REASON_MAX else text[:_FAILURE_REASON_MAX]


def _published_summary(summary: object) -> str:
    """Непустая безопасная сводка итога: очищенный текст в границе 16000, иначе честный fallback."""
    text = summary.strip() if isinstance(summary, str) else ""
    if not text:
        return _SUMMARY_FALLBACK
    return text if len(text) <= _SUMMARY_TEXT_MAX else text[:_SUMMARY_TEXT_MAX]


def _terminal_outcome(report) -> tuple[str, str | None]:
    """Единая таблица исхода серверного запуска: аварийные stop-причины -> failed, не partial."""
    if report.stop_reason == "finish" and not bool(getattr(report, "partial", False)):
        return "completed", None
    if report.stop_reason in _FAILED_STOPS:
        return "failed", _bounded_failure_reason(report.stop_reason, getattr(report, "summary", ""))
    return "partial", None


class HarnessActuator:
    supports_harness = True

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        gateway,
        store: WorkspaceStore,
        runs_root: Path,
        resolver: Resolver,
        *,
        max_steps: int = 400,
        max_minutes: float = 120.0,
        heartbeat_every: float = HEARTBEAT_EVERY,
        adapter_digest: str = harness_runtime.ADAPTER_DIGEST,
        adapter_version: str = harness_runtime.ADAPTER_VERSION,
        closing: Callable[[], bool] = lambda: False,
    ) -> None:
        self._sm, self._gateway, self._store = sessionmaker, gateway, store
        self._runs_root = Path(runs_root)
        if not self._runs_root.is_absolute() or self._runs_root.resolve().is_relative_to(Path(store.root).resolve()):
            raise ValueError("runs_root must be an absolute path outside the workspace store")
        self._runs_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._resolver, self._max_steps, self._max_minutes = resolver, max_steps, max_minutes
        self._beat, self._digest, self._version, self._closing = heartbeat_every, adapter_digest, adapter_version, closing
        self._copy_beat_after = COPY_BEAT_AFTER
        self._live: dict[str, _Live] = {}
        self._launching: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}

    # ---- Launcher ---------------------------------------------------------------------------------------------------

    async def launch(self, started: StartedTaskRun, candidate: Candidate) -> LaunchOutcome:
        if candidate.execution != "harness":
            return LaunchOutcome("not_started", "не harness-запуск")
        key = started.run_id
        lock = self._locks.setdefault(key, asyncio.Lock())
        self._launching.add(key)
        try:
            async with lock:
                if key in self._live:
                    return LaunchOutcome("started")  # тот же запуск уже исполняется этим процессом: второго входа нет
                return await self._launch(started, uuid.UUID(key))
        finally:
            self._launching.discard(key)
            self._locks.pop(key, None)

    async def _launch(self, started: StartedTaskRun, run_id: uuid.UUID) -> LaunchOutcome:
        try:
            async with transaction(self._sm) as session:
                prepared = await harness_runtime.prepare(
                    session, run_id, adapter_digest=self._digest, adapter_version=self._version)
        except harness_runtime.NotStarted as exc:
            return LaunchOutcome("not_started", str(exc)[:200])
        except harness_runtime.InvalidLaunch as exc:
            return LaunchOutcome("failed", str(exc)[:200])
        except Exception as exc:  # noqa: BLE001 — до begin_execution ни квитанции, ни входа в runtime быть не могло
            log.warning("запуск %s не подготовлен: %s", run_id, type(exc).__name__)
            return LaunchOutcome("not_started", "не удалось подготовить запуск")
        # --- begin_execution: после COMMIT вход в runtime разрешён, и только одному вызывающему -----------------------
        try:
            async with transaction(self._sm) as session:
                _, created = await harness_runtime.begin(session, prepared, started.run_token)
        except harness_runtime.NotStarted as exc:
            return LaunchOutcome("not_started", str(exc)[:200])
        except harness_runtime.InvalidLaunch as exc:
            return LaunchOutcome("failed", str(exc)[:200])
        except Exception as exc:  # noqa: BLE001 — сбой commit: квитанция могла записаться, но runtime мы не вошли
            log.warning("запуск %s: begin_execution не подтверждён: %s", run_id, type(exc).__name__)
            with contextlib.suppress(Exception):
                await asyncio.shield(self._ack(run_id))  # если квитанция всё же есть — она закрывается; иначе сверит reap
            return LaunchOutcome("not_started", "begin_execution отклонён")
        if not created:
            # Квитанция уже записана другим вызовом этой же попытки: второго входа в runtime нет. Состояние не меняется
            # (запись `unknown` отозвала бы lease у законного исполнителя); осиротевшую квитанцию закроет сверка.
            return LaunchOutcome("started")
        live = _Live(run_id)
        self._live[started.run_id] = live
        entered = False
        beaten = False  # heartbeat уже переводил run в `running`: not_started записать нельзя
        try:
            await self._activate_resources(run_id)
            # Каталог ЗАДАЧИ, а не запуска: перевыдача после падения процесса должна продолжать ту же работу.
            # Внутри — каталог по номеру попытки, чтобы вход каждой попытки оставался отдельным.
            task_dir = self._runs_root / str(prepared.task_id)
            run_dir = task_dir / f"attempt-{prepared.binding.attempt_no}"
            work = run_dir / "work"
            resume = self._can_resume(run_dir)
            if not resume:
                # Вход попытки готовится заново; чужие чекпоинты этой же задачи относятся к другому входу.
                shutil.rmtree(work, ignore_errors=True)
                shutil.rmtree(run_dir / "session", ignore_errors=True)
            prior = None if resume else await self._waiting_checkpoint(prepared, task_dir)
            # Первый heartbeat — ПОСЛЕ копии: до него run остаётся `starting`, и доказанный отказ ещё можно записать как not_started.
            # Но копия большого входа неотменяема, а lease живёт 60 с: затянувшаяся копия продлевает lease и теряет not_started.
            # При resume вход НЕ копируется: работа прошлой попытки уже лежит в `work`, и копия вернула бы её к исходному.
            copying = asyncio.get_running_loop().run_in_executor(
                None, self._prepare_or_keep, prepared, work, resume, prior,
            )
            live.worker = copying
            try:
                while True:
                    done, _ = await asyncio.wait({copying}, timeout=self._copy_beat_after)
                    if done:
                        break
                    await self._heartbeat(started.run_token)
                    beaten = True
                copying.result()
            except BaseException:
                live.stop.set()
                if not copying.done():
                    await _settle_worker(copying, live.stop)
                raise
            finally:
                if copying.done() and not copying.cancelled():
                    live.worker = None
            resume = resume or prior is not None
            await self._heartbeat(started.run_token)
            auth = AuthContext(principal_id=run_id, principal_kind=PrincipalKind.run, task_id=prepared.task_id, run_id=run_id,
                               run_epoch=prepared.binding.run_epoch, capability_refs=tuple(prepared.bootstrap.capabilities))
            entered = True  # дальше поток может вызвать модель: «не запущен» уже не доказуем
            live.task = asyncio.create_task(self._run(started, prepared, live, auth, run_dir, resume))
            return LaunchOutcome("started")
        except BaseException as exc:
            if entered:
                raise
            # Ни файлов результата, ни вызовов модели не было: отсутствие runtime наблюдается нами самими.
            self._live.pop(started.run_id, None)
            live.exited = True
            # Убираем каталог этой попытки, но не задачи: там работа других попыток (и возможный чекпоинт).
            attempt_dir = self._runs_root / str(prepared.task_id) / f"attempt-{prepared.binding.attempt_no}"
            shutil.rmtree(attempt_dir, ignore_errors=True)
            with contextlib.suppress(OSError):
                attempt_dir.parent.rmdir()  # пустой каталог задачи не оставляем: «не запущен» не должен оставлять следов
            if beaten and not isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
                # run уже `running`: «не запущен» записать нельзя — честно завершаем задачу провалом (stale lease → no-op)
                code = exc.code.value if isinstance(exc, SwarmError) else type(exc).__name__
                with contextlib.suppress(Exception):
                    await self._fail(started, prepared, f"вход не подготовлен: {code}")
            await asyncio.shield(self._ack(run_id))
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
                raise
            code = exc.code.value if isinstance(exc, SwarmError) else type(exc).__name__
            return LaunchOutcome("failed" if beaten else "not_started", f"runtime не запущен: {code}")

    async def _waiting_checkpoint(self, prepared, task_dir: Path) -> Path | None:
        attempt = prepared.binding.attempt_no - 1
        if attempt < 1:
            return None
        async with transaction(self._sm) as session:
            previous = await session.scalar(select(AgentRun).where(
                AgentRun.task_id == prepared.task_id, AgentRun.attempt_no == attempt,
            ))
            task = await session.get(Task, prepared.task_id)
            receipt = None if previous is None else harness_bindings._read(previous)
        candidate = task_dir / f"attempt-{attempt}"
        checkpoint = candidate / "session" / HARNESS_SESSION_ID / "checkpoint.json"
        # Never copy an unrelated or unreconciled workspace to a new attempt.
        if receipt is None or receipt.state != "quiescent" or receipt.binding.server_id != prepared.binding.server_id:
            return None
        if receipt.binding.workspace_revision != prepared.binding.workspace_revision:
            return None
        if not checkpoint.is_file():
            if task is not None and task.wait_generation and previous.status == RunStatus.cancelled.value:
                raise ServerRuntimeError("waiting_checkpoint_unavailable")
            return None
        data = json.loads(checkpoint.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("stop_reason") == "waiting_children":
            if not self._can_resume(candidate) or data.get("role") != prepared.role:
                raise ServerRuntimeError("waiting_checkpoint_unavailable")
            return candidate
        return None

    def _prepare_or_keep(self, prepared, work: Path, resume: bool, prior: Path | None = None) -> None:
        """При resume рабочая папка прошлой попытки остаётся как есть; иначе вход копируется заново."""
        if resume:
            if not work.is_dir():
                raise ServerRuntimeError("resume_without_work")
            return
        if prior is not None:
            work.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            copy_tree(prior / "work", work)
            copy_tree(prior / "session", work.parent / "session")
            return
        self._prepare_dir(prepared, work)

    def _can_resume(self, run_dir: Path) -> bool:
        """Есть незавершённый чекпоинт и рабочая папка прошлой попытки — значит попытку можно продолжить.

        Проверка повторяет то, что сделает `harness.loop.resume_task`: нет файла, битый JSON или
        `finished` — продолжать нечем, и запуск должен идти с чистого входа, а не падать."""
        checkpoint = run_dir / "session" / HARNESS_SESSION_ID / "checkpoint.json"
        if not (run_dir / "work").is_dir() or not checkpoint.is_file():
            return False
        try:
            data = json.loads(checkpoint.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False  # битый чекпоинт: чистый вход честнее, чем падение на возобновлении
        if not isinstance(data, dict) or data.get("finished"):
            return False
        return isinstance(data.get("goal"), str) and bool(data["goal"].strip())

    def _prepare_dir(self, prepared, work: Path) -> None:
        """Изменяемая копия входа ЭТОГО запуска. Опубликованный вход read-only (`published_mode`): рабочая копия получает
        режимы из манифеста ревизии, иначе агент не мог бы писать, а сравнение результата видело бы «изменение» каждого файла."""
        work.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        copy_tree(self._store.published_path(prepared.revision_ref), work)
        for entry in prepared.manifest:
            os.chmod(work / entry.path, entry.mode, follow_symlinks=False)
        if tree_manifest(work) != tuple(prepared.manifest):
            raise ServerRuntimeError("input_copy_mismatch")  # опубликованный вход не совпал с манифестом ревизии

    async def _activate_resources(self, run_id: uuid.UUID) -> None:
        async with transaction(self._sm) as session:
            for lease in await resources.list_leases(session, run_id=str(run_id)):
                if lease.state.value == "reserved":
                    await resources.activate(session, lease.resource_lease_id, expected_revision=lease.revision,
                                             physical_ref=f"{PREFIX}{run_id}")

    async def _heartbeat(self, token: str) -> None:
        async with transaction(self._sm) as session:
            await leases.heartbeat(session, token)

    # ---- выполнение -------------------------------------------------------------------------------------------------

    async def _run(
        self, started: StartedTaskRun, prepared, live: _Live, auth: AuthContext, run_dir: Path, resume: bool = False,
    ) -> None:
        beat = asyncio.create_task(self._beating(started.run_token, live))
        report = None
        try:
            chat = self._chat_bridge(prepared, started.run_token, auth, live, asyncio.get_running_loop())
            loop = asyncio.get_running_loop()
            bridge_args = dict(task_id=prepared.task_id, run_id=prepared.run_id, run_token=started.run_token)
            steer = harness_control.SteerBridge(self._sm, loop, **bridge_args)
            events = harness_control.EventBridge(self._sm, loop, **bridge_args)
            caps = tuple(getattr(getattr(prepared, "bootstrap", None), "capabilities", ()) or ()) if auth is None else auth.capability_refs
            # Единственный путь порождения: корень получает мост к серверным задачам (`tasks.spawn_child`).
            # обе стороны сходятся: bootstrap (master) И выдача прав в AuthContext (L10) должны дать children.spawn.
            children = (harness_children.ChildBridge(self._sm, loop, **bridge_args)
                        if spawn_capable(prepared) and "children.spawn" in caps else None)
            session_id = HARNESS_SESSION_ID

            def _confirm_denied(label: str, reason: str) -> bool:
                # Серверный запуск выполняется без интерактивного UI в режиме `ultra`:
                # срабатывания `guard_reason` и явные запросы подтверждения отклоняются fail-closed.
                events.emit(None, "approval_denied", f"{label}: {reason}", source="server")
                return False

            try:
                live.worker = loop.run_in_executor(None, partial(
                    run_server_task, goal=prepared.goal, role=prepared.role, workdir=run_dir / "work",
                    session_dir=run_dir / "session", session_id=session_id, chat=chat, bounded_chat=chat,
                    resume=resume, children=children, allow_write="files.write" in caps,
                    approval_mode="ultra", confirm=_confirm_denied,
                    should_stop=lambda: live.stop.is_set() or self._closing(),
                    max_steps=(getattr(prepared.limits, "steps", None)
                               if getattr(prepared.limits, "steps", None) is not None else self._max_steps),
                    max_minutes=self._max_minutes, max_seconds=prepared.limits.seconds,
                    max_cycles=prepared.limits.cycles, steer=steer, observer=events.emit,
                    ))
                report = await _settle_worker(live.worker, live.stop)
            except ServerRuntimeError as exc:
                log.error("запуск %s: runtime отклонён: %s", prepared.run_id, exc)
            finally:
                # Поток вышел: дописать события, которые не дошли по ходу (сбой сети/БД); дедупликация по (run, runtime, seq).
                with contextlib.suppress(Exception):
                    await asyncio.shield(harness_control.sync_session_log(
                        self._sm, prepared.run_id, run_dir / "session" / session_id / "session.jsonl"))
            if report is not None and report.stop_reason == "waiting_children":
                # `tasks.wait_for_children` уже перевёл задачу в waiting и отозвал этот запуск. Публиковать нечего и
                # завершать задачу нельзя: родителя продолжит новая попытка, когда итоги детей станут терминальными.
                log.info("запуск %s: ожидание детей, запуск отозван сервером", prepared.run_id)
            elif report is not None and report.stop_reason != "stopped" and not live.stop.is_set():
                await self._publish(started, prepared, report, run_dir)
            elif report is None:
                await self._fail(started, prepared, "ошибка runtime")
        except asyncio.CancelledError:
            live.stop.set()
            raise
        except Exception as exc:  # noqa: BLE001 — сбой публикации: честный провал, а не молчаливая потеря
            if self._closing():
                return
            log.error("запуск %s: сбой завершения: %s", prepared.run_id, type(exc).__name__)
            with contextlib.suppress(Exception):
                await self._fail(started, prepared, "ошибка публикации результата")
        finally:
            beat.cancel()
            try:
                await asyncio.gather(beat, return_exceptions=True)
            finally:
                # Even cancellation during heartbeat cleanup cannot erase the
                # observed executor exit. Reap can retry an interrupted ACK.
                live.exited = live.worker is None or (live.worker.done() and not live.worker.cancelled())
                if live.exited:
                    try:
                        with contextlib.suppress(Exception):  # исход берётся из Task только после физического выхода
                            await asyncio.shield(harness_control.finish_projected_session(self._sm, prepared.run_id))
                    finally:
                        with contextlib.suppress(Exception):
                            await asyncio.shield(self._ack(prepared.run_id))

    async def _beating(self, token: str, live: _Live) -> None:
        failures = 0
        while not live.stop.is_set():
            await asyncio.sleep(self._beat)
            try:
                await self._heartbeat(token)
                failures = 0
            except SwarmError as exc:
                if exc.code in _STOP_CODES:
                    live.stop.set()  # lease потерян/отозван/СТОП: runtime прекращает работу
                    return
                failures += 1
            except Exception:  # noqa: BLE001
                failures += 1
            if failures >= 3:
                live.stop.set()
                return

    def _chat_bridge(self, prepared, token: str, auth: AuthContext, live: _Live, loop: asyncio.AbstractEventLoop):
        counter = itertools.count(1)

        async def request(messages: list[dict[str, str]], n: int, remaining: float | None) -> ServerChatReply:
            deadline = asyncio.timeout(remaining)
            try:
                async with deadline:
                    return await self._call_model(prepared, token, auth, messages, n)
            except TimeoutError:
                if deadline.expired():
                    raise ModelDeadline("gateway model request timed out") from None
                raise

        def chat(messages: list[dict[str, str]], remaining: float | None = None) -> ServerChatReply:
            if live.stop.is_set():
                raise ServerModelRefused("stopped")
            n = next(counter)
            future = asyncio.run_coroutine_threadsafe(request(messages, n, remaining), loop)
            while True:
                concurrent.futures.wait([future], timeout=0.25)
                if future.done():
                    break
                if live.stop.is_set():
                    future.cancel()  # шлюз закрывает вызов как unknown с удержанием границы
                    raise ServerModelRefused("stopped")
            try:
                return future.result()
            except SwarmError as exc:
                raise ServerModelRefused(exc.code.value) from None

        return chat

    async def _call_model(self, prepared, token: str, auth: AuthContext, messages, n: int) -> ServerChatReply:
        async with transaction(self._sm) as session:
            await harness_runtime.owner_budget_gate(session, prepared.owner_id)
        model = prepared.model_override or await self._resolver.resolve(prepared.role, prepared.important)
        live = self._live.get(str(prepared.run_id))
        if live is not None and not live.model_profile:
            live.model_profile = model
        # A20: native provider generation defaults; neither token wire field is sent.
        body = json.dumps({"model": model, "messages": messages}, ensure_ascii=False).encode()
        result = await self._gateway.chat(
            auth=auth, run_token=token, raw_body=body, idempotency_key=uuid.uuid5(prepared.run_id, f"model:{n}"),
            correlation_id=str(uuid.uuid5(prepared.run_id, f"corr:{n}")))
        if not isinstance(result, JsonResult):
            raise SwarmError(ErrorCode.dependency_unavailable)
        data = json.loads(result.body)
        content = data["choices"][0]["message"]["content"]
        usage = gateway_chat.parse_usage(result.body)
        # Токены — лишь телеметрия цикла; деньги уже записаны шлюзом. Нет usage → None (неизвестно), не 0.
        return ServerChatReply(content if isinstance(content, str) else "", usage.tokens_in, usage.tokens_out)

    # ---- итог -------------------------------------------------------------------------------------------------------

    async def _publish(self, started: StartedTaskRun, prepared, report, run_dir: Path) -> None:
        outcome, reason = _terminal_outcome(report)
        limitations = [item.strip() for item in (report.limitations or "").split(";") if item.strip()][:20]
        if report.unknown_usage_calls:
            limitations.append(f"unknown_usage_calls={report.unknown_usage_calls}")
        limitations.append("jev_not_used_in_server_runtime")
        evidence = {
            "stop_reason": report.stop_reason, "steps": report.steps, "model_calls": report.model_calls,
            "unknown_usage_calls": report.unknown_usage_calls, "adapter": self._version,
        }
        async with transaction(self._sm) as session:  # отозванный/остановленный запуск ничего не публикует
            if not await leases.is_run_active(session, started.run_token):
                raise SwarmError(ErrorCode.stale_run)
            # Завершённые дети корня: их файлы входят в результат родителя только через явное слияние.
            parts = await harness_children.result_parts(session, prepared.task_id) if spawn_capable(prepared) else ()
        out_dir = self._store.root / harness_results.remote_path(prepared.owner_id, prepared.node_id, prepared.run_id)
        live = self._live.get(str(prepared.run_id))
        stop = live.stop if live is not None else threading.Event()
        producing = asyncio.get_running_loop().run_in_executor(None, partial(
            produce_parent_result, store_root=self._store.root, prepared=prepared, run_dir=run_dir, parts=parts))
        if live is not None:
            live.worker = producing
        try:
            files, deleted, merge_evidence = await _settle_worker(producing, stop)
            if merge_evidence is not None:
                evidence["merge"] = merge_evidence
            async with transaction(self._sm) as session:
                revision = (await tasks.get_task_snapshot(session, prepared.task_id)).revision
                settled_usd = await session.scalar(
                    select(func.sum(UsageSettlement.effective_cost_usd))
                    .join(UsageEventRow, UsageSettlement.attempt_id == UsageEventRow.attempt_id)
                    .where(UsageEventRow.run_id == prepared.run_id, UsageEventRow.entry_kind == "attempt_final")
                )
                usd_val = float(settled_usd) if settled_usd is not None else None
                tokens_in = int(getattr(report, "tokens_in", 0) or 0)
                tokens_out = int(getattr(report, "tokens_out", 0) or 0)
                unknown_usage = bool(getattr(report, "unknown_usage_calls", 0) > 0)
                elapsed_s = float(getattr(report, "elapsed_s", 0.0) or 0.0)
                model_profile = (live.model_profile if live is not None else None) or getattr(report, "model_profile", None)
                await harness_results.record_result(
                    session, owner_id=prepared.owner_id, node_id=prepared.node_id, task_id=prepared.task_id,
                    run_id=prepared.run_id, input_revision=prepared.revision_ref, input_digest=prepared.input_digest,
                    files=files, deleted=deleted, evidence=evidence,
                    tokens_in=tokens_in, tokens_out=tokens_out, unknown_usage=unknown_usage,
                    usd=usd_val, elapsed_s=elapsed_s, model_profile=model_profile)
                await tasks.finish_task(
                    session, prepared.task_id, run_id=prepared.run_id, run_token=started.run_token, expected_revision=revision,
                    outcome=outcome, summary=_published_summary(report.summary), reason=reason,
                    limitations=limitations, artifact_ids=[])
        except BaseException:
            # Строки результата нет (транзакция откатилась): байты без записи не остаются и не выглядят опубликованными.
            cleanup = asyncio.get_running_loop().run_in_executor(None, cleanup_published_result, out_dir)
            if live is not None:
                live.worker = cleanup
            await _settle_worker(cleanup, stop)
            raise

    async def _fail(self, started: StartedTaskRun, prepared, reason: str) -> None:
        async with transaction(self._sm) as session:
            revision = (await tasks.get_task_snapshot(session, prepared.task_id)).revision
            await tasks.finish_task(
                session, prepared.task_id, run_id=prepared.run_id, run_token=started.run_token, expected_revision=revision,
                outcome="failed", summary="Запуск harness не завершён.", reason=reason, limitations=[], artifact_ids=[])

    async def _ack(self, run_id: uuid.UUID) -> bool:
        async with transaction(self._sm) as session:
            return await harness_runtime.acknowledge_absent(session, run_id)

    # ---- остановка, освобождение, сверка ----------------------------------------------------------------------------

    async def _join(self, run_id: str) -> None:
        """Дождаться хвоста `_run` (подтверждение отсутствия runtime) у уже остановленного запуска."""
        live = self._live.get(run_id)
        if live is not None and live.task is not None:
            await asyncio.wait({live.task}, timeout=STOP_WAIT)

    async def _stop_and_wait(self, run_id: str, wait_seconds: float = STOP_WAIT) -> bool:
        live = self._live.get(run_id)
        if live is None:
            return True
        live.stop.set()
        if live.exited:
            return True
        if live.task is None:
            return False  # launch/preparation has not yet established absence
        await asyncio.wait({live.task}, timeout=wait_seconds)
        return live.exited

    async def reap(self) -> dict[str, list[str]]:
        report: dict[str, list[str]] = {"stopped": [], "released": [], "finished": []}
        async with transaction(self._sm) as session:
            # Только запуски этого actuator: с привязкой harness или с живым потоком. Остальные `stopping` (внутрипроцессные,
            # песочница) подтверждают их собственные части CompositeActuator после физической остановки.
            live_ids = [uuid.UUID(k) for k in self._live]
            mine = AgentRun.adapter.has_key(harness_bindings.NAMESPACE)
            if live_ids:
                mine = mine | AgentRun.run_id.in_(live_ids)
            stopping = [str(r) for r in await session.scalars(
                select(AgentRun.run_id).where(AgentRun.status == RunStatus.stopping.value,
                                              AgentRun.finished_at.is_(None), mine))]
        for run_id in stopping:
            # Сначала поток останавливается и дожидается; пока он работает, остановка не подтверждается, квитанция остаётся
            # открытой, а новый bind задачи невозможен. Подтверждение — с expected_revision, как у песочницы (задача ещё
            # может держать этот run активным).
            if run_id in self._live and not await self._stop_and_wait(run_id):
                continue
            if run_id in self._live:
                await self._join(run_id)
            try:
                async with transaction(self._sm) as session:
                    run = await session.get(AgentRun, uuid.UUID(run_id), populate_existing=True)
                    expected = None
                    if run is not None:
                        task = await session.get(Task, run.task_id, populate_existing=True)
                        if task is not None and task.active_run_id == run.run_id:
                            expected = int_to_rev(task.revision)
                    await leases.confirm_run_stopped(session, run_id, expected_revision=expected)
                report["stopped"].append(run_id)
            except SwarmError:
                continue
        for key in [k for k, v in self._live.items() if v.exited and v.task is not None and v.task.done()]:
            self._live.pop(key, None)
        # Завершённые запуски с открытой квитанцией: свой — подтверждён в `_run`; чужой/прежнего процесса — после двух lease.
        async with transaction(self._sm) as session:
            now = await db_now(session)
            for run_id in await harness_runtime.unreconciled_ended_runs(session):
                if str(run_id) in self._live:
                    continue
                run = await session.get(AgentRun, run_id)
                if run is not None and run.finished_at is not None and now - run.finished_at < FOREIGN_GRACE:
                    continue
                if await harness_runtime.acknowledge_absent(session, run_id):
                    report["finished"].append(str(run_id))
        return report

    async def pending_stop(self) -> set[str]:
        """Запуски, чей поток ЕЩЁ работает, хотя run уже не активен (отзыв/СТОП/итог): подтверждать остановку и освобождение
        для них нельзя. Общий `InProcessActuator.reap` подтверждает любой `stopping`-запуск, поэтому CompositeActuator
        пропускает его проход, пока этот набор не пуст (fail closed, повтор в следующем тике)."""
        keys = [k for k, v in self._live.items() if not v.exited]
        if not keys:
            return set()
        async with transaction(self._sm) as session:
            rows = await session.execute(select(AgentRun.run_id, AgentRun.status).where(
                AgentRun.run_id.in_([uuid.UUID(k) for k in keys])))
            return {str(r) for r, status in rows if status not in (RunStatus.starting.value, RunStatus.running.value)}

    async def renew(self) -> int:
        renewed = 0
        for key, live in list(self._live.items()):
            if live.task is None or live.task.done():
                continue
            with contextlib.suppress(SwarmError):
                async with transaction(self._sm) as session:
                    for lease in await resources.list_leases(session, run_id=key):
                        if lease.state.value == "active":
                            await resources.renew(session, lease.resource_lease_id)
                            renewed += 1
        return renewed

    def live_run_ids(self) -> list[str]:
        alive = {k for k, v in self._live.items() if not v.exited}
        return sorted(alive | self._launching)

    async def shutdown(self) -> None:
        for key in list(self._live):
            await self._stop_and_wait(key, wait_seconds=10.0)

    async def list_containers(self) -> list[ContainerInfo]:
        return [ContainerInfo(f"{PREFIX}{key}", key) for key in self.live_run_ids() if key in self._live]

    async def kill(self, physical_ref: str) -> bool:
        return await self._stop_and_wait(physical_ref.removeprefix(PREFIX))


__all__ = ["HarnessActuator", "PREFIX"]
