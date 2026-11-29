"""Порт агента «в процессе»: цикл (`loop.py`) вызывает те же сервисы, что и HTTP-маршруты, с run-токеном запуска.

Доверенный адаптер `loop` живёт на стороне сервера (не в песочнице): токен run лежит только у него. Чекпоинты и результаты
пишутся в хранилище артефактов (C17) от имени доверенного производителя. Права проверяет сервер на каждом вызове."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.agents.loop import Observation, RunStopped, ToolRefused, ToolUnknown
from swarmdeck.agents.repo_map import RepoMapCache
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task, TaskWait, TaskWaitChild
from swarmdeck.gateway.chat import with_request_nonce
from swarmdeck.services import aci_contract as aci
from swarmdeck.services import artifacts, feeds, findings, leases, patch_text, tasks
from swarmdeck.services.browser import BrowserService
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.services.tools import ToolService
from swarmdeck.wire.c13_browser import BrowserMode, Locator, SessionOpen, SessionOperation
from swarmdeck.wire.c17_artifacts import ArtifactClassification
from swarmdeck.wire.errors import ErrorCode, SwarmError

ChatFn = Callable[[list[dict[str, str]]], Awaitable[str]]
CHAT_RETRIES = 3
MAX_RETRY_WAIT = 30.0
# Только отзыв/приостановка самого run; `not_found` у модели/инструмента —
# это ошибка/отказ, а не разрешение молча потерять работающий запуск.
_STOP_CODES = {ErrorCode.stale_run, ErrorCode.system_paused, ErrorCode.authority_unavailable}
_REFUSED_CODES = {
    ErrorCode.forbidden, ErrorCode.validation_error, ErrorCode.payload_too_large, ErrorCode.unsupported_feature,
    ErrorCode.budget_unknown, ErrorCode.budget_exceeded,
}


class ServicePort:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        task_id: uuid.UUID,
        run_id: uuid.UUID,
        run_token: str,
        owner_id: uuid.UUID,
        capabilities: tuple[str, ...],
        chat_fn: ChatFn,
        storage: artifacts.ArtifactStorage,
        producer_id: uuid.UUID,
        tools: ToolService | None = None,
        browser: BrowserService | None = None,
        readiness: Callable[[str, str], Awaitable[str | None]] | None = None,
        credential_keys: Any = None,
        credential_hmac_key: bytes | None = None,
        credential_hmac_version: int = 1,
    ) -> None:
        self._sm, self._task, self._run, self._token, self._owner = sessionmaker, task_id, run_id, run_token, owner_id
        self._chat, self._storage, self._producer, self._tools, self._browser = chat_fn, storage, producer_id, tools, browser
        self._capabilities = frozenset(capabilities)
        self._readiness = readiness  # JEV: готов ли итог подзадачи по её цели (менеджер видит вердикт до чтения текста)
        self._browser_session_id: uuid.UUID | None = None
        self._credential_keys = credential_keys  # ключи шифрования хранилища: None — сохранение ключей недоступно
        self._credential_hmac_key = credential_hmac_key
        self._credential_hmac_version = credential_hmac_version
        self._browser_revision: str | None = None
        self._browser_page_ref: str | None = None
        self._auth = AuthContext(
            principal_id=run_id, principal_kind=PrincipalKind.run, task_id=task_id, run_id=run_id, capability_refs=capabilities
        )
        self._calls = 0
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self._search_counts: dict[tuple[str, str], int] = {}
        self._background: dict[int, asyncio.Future] = {}
        self._repo_maps = RepoMapCache()

    def _command_id(self, kind: str) -> uuid.UUID:
        self._calls += 1
        return uuid.uuid5(self._run, f"{kind}:{self._calls}")

    async def _revision(self, session: AsyncSession) -> str:
        return (await tasks.get_task_snapshot(session, self._task)).revision

    @staticmethod
    def _stop_or(exc: SwarmError) -> Exception:
        return RunStopped() if exc.code in _STOP_CODES else exc

    async def heartbeat(self) -> None:
        try:
            async with transaction(self._sm) as session:
                await leases.heartbeat(session, self._token)
        except SwarmError as exc:
            raise self._stop_or(exc) from exc

    async def check_active(self) -> None:
        """Дешёвая проверка отзыва (без записи): вызывается раз в секунду, пока идёт вызов модели или инструмента."""
        async with transaction(self._sm) as session:
            if not await leases.is_run_active(session, self._token):
                raise RunStopped

    async def chat(self, messages: list[dict[str, str]]) -> str:
        """Вызов модели. Лимит запросов (429) — не провал задачи: ждём `Retry-After` (не дольше 30 с) и пробуем снова, до трёх раз.
        Исчерпанная квота (`quota_exhausted`) — не лимит частоты: до reset_at не ретраится ни разу, ожидание сброса
        и переход на другой провайдер — решение шлюза/оркестратора, а не слепой повтор здесь.
        Прочие отказы не повторяются здесь: платный повтор после неясного отказа недопустим, а шлюз сам переходит между
        бесплатными источниками."""
        for attempt in range(CHAT_RETRIES + 1):
            try:
                return await self._chat(messages)
            except SwarmError as exc:
                quota = exc.code is ErrorCode.rate_limited and any(
                    fe.code == "quota_exhausted" for fe in exc.field_errors
                )
                if quota or exc.code is not ErrorCode.rate_limited or attempt == CHAT_RETRIES:
                    raise self._stop_or(exc) from exc
                await self.heartbeat()  # ожидание не должно пережить lease запуска (60 с)
                await self._sleep(min((exc.retry_after_ms or 2000) / 1000, MAX_RETRY_WAIT))
                await self.heartbeat()
        raise AssertionError("unreachable")

    async def _tool(self, call: Awaitable) -> Observation:
        try:
            result = await call
        except SwarmError as exc:
            if exc.code is ErrorCode.operation_unknown:
                raise ToolUnknown(exc.operation_id) from exc
            if exc.code in _STOP_CODES:
                raise RunStopped from exc
            if exc.code in _REFUSED_CODES:
                raise ToolRefused(exc.code.value, exc.message) from exc
            raise ToolRefused(exc.code.value, "Инструмент временно недоступен.") from exc
        items = result.items
        if items and "text" in items[0]:
            text = items[0]["text"]
        else:
            text = "\n".join(f"- {i.get('title', '')} {i['url']} {i.get('snippet', '')}".strip() for i in items) or "нет результатов"
        final_url = items[0].get("url") if items and isinstance(items[0].get("url"), str) and "text" in items[0] else None
        return Observation(text, tuple(result.artifact_ids), tuple(result.limitations), result.operation_id, tuple(result.evidence_ids), final_url)

    async def telegram_action(self, kind: str, payload: dict[str, Any]) -> Observation:
        from pydantic import ValidationError

        from swarmdeck.core.models.telegram import TelegramAssignment, TelegramRegistry
        from swarmdeck.services import telegram as tg
        from swarmdeck.wire import telegram as dto
        try:
            async with transaction(self._sm) as session:
                await tg.control(session, dispatch=True)
                if kind == "telegram_status":
                    assignments = list(await session.scalars(select(TelegramAssignment).where(TelegramAssignment.owner_id == self._owner, TelegramAssignment.task_id == self._task, TelegramAssignment.revoked.is_(False))))
                    result = [tg.serialize(a) for a in assignments]
                    ids = {a.bot_id for a in assignments} | {uuid.UUID(t) for a in assignments for t in a.targets}
                    registry = list(await session.scalars(select(TelegramRegistry).where(TelegramRegistry.id.in_(ids)))) if ids else []
                    return Observation(json.dumps({"assignments": result, "registry": [{"id": str(r.id), "label": r.label, "kind": r.kind} for r in registry]}, ensure_ascii=False))
                if payload.get("task_id") not in (None, str(self._task)):
                    raise SwarmError(ErrorCode.forbidden)
                data = {**payload, "task_id": self._task}
                if kind == "telegram_draft":
                    request = dto.DraftInput.model_validate(data)
                    await tg.authorize_task(session, self._owner, self._task, request.bot_id, request.target_id, "draft", run_id=self._run)
                    row = await tg.create_draft(session, self._owner, request)
                elif kind == "telegram_media":
                    request = dto.MediaInput.model_validate(data)
                    await tg.authorize_task(session, self._owner, self._task, request.bot_id, request.target_id, "media", run_id=self._run)
                    row = await tg.add_media_job(session, self._owner, request)
                elif kind == "telegram_chat_context":
                    request = dto.ChatInput.model_validate(data)
                    result = await tg.chat_context(session, self._owner, request)
                    return Observation(json.dumps(result, ensure_ascii=False))
                elif kind == "telegram_sources":
                    bot_id, target_id = uuid.UUID(payload["bot_id"]), uuid.UUID(payload["target_id"])
                    await tg.authorize_task(session, self._owner, self._task, bot_id, target_id, "read", run_id=self._run)
                    result = await tg.analytics(session, self._owner, target_id)
                    return Observation(json.dumps(result, ensure_ascii=False))
                else:
                    raise SwarmError(ErrorCode.unsupported_feature)
                return Observation(json.dumps(tg.serialize(row), ensure_ascii=False))
        except (ValidationError, ValueError, KeyError):
            raise ToolRefused("validation_error", "Некорректный Telegram payload.") from None
        except SwarmError as exc:
            if exc.code in _STOP_CODES:
                raise RunStopped() from None
            raise ToolRefused(exc.code.value, "Telegram действие недоступно для этого назначения.") from None

    async def fetch(self, url: str, max_chars: int) -> Observation:
        if self._tools is None:
            raise ToolRefused("dependency_unavailable", "Инструменты не подключены.")
        return await self._tool(self._tools.fetch(
            auth=self._auth, run_token=self._token, command_id=self._command_id("fetch"), url=url, max_chars=max_chars,
        ))

    # ---- файлы и shell внутри рабочего каталога агента --------------------------------------------------
    # Модель работает в своём каталоге (workspace запуска): порт разрешает путь и отвергает выход за него,
    # включая симлинки. Это не песочница ОС — граница уровня инструмента, как у делегирования в Hermes.

    @staticmethod
    def _workspace_path(root: str, path: str, *, action_kind: str = "read") -> Path:
        base = Path(root).resolve()
        if not base.is_dir():
            raise ToolRefused("workspace_missing", "Рабочий каталог запуска недоступен.")
        from dontdo.guards.base import GuardViolation
        from swarmdeck.services.path_policy import check_path

        try:
            return check_path(base, path, action_kind=action_kind)
        except GuardViolation as exc:
            raise ToolRefused(exc.code, str(exc)) from None

    async def read_file(
        self, path: str, max_chars: int, *, root: str, offset: int = 0,
        max_result_size_chars: int = 0, execution_timeout: float = 0.0,
    ) -> Observation:
        """ACI: сначала проба (размер, строки, base64, magic bytes), затем только страница текста.

        Бинарь по magic bytes в контекст не попадает; UTF-16/32 перекодируется;
        `next_offset` передаёт агента к следующей странице большого файла.
        """
        target = self._workspace_path(root, path)
        if not target.is_file():
            raise ToolRefused("not_found", f"Файл не найден: {path}")
        limits = aci.effective_limits(
            "read_file", max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout
        )

        def work() -> dict[str, Any]:
            size = target.stat().st_size
            cutoff = min(max_chars, limits.max_result_size_chars)
            with target.open("rb") as handle:
                sample = handle.read(aci.READ_SAMPLE_BYTES)
                report = aci.probe_bytes(sample)
                handle.seek(0)
                lines = 0
                tail_newline = False
                while chunk := handle.read(64 * 1024):
                    lines += chunk.count(b"\n")
                    tail_newline = chunk.endswith(b"\n")
                report["size"] = size
                report["lines"] = lines + (0 if tail_newline or size == 0 else 1)
                handle.seek(min(offset, size))
                window = handle.read(min(max(8 * cutoff, 1024), size))
            report["binary"] = report["binary"] or (report["encoding"] == "utf-8" and b"\x00" in window)
            report["path"] = path
            report["offset"] = offset
            report["page_bytes"] = len(window)
            next_offset = offset + len(window)
            report["next_offset"] = next_offset if next_offset < size else None
            if report["binary"]:
                report["text"] = None
                report["note"] = "бинарь по magic bytes/NUL не инлайнится: только проба"
                return report
            page = aci.decode_bytes(window, report["encoding"]).lstrip("\ufeff")
            report["text"] = page[:cutoff]
            report["page_chars"] = len(report["text"])
            report["page_truncated"] = len(page) > cutoff
            return report

        try:
            report = await asyncio.wait_for(asyncio.to_thread(work), timeout=limits.execution_timeout)
        except TimeoutError:
            raise ToolRefused("execution_timeout", f"read_file: проба/страница не уложилась в {limits.execution_timeout:g} с") from None
        except OSError as exc:
            raise ToolRefused("unreadable", f"Файл не читается: {exc.strerror}") from None
        return Observation(aci.clip_result(json.dumps(report, ensure_ascii=False), limits, label="ACI read_file"))

    async def write_file(self, path: str, content: str, *, root: str) -> Observation:
        target = self._workspace_path(root, path, action_kind="write")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise ToolRefused("unwritable", f"Запись не удалась: {exc.strerror}") from None
        return Observation(f"записано: {path} ({len(content)} символов)")

    async def edit_file(self, path: str, old: str, new: str, *, root: str) -> Observation:
        target = self._workspace_path(root, path, action_kind="write")
        if not target.is_file():
            raise ToolRefused("not_found", f"Файл не найден: {path}")
        try:
            text = target.read_text(encoding="utf-8")
        except OSError as exc:
            raise ToolRefused("unreadable", f"Файл не читается: {exc.strerror}") from None
        if old not in text:
            raise ToolRefused("no_match", "Фрагмент `old` не найден: файл не изменён.")
        if text.count(old) > 1:
            raise ToolRefused("ambiguous_match", "Фрагмент `old` встречается больше одного раза: уточни замену.")
        target.write_text(text.replace(old, new, 1), encoding="utf-8")
        return Observation(f"заменено в {path}: 1 вхождение")

    async def code(
        self, code: str, *, root: str, max_result_size_chars: int = 0,
        execution_timeout: float = 0.0, memory_mb: int = 0,
    ) -> Observation:
        """Code-as-action: один блок в рабочем каталоге, время/память/сеть ограничены рантаймом."""
        from swarmdeck.runtime.code_action import CodeLimits, execute_code

        base = await asyncio.to_thread(Path(root).resolve)
        if not await asyncio.to_thread(base.is_dir):
            raise ToolRefused("workspace_missing", "Рабочий каталог запуска недоступен.")
        limits = aci.effective_limits(
            "code", max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout
        )
        try:
            result = await asyncio.to_thread(execute_code, code, root=str(base), limits=CodeLimits(
                timeout_sec=limits.execution_timeout,
                memory_mb=memory_mb if memory_mb > 0 else CodeLimits().memory_mb,
                result_chars=limits.max_result_size_chars,
            ))
        except ValueError as exc:
            raise ToolRefused("invalid_code", str(exc)) from None
        except OSError as exc:
            raise ToolRefused("code_launch_failed", f"Блок не запущен: {type(exc).__name__}") from None
        return Observation(result.observation())

    async def repo_map(
        self, query: str, path_prefix: str, max_chars: int, *, root: str,
        max_result_size_chars: int = 0, execution_timeout: float = 0.0,
    ) -> Observation:
        """Карта дерева по mtime-кэшу: компактный список символов или поиск по имени."""
        base = await asyncio.to_thread(Path(root).resolve)
        if not await asyncio.to_thread(base.is_dir):
            raise ToolRefused("workspace_missing", "Рабочий каталог запуска недоступен.")
        limits = aci.effective_limits(
            "repo_map", max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout
        )
        try:
            mapping = await asyncio.wait_for(asyncio.to_thread(self._repo_maps.get, str(base)), timeout=limits.execution_timeout)
        except TimeoutError:
            raise ToolRefused("execution_timeout", "repo_map: разбор дерева не уложился в лимит") from None
        except (ValueError, OSError) as exc:
            raise ToolRefused("repo_map_failed", f"Карта недоступна: {exc}") from None
        text = mapping.render(max_chars=min(max_chars, limits.max_result_size_chars), query=query, path_prefix=path_prefix)
        return Observation(aci.clip_result(text, limits, label="ACI repo_map"))

    async def bash(
        self, command: str, timeout_sec: int, *, root: str,
        max_result_size_chars: int = 0, execution_timeout: float = 0.0,
    ) -> Observation:
        """ACI: передний план ждёт коротко, дальше команда живёт в фоне с log/pid/exit-файлами.

        Жёсткий таймаут (`timeout -k`) убивает процесс и записывает код 124 в
        exit-файл; агент получает наблюдение с путями файлов, а не тишину.
        """
        base = await asyncio.to_thread(Path(root).resolve)
        if not await asyncio.to_thread(base.is_dir):
            raise ToolRefused("workspace_missing", "Рабочий каталог запуска недоступен.")
        limits = aci.effective_limits(
            "bash", max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout
        )
        hard = min(float(timeout_sec), limits.execution_timeout, aci.ACI_MAX_TIMEOUT_SEC)
        foreground = min(aci.BASH_FOREGROUND_SEC, hard)
        run_dir = base / ".aci-bash"

        def prepare() -> None:
            run_dir.mkdir(parents=True, exist_ok=True)

        await asyncio.to_thread(prepare)
        job = uuid.uuid4().hex[:12]
        log_path, pid_path, exit_path = (run_dir / f"{job}.{ext}" for ext in ("log", "pid", "exit"))
        quoted_exit = shlex.quote(str(exit_path))
        bwrap_exe = shutil.which("bwrap")
        if bwrap_exe:
            inner = (
                f"{shlex.quote(bwrap_exe)} --ro-bind / / --tmpfs /home --tmpfs /root --tmpfs /tmp "
                f"--bind {shlex.quote(str(base))} {shlex.quote(str(base))} --chdir {shlex.quote(str(base))} "
                "--unshare-net --die-with-parent --new-session --clearenv "
                f"--setenv HOME {shlex.quote(str(base))} --setenv PATH /usr/local/bin:/usr/bin:/bin "
                "--setenv LANG C.UTF-8 -- sh -c " + shlex.quote(command)
            )
        else:
            srun_exe = shutil.which("systemd-run")
            if not srun_exe:
                raise ToolRefused("sandbox_unavailable", "Песочница (bwrap/systemd-run) недоступна.")
            inner = (
                f"{shlex.quote(srun_exe)} --scope --quiet --property=PrivateNetwork=yes "
                "--property=ProtectHome=tmpfs --property=ProtectSystem=strict "
                f"--property=ReadWritePaths={shlex.quote(str(base))} --property=PrivateTmp=yes "
                "--property=NoNewPrivileges=yes sh -c " + shlex.quote(command)
            )
        wrapper = (
            "{ timeout -k 2 " + f"{hard:.2f}" + " " + inner
            + "; printf '%s' \"$?\" > " + quoted_exit + "; } > " + shlex.quote(str(log_path)) + " 2>&1"
        )
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ", "HOME")}
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        proc = await asyncio.create_subprocess_shell(
            wrapper, cwd=str(base), env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        pid_path.write_text(str(proc.pid), encoding="ascii")
        self._background[proc.pid] = asyncio.ensure_future(proc.wait())

        loop = asyncio.get_running_loop()
        deadline = loop.time() + foreground
        while not exit_path.exists() and loop.time() < deadline:  # noqa: ASYNC110 — опрос exit-файла внешнего процесса
            await asyncio.sleep(0.05)

        def read_report() -> dict[str, Any]:
            log = log_path.read_bytes() if log_path.exists() else b""
            text = log.decode("utf-8", "replace")
            budget = max(512, limits.max_result_size_chars // 3)
            files = {
                "log": str(log_path.relative_to(base)), "pid": str(pid_path.relative_to(base)),
                "exit": str(exit_path.relative_to(base)),
            }
            if exit_path.exists():
                try:
                    code = int(exit_path.read_text(encoding="ascii").strip())
                except (OSError, ValueError):
                    code = -1
                return {"status": "done", "exit": code, "pid": proc.pid, "files": files, "log": text[-budget:]}
            return {
                "status": "background", "exit": aci.TIMEOUT_EXIT_CODE, "pid": proc.pid,
                "foreground_timeout": foreground, "hard_timeout": hard, "files": files,
                "note": "передний таймаут: команда продолжается в фоне; читай exit-файл или вызови bash_poll",
                "log": text[-budget:],
            }

        report = await asyncio.to_thread(read_report)
        if report["status"] == "background" and proc.returncode not in (None, 0):
            report.update(status="launch_failed", exit=proc.returncode, note="оболочка не запустила команду")
        elif report["status"] == "done" and report["exit"] == -1 and proc.returncode not in (None, 0):
            report.update(status="launch_failed", exit=proc.returncode)
        return Observation(aci.clip_result(json.dumps(report, ensure_ascii=False), limits, label="ACI bash"))

    async def bash_poll(self, job: str, *, root: str) -> Observation:
        """Наблюдение за фоновым bash по id (exit-файл) или пути exit-файла: код 124 означает жёсткий таймаут."""

        def work() -> dict[str, Any]:
            base = Path(root).resolve()
            run_dir = base / ".aci-bash"
            candidate = run_dir / f"{job}.exit" if not job.endswith(".exit") else Path(job)
            if not candidate.is_absolute():
                candidate = run_dir / candidate
            resolved = candidate.resolve()
            allowed = run_dir.resolve()
            if resolved != allowed and allowed not in resolved.parents:
                raise ToolRefused("path_outside_workspace", f"Файл вне каталога фоновых команд: {job}")
            if not resolved.is_file():
                return {"job": job, "status": "running", "exit": None}
            try:
                code = int(resolved.read_text(encoding="ascii").strip())
            except (OSError, ValueError) as exc:
                raise ToolRefused("unreadable", f"exit-файл не читается: {exc}") from None
            stem = str(resolved)[: -len(".exit")] if resolved.name.endswith(".exit") else str(resolved)
            log_path = Path(f"{stem}.log")
            text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
            return {"job": job, "status": "done", "exit": code, "timeout": code == aci.TIMEOUT_EXIT_CODE, "log": text[-4096:]}

        report = await asyncio.to_thread(work)
        return Observation(aci.clip_result(
            json.dumps(report, ensure_ascii=False), aci.limits_for("bash"), label="ACI bash_poll",
        ))

    async def list_dir(
        self, path: str, max_entries: int, *, root: str,
        max_result_size_chars: int = 0, execution_timeout: float = 0.0,
    ) -> Observation:
        target = self._workspace_path(root, path)
        if not target.is_dir():
            raise ToolRefused("not_found", f"Каталог не найден: {path}")
        limits = aci.effective_limits(
            "list_dir", max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout
        )

        def work() -> str:
            items = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name))[:max_entries]
            lines = [f"{'d' if p.is_dir() else '-'} {p.name}" + ("" if p.is_dir() else f" {p.stat().st_size}") for p in items]
            return "\n".join(lines) or "(пусто)"

        try:
            text = await asyncio.wait_for(asyncio.to_thread(work), timeout=limits.execution_timeout)
        except TimeoutError:
            raise ToolRefused("execution_timeout", f"list_dir: листинг не уложился в {limits.execution_timeout:g} с") from None
        return Observation(aci.clip_result(text, limits, label="ACI list_dir"))

    async def search_files(
        self, pattern: str, path: str, max_results: int, *, root: str,
        max_result_size_chars: int = 0, execution_timeout: float = 0.0,
    ) -> Observation:
        """ACI: сначала ripgrep (файл:строка:колонка), при отсутствии — честный фолбэк;
        3-й одинаковый поиск предупреждает, 4-й блокируется до изменения запроса."""
        base = self._workspace_path(root, path)
        origin = self._workspace_path(root, ".")
        key = (pattern, path)
        self._search_counts[key] = self._search_counts.get(key, 0) + 1
        repeat = self._search_counts[key]
        verdict = aci.search_repeat_verdict(repeat)
        if verdict == "block":
            raise ToolRefused(
                "search_repeated",
                f"ACI: поиск {pattern!r} повторён {repeat} раз; 4-й и последующие одинаковые поиски заблокированы",
            )
        limits = aci.effective_limits(
            "search_files", max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout
        )
        limitations = []
        if verdict == "warning":
            limitations.append(f"search_repeat_warning:{repeat}")

        def relative(text: str) -> str:
            try:
                found = Path(text)
                return str(found.relative_to(origin)) if found.is_absolute() else text
            except ValueError:
                return text

        hits: list[str] = []
        engine = "python-fallback"
        rg = shutil.which("rg")
        if rg:
            argv = [
                rg, "--line-number", "--column", "--no-heading", "--color", "never",
                "--fixed-strings", "--ignore-case", "--max-columns", str(aci.SEARCH_COLUMN_LIMIT),
                "--max-columns-preview", "--max-count", str(max_results), "--", pattern, str(base),
            ]
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv, cwd=str(base), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=limits.execution_timeout)
                if proc.returncode in (0, 1):
                    for line in out.decode("utf-8", "replace").splitlines():
                        parts = line.split(":", 3)
                        if len(parts) == 4:
                            hits.append(f"{relative(parts[0])}:{parts[1]}:{parts[2]}: "
                                        f"{parts[3].lstrip()[:aci.SEARCH_COLUMN_LIMIT]}")
                        if len(hits) >= max_results:
                            break
                    engine = "ripgrep"
                else:
                    limitations.append(f"ripgrep_exit_{proc.returncode}: " + err.decode("utf-8", "replace")[:200])
            except TimeoutError:
                proc.kill()
                await proc.wait()
                limitations.append("ripgrep_timeout: процесс убит по execution_timeout")
            except OSError as exc:
                limitations.append(f"ripgrep_failed: {type(exc).__name__}")
        else:
            limitations.append("ripgrep недоступен: использован встроенный сканер")
        if not hits:
            needle = pattern.lower()

            def scan() -> tuple[list[str], bool]:
                found: list[str] = []
                deadline = time.monotonic() + limits.execution_timeout
                exhausted = False
                for current, dirs, files in os.walk(base):
                    if time.monotonic() > deadline:
                        exhausted = True
                        break
                    dirs[:] = [d for d in dirs if d not in {"__pycache__", ".git", "node_modules", ".venv", "venv", ".aci-bash"}]
                    for name in files:
                        full = Path(current) / name
                        if len(found) >= max_results:
                            return found, exhausted
                        try:
                            if full.stat().st_size > 2_000_000:
                                continue
                            text = full.read_text(encoding="utf-8", errors="ignore")
                        except OSError:
                            continue
                        for number, line in enumerate(text.splitlines(), 1):
                            column = line.lower().find(needle)
                            if column >= 0:
                                found.append(f"{full.relative_to(origin)}:{number}:{column + 1}: "
                                             f"{line.strip()[:aci.SEARCH_COLUMN_LIMIT]}")
                                if len(found) >= max_results:
                                    return found, exhausted
                return found, exhausted

            try:
                found, exhausted = await asyncio.wait_for(asyncio.to_thread(scan), timeout=limits.execution_timeout)
            except TimeoutError:
                raise ToolRefused("execution_timeout", f"search_files: поиск не уложился в {limits.execution_timeout:g} с") from None
            hits = found
            if exhausted:
                limitations.append("поиск ограничен по времени: часть файлов не просмотрена")
        report = {
            "engine": engine, "pattern": pattern, "path": path, "count": len(hits),
            "hits": hits[:max_results], "limitations": limitations,
        }
        if verdict == "warning":
            report["warning"] = f"⚠ ACI: 3-й одинаковый поиск {pattern!r}; 4-й будет заблокирован"
        return Observation(
            aci.clip_result(json.dumps(report, ensure_ascii=False), limits, label="ACI search_files"),
            limitations=tuple(limitations),
        )

    async def patch(self, path: str, hunks: Any, *, root: str) -> Observation:
        """Патч V4A: стратегии совпадения, уникальность, идемпотентность и запрет traversal."""
        try:
            target = patch_text.validate_patch_path(root, path)
        except patch_text.PatchError as exc:
            raise ToolRefused(exc.code, str(exc)) from None
        target = self._workspace_path(root, path, action_kind="write")
        if not target.is_file():
            raise ToolRefused("not_found", f"Файл не найден: {path}")
        try:
            text = target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ToolRefused("unreadable", f"Файл не читается: {type(exc).__name__}") from None
        try:
            result = patch_text.apply_patch(text, hunks)
        except patch_text.PatchError as exc:
            raise ToolRefused(exc.code, str(exc)) from None
        if result.text != text:
            try:
                target.write_bytes(result.text.encode("utf-8"))
            except OSError as exc:
                raise ToolRefused("unwritable", f"Запись не удалась: {exc.strerror}") from None
        return Observation(result.summary(path))

    async def skills_view(
        self, name: str, max_chars: int, *, root: str,
        max_result_size_chars: int = 0, execution_timeout: float = 0.0,
    ) -> Observation:
        base = self._workspace_path(root, "skills")
        if not base.is_dir():
            raise ToolRefused("skills_missing", "Каталог ./skills не найден.")
        normalized = name.strip().lstrip("./")
        candidate = (base / normalized).resolve()
        if base not in candidate.parents and candidate != base:
            raise ToolRefused("path_outside_workspace", f"Скилл вне ./skills: {name}")
        if candidate.is_dir():
            candidate = candidate / "SKILL.md"
        if not candidate.is_file():
            raise ToolRefused("not_found", f"Скилл не найден: {name}")
        limits = aci.effective_limits(
            "skills_view", max_result_size_chars=max_result_size_chars, execution_timeout=execution_timeout
        )
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(lambda: candidate.read_text(encoding="utf-8", errors="replace")),
                timeout=limits.execution_timeout,
            )
        except TimeoutError:
            raise ToolRefused("execution_timeout", f"skills_view: чтение не уложилось в {limits.execution_timeout:g} с") from None
        return Observation(aci.clip_result(text[:min(max_chars, limits.max_result_size_chars)], limits, label="ACI skills_view"))

    async def memory_note(self, note: str, *, root: str) -> Observation:
        target = self._workspace_path(root, "MEMORY.md")
        stamp = datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M")

        def _append() -> None:
            with target.open("a", encoding="utf-8") as fh:
                fh.write(f"- {stamp} {note}\n")

        await asyncio.to_thread(_append)
        return Observation("заметка сохранена в MEMORY.md")

    async def search(self, query: str, language: str | None, limit: int) -> Observation:
        if self._tools is None:
            raise ToolRefused("dependency_unavailable", "Инструменты не подключены.")
        return await self._tool(self._tools.search(
            auth=self._auth, run_token=self._token, command_id=self._command_id("search"), query=query, language=language, limit=limit,
        ))

    async def tool_call(self, tool: str, query: str, limit: int, url: str | None) -> Observation:
        if self._tools is None:
            raise ToolRefused("dependency_unavailable", "Инструменты не подключены.")
        return await self._tool(self._tools.call_tool(
            auth=self._auth, run_token=self._token, command_id=self._command_id("tool"), tool=tool, query=query, limit=limit, url=url,
        ))

    async def feed_read(self, platform: str | None, feed_id: str | None, query: str | None, limit: int) -> Observation:
        if "feeds.read" not in self._capabilities:
            raise ToolRefused("forbidden", "Чтение источников не разрешено: требуется feeds.read.")
        try:
            async with transaction(self._sm) as session:
                rows = await feeds.read_for_agent(session, platform=platform, feed_id=feed_id, query=query, limit=limit, owner_id=self._owner)
        except (ValueError, SwarmError):
            raise ToolRefused("validation_error", "Некорректный фильтр источников.") from None
        return Observation(json.dumps(rows, ensure_ascii=False), limitations=() if rows else ("no_results",))

    async def _browser_call(self, kind: str, args: dict[str, Any], *, read: bool) -> Observation:
        capability = "browser.read" if read else "browser.act"
        if capability not in self._capabilities:
            raise ToolRefused("forbidden", f"Действие браузера не разрешено: требуется {capability}.")
        if self._browser is None:
            raise ToolRefused("dependency_unavailable", "Браузерный инструмент не подключён.")
        try:
            if self._browser_session_id is None:
                mode = BrowserMode.interact if "browser.act" in self._capabilities else BrowserMode.observe
                lease = await self._browser.open_session(
                    auth=self._auth,
                    run_token=self._token,
                    command_id=self._command_id("browser_open"),
                    request=SessionOpen(mode=mode, purpose="agent browser action"),
                )
                self._browser_session_id = uuid.UUID(lease.session_id)
                self._browser_revision = lease.revision
            lease = await self._browser.get_status(run_token=self._token, session_id=self._browser_session_id)
            self._browser_revision = lease.revision
            result = await self._browser.operate(
                auth=self._auth,
                run_token=self._token,
                session_id=self._browser_session_id,
                command_id=self._command_id(f"browser_{kind}"),
                expected_revision=self._browser_revision,
                operation=SessionOperation(
                    kind=kind,
                    page_ref=self._browser_page_ref,
                    args=args,
                ),
            )
        except SwarmError as exc:
            if exc.code is ErrorCode.operation_unknown:
                if read:
                    await self._close_browser()
                    raise ToolRefused(exc.code.value, "Не удалось надёжно прочитать страницу; можно повторить действие.") from exc
                raise ToolUnknown(exc.operation_id) from exc
            if exc.code in _STOP_CODES:
                raise RunStopped from exc
            if read and exc.code is ErrorCode.dependency_unavailable:
                raise ToolRefused(exc.code.value, "Не удалось прочитать страницу; можно повторить действие.") from exc
            raise ToolRefused(exc.code.value, f"Инструмент отказал: {exc.message}") from exc
        self._browser_revision = result.revision
        self._browser_page_ref = result.page_ref
        text = result.text or ""
        if result.final_url:
            text = f"URL: {result.final_url}\n{text}" if text else f"URL: {result.final_url}"
        return Observation(
            text or "действие выполнено",
            tuple(result.artifact_refs),
            tuple(result.limitations),
            evidence_ids=() if result.evidence_ref is None else (result.evidence_ref,),
        )

    async def browser_navigate(self, url: str) -> Observation:
        return await self._browser_call("navigate", {"url": url}, read=True)

    async def browser_click(self, locator: dict[str, str]) -> Observation:
        return await self._browser_call("click", {"locator": Locator.model_validate(locator).model_dump(mode="json")}, read=False)

    async def browser_type(self, locator: dict[str, str], text: str) -> Observation:
        args = {"locator": Locator.model_validate(locator).model_dump(mode="json"), "text": text}
        return await self._browser_call("type", args, read=False)

    async def browser_extract(self, max_chars: int) -> Observation:
        return await self._browser_call("extract", {"max_chars": max_chars}, read=True)

    async def browser_screenshot(self) -> Observation:
        return await self._browser_call("screenshot", {}, read=True)

    async def browser_download(self, locator: dict[str, str]) -> Observation:
        args = {"locator": Locator.model_validate(locator).model_dump(mode="json")}
        return await self._browser_call("download", args, read=False)

    async def _close_browser(self) -> None:
        if self._browser is None or self._browser_session_id is None:
            return
        session_id, self._browser_session_id = self._browser_session_id, None
        self._browser_page_ref = None
        try:
            await self._browser.close_session(auth=self._auth, run_token=self._token, session_id=session_id)
        except Exception:  # noqa: BLE001 — закрытие не должно скрывать уже выполненное завершение задачи
            return

    async def _profile_ref(self) -> str:
        """Профиль обхода берётся из закрепления задачи (его ставит планировщик), а не от модели; у ручной задачи — сама задача."""
        async with transaction(self._sm) as session:
            params = await session.scalar(select(Task.params).where(Task.id == self._task))
        pinned = (params or {}).get("profile_id")
        try:
            return str(uuid.UUID(str(pinned))) if pinned else str(self._task)
        except ValueError:
            return str(self._task)

    async def draft_finding(
        self, terms: dict[str, Any], evidence_ids: list[str], expires_text: str | None, credentials_in_post: bool,
        is_referral: bool = False,
    ) -> Observation:
        """Черновик карточки уходит в домен находок; статус проверки назначает сервер по сохранённому доказательству.
        Профиль — сама задача (ручное поручение); ошибки схемы возвращаются модели названиями полей, без эха значений."""
        profile_ref = await self._profile_ref()
        draft = {
            "terms": terms, "profile_ref": profile_ref, "evidence_ids": evidence_ids,
            "credentials_in_post": credentials_in_post, "expires_text": expires_text, "is_referral": is_referral,
        }
        try:
            async with transaction(self._sm) as session:
                run = await leases.authenticate_run(session, run_id=self._run, run_token=self._token)
                if "finding.draft" not in run.capabilities:
                    raise SwarmError(ErrorCode.forbidden)
                result = await findings.ingest_finding(session, owner_id=self._owner, task_id=self._task, draft=draft)
        except SwarmError as exc:
            if exc.code in _STOP_CODES - {ErrorCode.not_found}:
                raise RunStopped from exc
            if exc.code is ErrorCode.not_found:
                raise ToolRefused("not_found", "Доказательство не найдено среди результатов fetch этой задачи.") from exc
            fields = ", ".join(sorted({f.field for f in exc.field_errors})) if exc.field_errors else ""
            raise ToolRefused(exc.code.value, f"Черновик отклонён{': поля ' + fields if fields else ''}.") from exc
        found = result.finding
        text = f"черновик принят: {result.kind.value}" + (f"; finding_id={found.finding_id}; проверка: {found.verification_status.value}" if found else "")
        if result.reasons:
            text += "; " + "; ".join(result.reasons)
        return Observation(text)

    async def save_key(
        self, service: str, secret: str, label: str, login: str | None, endpoint: str | None
    ) -> Observation:
        """Ключ уходит в хранилище с привязкой к находке; агенту возвращается только маска.

        Секрет не попадает ни в наблюдение, ни в журнал: обратно идёт маска и id записи.
        Право `credential.store` есть только у доверенных claim-задач — обычная задача
        роли browser его не получает.
        """
        from swarmdeck.services import credentials as credentials_service

        try:
            async with transaction(self._sm) as session:
                run = await leases.authenticate_run(session, run_id=self._run, run_token=self._token)
                if "credential.store" not in run.capabilities:
                    raise SwarmError(ErrorCode.forbidden)
                if self._credential_keys is None or self._credential_hmac_key is None:
                    raise SwarmError(ErrorCode.dependency_unavailable)
                finding_ref = await self._claim_finding_ref(session)
                record = await credentials_service.ingest_credential(
                    session,
                    provider=service,
                    kind="api_key",
                    label=label or service,
                    secret=secret,
                    master_keys=self._credential_keys,
                    hmac_key=self._credential_hmac_key,
                    hmac_version=self._credential_hmac_version,
                    actor_id=f"agent:{self._task}",
                    zone="harvested",
                    provenance=f"finding:{finding_ref}" if finding_ref else f"agent:{self._task}",
                    trusted_claim_sink=True,
                    owner_authorized=True,
                )
        except SwarmError as exc:
            if exc.code in _STOP_CODES:
                raise RunStopped from exc
            raise ToolRefused(exc.code.value, "Ключ не сохранён: хранилище отказало.") from exc
        except Exception as exc:  # noqa: BLE001 — сбой хранилища не должен ронять запуск
            raise ToolRefused("credential_store_failed", f"Ключ не сохранён ({type(exc).__name__}).") from exc
        note = f"ключ сохранён: id={record.credential_id}; маска {record.mask}"
        if login:
            note += f"; логин {login}"
        if endpoint:
            note += f"; адрес {endpoint}"
        return Observation(note)

    async def _claim_finding_ref(self, session: Any) -> str | None:
        """Находка, к которой относится claim-задача: из params задачи."""
        params = await session.scalar(select(Task.params).where(Task.id == self._task))
        value = (params or {}).get("claim_finding_id")
        return str(value) if value else None

    async def report_update(
        self, service_id: str, offer_kind: str, plan_ref: str | None, campaign_ref: str | None, kind: str, note: str,
        evidence_ids: list[str],
    ) -> Observation:
        """UPD-пост: пометка существующей карточки на сервере; нет совпадения или их несколько — ничего не меняется."""
        try:
            async with transaction(self._sm) as session:
                run = await leases.authenticate_run(session, run_id=self._run, run_token=self._token)
                if "finding.draft" not in run.capabilities:
                    raise SwarmError(ErrorCode.forbidden)
                outcome = await findings.apply_source_update(
                    session, owner_id=self._owner, task_id=self._task, service_id=service_id, offer_kind=offer_kind,
                    plan_ref=plan_ref, campaign_ref=campaign_ref, kind=kind, note=note, evidence_ids=evidence_ids,
                )
        except SwarmError as exc:
            if exc.code in _STOP_CODES - {ErrorCode.not_found}:
                raise RunStopped from exc
            if exc.code is ErrorCode.not_found:
                raise ToolRefused("not_found", "Доказательство не найдено среди результатов fetch этой задачи.") from exc
            raise ToolRefused(exc.code.value, "Пометка отклонена: проверьте kind, note и evidence_ids.") from exc
        if outcome.kind == "applied" and outcome.finding is not None:
            return Observation(f"карточка помечена: {outcome.finding.verification_status.value}; finding_id={outcome.finding.finding_id}")
        if outcome.kind == "ambiguous":
            return Observation("ничего не изменено: подходит несколько карточек сервиса — укажи plan_ref или campaign_ref")
        return Observation("ничего не изменено: карточки этого предложения нет")

    async def spawn(self, role: str, goal: str, request_key: str) -> str:
        try:
            async with transaction(self._sm) as session:
                result = await tasks.spawn_child(
                    session, self._task, run_id=self._run, run_token=self._token, expected_revision=await self._revision(session),
                    child_request_id=uuid.uuid5(self._run, f"spawn:{request_key}"), role=role, goal=goal,
                )
        except SwarmError as exc:
            if exc.code in _STOP_CODES:
                raise RunStopped from exc
            raise ToolRefused(exc.code.value, exc.message) from exc
        return result.child_task.task_id

    async def _checkpoint_artifact(self, data: bytes) -> uuid.UUID:
        async with self._sm() as session:
            artifact = await artifacts.put_artifact(
                session, self._storage, owner_id=self._owner, created_by=self._producer, content=data,
                mime_type="application/json", classification=ArtifactClassification.owner_private, task_id=self._task,
            )
            await session.commit()
        return uuid.UUID(artifact.artifact_id)

    async def wait_children(self, child_ids: list[str], checkpoint: bytes) -> None:
        ckpt = await self._checkpoint_artifact(checkpoint)
        try:
            async with transaction(self._sm) as session:
                await tasks.wait_for_children(
                    session, self._task, run_id=self._run, run_token=self._token, expected_revision=await self._revision(session),
                    child_task_ids=child_ids, completion_policy="all_terminal", checkpoint_artifact_id=ckpt,
                )
        except SwarmError as exc:
            raise self._stop_or(exc) from exc
        await self._close_browser()

    async def ask(self, question: str, choices: list[str], checkpoint: bytes) -> None:
        ckpt = await self._checkpoint_artifact(checkpoint)
        try:
            async with transaction(self._sm) as session:
                await tasks.ask_owner(
                    session, self._task, run_id=self._run, run_token=self._token, expected_revision=await self._revision(session),
                    question=question, choices=[{"choice_id": str(uuid.uuid4()), "label": label} for label in choices],
                    checkpoint_artifact_id=ckpt,
                )
        except SwarmError as exc:
            raise self._stop_or(exc) from exc
        await self._close_browser()

    async def finish(self, outcome: str, summary: str, limitations: list[str], artifact_ids: list[str]) -> None:
        try:
            async with transaction(self._sm) as session:
                await tasks.finish_task(
                    session, self._task, run_id=self._run, run_token=self._token, expected_revision=await self._revision(session),
                    outcome=outcome, summary=summary, reason=summary if outcome == "failed" else None,
                    limitations=limitations, artifact_ids=artifact_ids,
                )
        except SwarmError as exc:
            raise self._stop_or(exc) from exc
        finally:
            await self._close_browser()

    async def load_checkpoint(self, artifact_id: str) -> bytes:
        async with transaction(self._sm) as session:
            meta = await artifacts.get_artifact_meta(session, owner_id=self._owner, artifact_id=artifact_id)
        with artifacts.open_artifact(self._storage, meta) as handle:
            return handle.read()

    async def steer_note(self) -> str | None:
        """Указания владельца, накопленные с прошлого шага (доверенный текст: пишет только владелец панели)."""
        from swarmdeck.services import registry_directives, steering

        async with transaction(self._sm) as session:
            registry_note = await registry_directives.consume(
                session, task_id=self._task, run_id=self._run, run_token=self._token,
            )
            task_note = await steering.take_pending(session, self._task)
            return "\n\n".join(note for note in (task_note, registry_note) if note) or None

    async def resume_note(self) -> str | None:
        """Что случилось, пока задача ждала: ответ владельца или итоги подзадач (недоверенный текст для модели)."""
        async with transaction(self._sm) as session:
            wait = await session.scalar(
                select(TaskWait).where(TaskWait.task_id == self._task, TaskWait.satisfied.is_(True)).order_by(TaskWait.generation.desc()).limit(1)
            )
            if wait is None:
                return None
            if wait.reason == "owner":
                answer = dict(wait.answer or {})
                labels = {str(c.get("choice_id")): c.get("label") for c in (wait.choices or [])}
                if answer.get("choice_id") in labels:
                    answer["choice_label"] = labels[answer["choice_id"]]  # модели нужен текст варианта, а не его идентификатор
                return "Ответ владельца: " + json.dumps(answer, ensure_ascii=False)
            rows = (await session.execute(
                select(Task.id, Task.state, Task.result_outcome, Task.result, Task.goal)
                .join(TaskWaitChild, TaskWaitChild.child_task_id == Task.id)
                .where(TaskWaitChild.wait_id == wait.wait_id).order_by(Task.id)
            )).all()
        lines = []
        for row in rows:
            summary = (row.result or {}).get("summary", "")
            verdict = ""
            if self._readiness is not None and row.state == "done" and summary:
                try:
                    ready = await asyncio.wait_for(self._readiness(row.goal or "", summary), timeout=6.0)
                except Exception:  # noqa: BLE001 — вердикт необязателен
                    ready = None
                verdict = f" [готовность по оценке JEV: {ready}]" if ready else ""
            lines.append(f"подзадача {row.id}: {row.state}/{row.result_outcome}{verdict} — {summary}")
        return "Итоги подзадач:\n" + "\n".join(lines) if lines else None


UPSTREAM_RETRY_DELAYS = (5.0, 10.0, 20.0, 30.0, 45.0, 60.0)
# Неполный/неизвестный исход модели: ответа нет, повтор безопасен только для бесплатного чтения.
# `operation_unknown` — операция ушла, но результат не подтверждён; `dependency_unavailable` включает
# отказ точного моста 409 `client_unknown_hold` на повтор уже заheld-ного тела.
NON_COMPLETE_CODES = frozenset(
    {ErrorCode.dependency_unavailable, ErrorCode.rate_limited, ErrorCode.operation_unknown}
)


def gateway_chat(
    gateway, *, auth: AuthContext, run_token: str, model: str, max_tokens: int = 2048, sleep=asyncio.sleep
) -> ChatFn:
    """Вызов модели через бюджетный шлюз (резерв, учёт, СТОП) с токеном запуска; ответ — текст первой реплики.

    Каждая попытка отправляет новое тело с уникальным nonce: точный мост держит sha256 тела после
    неполного исхода и отвечает 409 на повтор того же запроса, поэтому автоматический ретрай
    обязан быть fresh-запросом, а не отсылкой сохранённого body.
    """

    async def chat(messages: list[dict[str, str]]) -> str:
        # платная модель при неясном исходе не повторяется (двойное списание): повторы только у запусков без `llm.paid`
        may_retry = "llm.paid" not in set(getattr(auth, "capability_refs", None) or ())
        for delay in (*UPSTREAM_RETRY_DELAYS, None) if may_retry else (None,):
            body = json.dumps(
                {"model": model, "messages": with_request_nonce(messages, uuid.uuid4().hex), "max_tokens": max_tokens},
                ensure_ascii=False,
            ).encode("utf-8")
            try:
                result = await gateway.chat(
                    auth=auth, run_token=run_token, raw_body=body, idempotency_key=uuid.uuid4(), correlation_id=str(uuid.uuid4())
                )
                break
            except SwarmError as exc:
                # неполный исход модели (5xx/429/unknown/held body) не должен убивать долгий запуск целиком
                if delay is None or exc.code not in NON_COMPLETE_CODES:
                    raise
                await sleep(max(delay, (exc.retry_after_ms or 0) / 1000))
        data = json.loads(result.body)
        content = data["choices"][0]["message"]["content"]
        if content is None:
            return ""  # «думающая» модель исчерпала предел на рассуждения: это ошибка формата ответа (цикл спросит ещё раз), а не сбой запуска
        if not isinstance(content, str):
            raise SwarmError(ErrorCode.dependency_unavailable)
        return content

    return chat
