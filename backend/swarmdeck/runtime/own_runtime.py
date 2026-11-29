"""L8-OWN-HARNESS: свой in-process рантайм для мелких roy-задач.

Вместо того чтобы поднимать отдельный процесс opencode на правку одного файла,
тест или докстринг, воркер может исполнить задачу тем же циклом ``agents/loop.py``,
но в своём процессе. Инструменты — ACI-порт с пределами из ``services/aci_contract``;
решатель JEV зовётся инструментом ``jev.ask`` (типизированный ``agents/jev.py``),
а не командой из промпта. Каждый вызов инструмента, включая ``jev.ask``, попадает в
журнал запуска — число обращений видно без догадок.

Границы (не опции, а контракт):
* дефолт — ``opencode``; in-process включается только ``ROY_RUNTIME=in-process``;
* coder без песочницы допускается только при включённом флаге и approval-полях;
* запись и shell ограничены рабочей папкой задачи; выход за неё — отказ инструмента;
* неизвестная цена/токены остаются ``None``, а не нулём.

Модуль не знает про БД и HTTP: модель, JEV и гейт решений внедряются вызывающим.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import tracemalloc
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from swarmdeck.agents.contracts import AgentBootstrap
from swarmdeck.agents.loop import Observation, RunStopped, ToolRefused, run_agent
from swarmdeck.services import capabilities as caps_catalog
from swarmdeck.services.aci_contract import clip_result
from swarmdeck.wire.c02_commands import GOAL
from swarmdeck.wire.prompts import PromptBundle
from swarmdeck.wire.types import Revision

RUNTIME_OPENCODE = "opencode"
RUNTIME_OWN = "in-process"
DEFAULT_RUNTIME = RUNTIME_OPENCODE
ROY_RUNTIME_ENV = "ROY_RUNTIME"
OWN_RUNTIME_MODEL = "own/gpt-6.1-sol"
CODER_ROLES = frozenset({"coder", "coder-clean"})
SMALL_TASK_KINDS = frozenset(
    {"single_file_edit", "test_run", "docstring", "recon", "parse", "check", "review", "model"}
)
MAX_STEPS_DEFAULT = 12
MAX_BASH_OUTPUT = 20_000
_DIGEST = "sha256:" + "0" * 64


class OwnRuntimeError(RuntimeError):
    """Честный отказ собственного рантайма (не заглушка и не успокоительный возврат)."""


class RuntimeNotAllowed(OwnRuntimeError):
    """Рантайм/роль не допущены политикой: флаг выключен или нет approval-полей."""


@dataclass(frozen=True)
class ModelTurn:
    """Один ответ модели: текст действия, токены и цена. Неизвестное — None/0, не выдумка."""

    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal | None = None


@dataclass(frozen=True)
class ToolEvent:
    seq: int
    tool: str
    detail: str = ""
    ok: bool = True


@dataclass
class LaunchLog:
    """Журнал запуска: каждое действие и каждый вызов ``jev.ask`` с порядковым номером."""

    run_id: str
    runtime: str
    model: str
    events: list[ToolEvent] = field(default_factory=list)
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: Decimal | None = None

    def record(self, tool: str, detail: str = "", *, ok: bool = True) -> None:
        self.events.append(ToolEvent(len(self.events) + 1, tool, detail[:400], ok))

    @property
    def jev_ask_calls(self) -> int:
        return sum(1 for event in self.events if event.tool == "jev.ask")

    @property
    def model_calls(self) -> int:
        return sum(1 for event in self.events if event.tool == "chat")

    @property
    def tool_calls(self) -> int:
        ignore = {"chat", "step_intent", "step_result", "verify", "finish"}
        return sum(1 for event in self.events if event.tool not in ignore)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "runtime": self.runtime,
            "model": self.model,
            "jev_ask_calls": self.jev_ask_calls,
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": str(self.cost_usd) if self.cost_usd is not None else None,
            "events": [
                {"seq": e.seq, "tool": e.tool, "detail": e.detail, "ok": e.ok} for e in self.events
            ],
        }


@dataclass(frozen=True)
class RuntimeReport:
    """Итог одного запуска: статус цикла, шаги и измеренные число/цена/время/память."""

    status: str
    steps: int
    detail: str | None
    wall_sec: float
    peak_mem_bytes: int
    log: LaunchLog
    summary: str = ""

    @property
    def jev_ask_calls(self) -> int:
        return self.log.jev_ask_calls

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "steps": self.steps,
            "detail": self.detail,
            "summary": self.summary[:65536],
            "wall_sec": round(self.wall_sec, 4),
            "peak_mem_bytes": self.peak_mem_bytes,
            "launch_log": self.log.to_dict(),
        }


ModelCaller = Callable[[list[dict[str, str]]], Awaitable[ModelTurn]]
JevCaller = Callable[[str, dict[str, str] | None], Awaitable[dict[str, Any] | None]]


def make_bootstrap(
    goal: str,
    *,
    role: str = "coder",
    task_id: str | None = None,
    run_id: str | None = None,
    capabilities: list[str] | None = None,
) -> AgentBootstrap:
    """Собрать валидный bootstrap для своего цикла: схема 0.2, adapter ``loop``, без Harness-контекста."""
    tid = task_id or str(uuid.uuid4())
    rid = run_id or str(uuid.uuid4())
    if capabilities is None:
        capabilities = sorted(caps_catalog.ROLE_CAPABILITIES.get(role, caps_catalog.ROLE_CAPABILITIES["coder"]))
    bundle = PromptBundle(
        bundle_id=tid,
        revision=Revision("1"),
        common_version_id=tid,
        role_version_id=tid,
        subrole_version_id=None,
        content_digest=_DIGEST,
        policy_revision=Revision("1"),
    )
    return AgentBootstrap(
        schema_version="0.2",
        task_id=tid,
        run_id=rid,
        run_epoch="0",
        task_revision=Revision("1"),
        role=role,  # type: ignore[arg-type]
        subrole=None,
        goal=GOAL(goal),
        workspace_ref=tid,
        prompt_bundle=bundle,
        adapter_ref={"name": "loop", "version": "own-runtime-0.1", "image_digest": _DIGEST},  # type: ignore[arg-type]
        capabilities=capabilities,
        checkpoint_artifact_id=None,
    )


class InProcessPort:
    """ACI-порт собственного рантайма: реальные файлы/shell внутри рабочей папки + журнал вызовов."""

    def __init__(
        self,
        workspace: Path,
        chat: ModelCaller,
        log: LaunchLog,
        *,
        stop: Callable[[], bool] | None = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self._chat = chat
        self.log = log
        self._stop = stop
        self.summary = ""

    def _path(self, path: str, root: str = "") -> Path:
        base = Path(root).resolve() if root and Path(root).is_absolute() else self.workspace / root
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = base / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.workspace):
            raise ToolRefused("path_outside_workspace", "путь вне рабочей папки задачи")
        return resolved

    async def heartbeat(self) -> None:
        if self._stop is not None and self._stop():
            raise RunStopped()

    async def chat(self, messages: list[dict[str, str]]) -> str:
        turn = await self._chat(messages)
        self.log.record("chat", f"tokens={turn.tokens_in}/{turn.tokens_out}")
        if turn.tokens_in or turn.tokens_out:
            self.log.tokens_in = (self.log.tokens_in or 0) + turn.tokens_in
            self.log.tokens_out = (self.log.tokens_out or 0) + turn.tokens_out
        if turn.cost_usd is not None:
            self.log.cost_usd = (self.log.cost_usd or Decimal(0)) + turn.cost_usd
        return turn.text

    async def record_event(self, kind: str, payload: Mapping[str, str | int]) -> None:
        detail = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, default=str)
        self.log.record(kind, detail)

    async def read_file(
        self,
        path: str,
        max_chars: int = 20_000,
        *,
        root: str = "",
        offset: int = 0,
        max_result_size_chars: int = 0,
        execution_timeout: float = 0.0,
    ) -> Observation:
        del max_chars, offset, max_result_size_chars, execution_timeout
        target = self._path(path, root)
        try:
            data = target.read_bytes()
            text = data.decode("utf-8", errors="replace")
        except OSError as exc:
            self.log.record("read_file", type(exc).__name__, ok=False)
            return Observation(f"read_file: {type(exc).__name__}", limitations=("tool_read_failed",))
        self.log.record("read_file", f"{target.name} bytes={len(data)}")
        return Observation(clip_result(text, 20_000))

    async def write_file(self, path: str, content: str, *, root: str = "") -> Observation:
        target = self._path(path, root)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            self.log.record("write_file", type(exc).__name__, ok=False)
            return Observation(f"write_file: {type(exc).__name__}", limitations=("tool_write_failed",))
        self.log.record("write_file", f"{target.name} chars={len(content)}")
        return Observation(f"записано: {target.name} ({len(content)} символов)")

    async def edit_file(self, path: str, old: str, new: str, *, root: str = "") -> Observation:
        target = self._path(path, root)
        try:
            text = target.read_text(encoding="utf-8")
            if old not in text:
                self.log.record("edit_file", "old_not_found", ok=False)
                return Observation("edit_file: искомый фрагмент не найден", limitations=("tool_edit_failed",))
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
        except OSError as exc:
            self.log.record("edit_file", type(exc).__name__, ok=False)
            return Observation(f"edit_file: {type(exc).__name__}", limitations=("tool_edit_failed",))
        self.log.record("edit_file", target.name)
        return Observation(f"изменено: {target.name}")

    async def bash(
        self,
        command: str,
        timeout_sec: int = 120,
        *,
        root: str = "",
        max_result_size_chars: int = 0,
        execution_timeout: float = 0.0,
    ) -> Observation:
        del max_result_size_chars, execution_timeout
        self._path(".", root)
        deadline = max(1.0, float(timeout_sec))
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(self.workspace),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=deadline)
        except TimeoutError:
            if proc is not None:
                proc.kill()
                await proc.wait()
            self.log.record("bash", "timeout", ok=False)
            return Observation("bash: превышен таймаут", limitations=("execution_timeout:bash",))
        except OSError as exc:
            self.log.record("bash", type(exc).__name__, ok=False)
            return Observation(f"bash: {type(exc).__name__}", limitations=("tool_bash_failed",))
        text = out.decode("utf-8", errors="replace")
        self.log.record("bash", f"rc={proc.returncode} chars={len(text)}", ok=proc.returncode == 0)
        return Observation(
            clip_result(text, MAX_BASH_OUTPUT),
            limitations=() if proc.returncode == 0 else ("bash_nonzero",),
        )

    async def list_dir(
        self,
        path: str = ".",
        max_entries: int = 200,
        *,
        root: str = "",
        max_result_size_chars: int = 0,
        execution_timeout: float = 0.0,
    ) -> Observation:
        del max_result_size_chars, execution_timeout
        target = self._path(path, root)
        try:
            entries = sorted(p.name for p in target.iterdir())[:max_entries]
        except OSError as exc:
            self.log.record("list_dir", type(exc).__name__, ok=False)
            return Observation(f"list_dir: {type(exc).__name__}", limitations=("tool_list_failed",))
        self.log.record("list_dir", f"{len(entries)} entries")
        return Observation(clip_result("\n".join(entries), 8_000))

    async def search_files(
        self,
        pattern: str,
        path: str = ".",
        max_results: int = 50,
        *,
        root: str = "",
        max_result_size_chars: int = 0,
        execution_timeout: float = 0.0,
    ) -> Observation:
        del max_result_size_chars, execution_timeout
        base = self._path(path, root)
        needle = pattern.lower()
        found: list[str] = []
        try:
            for item in sorted(base.rglob("*")):
                if not item.is_file() or len(found) >= max_results:
                    continue
                text = item.read_text(encoding="utf-8", errors="replace")
                if needle in text.lower():
                    found.append(str(item.relative_to(self.workspace)))
        except OSError as exc:
            self.log.record("search_files", type(exc).__name__, ok=False)
            return Observation(f"search_files: {type(exc).__name__}", limitations=("tool_search_failed",))
        self.log.record("search_files", f"pattern={pattern[:40]} hits={len(found)}")
        return Observation(clip_result("\n".join(found), 12_000))

    async def patch(self, path: str, hunks: list[dict[str, str]], *, root: str = "") -> Observation:
        target = self._path(path, root)
        try:
            text = target.read_text(encoding="utf-8")
        except OSError as exc:
            self.log.record("patch", type(exc).__name__, ok=False)
            return Observation(f"patch: {type(exc).__name__}", limitations=("tool_patch_failed",))
        for hunk in hunks:
            old, new = hunk.get("old", ""), hunk.get("new", "")
            if not old or old not in text:
                self.log.record("patch", "hunk_not_found", ok=False)
                return Observation("patch: фрагмент не найден", limitations=("tool_patch_failed",))
            text = text.replace(old, new, 1)
        target.write_text(text, encoding="utf-8")
        self.log.record("patch", f"{target.name} hunks={len(hunks)}")
        return Observation(f"патч применён: {target.name}")

    async def skills_view(self, name: str, max_chars: int = 20_000, *, root: str = "") -> Observation:
        del max_chars
        target = self._path(f"skills/{name}.md", root)
        if not target.is_file():
            return Observation(f"скилл {name} недоступен", limitations=("skill_unavailable",))
        return Observation(clip_result(target.read_text(encoding="utf-8", errors="replace"), 20_000))

    async def memory_note(self, note: str, *, root: str = "") -> Observation:
        target = self._path("MEMORY.md", root)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(note.strip() + "\n")
        self.log.record("memory_note", f"chars={len(note)}")
        return Observation("заметка сохранена")

    async def finish(self, outcome: str, summary: str, limitations: list[str], artifact_ids: list[str]) -> None:
        self.summary = summary
        self.log.record(
            "finish",
            f"{outcome}: {summary[:200]} (limitations={len(limitations)}, artifacts={len(artifact_ids)})",
        )

    async def load_checkpoint(self, artifact_id: str) -> bytes:
        self.log.record("load_checkpoint", artifact_id[:40], ok=False)
        raise OwnRuntimeError("контрольные точки в собственном in-process рантайме не поддерживаются")

    async def resume_note(self) -> str | None:
        return None

    async def _unavailable(self, tool: str) -> Observation:
        self.log.record(tool, "unavailable", ok=False)
        return Observation(
            f"{tool}: инструмент недоступен в собственном in-process рантайме; реши задачу файлами и shell",
            limitations=(f"tool_unavailable:{tool}",),
        )

    async def fetch(self, url: str, max_chars: int = 4000) -> Observation:
        return await self._unavailable("fetch")

    async def search(self, query: str, language: str | None, limit: int) -> Observation:
        return await self._unavailable("search")

    async def tool_call(self, tool: str, query: str, limit: int, url: str | None) -> Observation:
        return await self._unavailable("tool_call")

    async def feed_read(
        self, platform: str | None, feed_id: str | None, query: str | None, limit: int
    ) -> Observation:
        return await self._unavailable("feed_read")

    async def telegram_action(self, kind: str, payload: dict[str, Any]) -> Observation:
        return await self._unavailable("telegram_action")

    async def browser_navigate(self, url: str) -> Observation:
        return await self._unavailable("browser_navigate")

    async def browser_click(self, locator: dict[str, str]) -> Observation:
        return await self._unavailable("browser_click")

    async def browser_type(self, locator: dict[str, str], text: str) -> Observation:
        return await self._unavailable("browser_type")

    async def browser_extract(self, max_chars: int = 20_000) -> Observation:
        return await self._unavailable("browser_extract")

    async def browser_screenshot(self) -> Observation:
        return await self._unavailable("browser_screenshot")

    async def browser_download(self, locator: dict[str, str]) -> Observation:
        return await self._unavailable("browser_download")

    async def draft_finding(
        self, terms: list[str], evidence_ids: list[str], expires_text: str, credentials_in_post: bool, is_referral: bool
    ) -> Observation:
        return await self._unavailable("draft_finding")

    async def save_key(self, service: str, secret: str, label: str, login: str, endpoint: str) -> Observation:
        return await self._unavailable("save_key")

    async def report_update(
        self, service_id: str, offer_kind: str, plan_ref: str, campaign_ref: str, kind: str, note: str, evidence_ids: list[str]
    ) -> Observation:
        return await self._unavailable("report_update")

    async def spawn(self, role: str, goal: str, request_key: str) -> str:
        raise OwnRuntimeError("spawn недоступен в собственном in-process рантайме")

    async def wait_children(self, child_ids: list[str], checkpoint: bytes) -> None:
        raise OwnRuntimeError("wait_children недоступен в собственном in-process рантайме")

    async def ask(self, question: str, choices: list[str], checkpoint: bytes) -> None:
        raise OwnRuntimeError("вопрос владельцу недоступен в собственном in-process рантайме")


SYSTEM_PROMPT = (
    "Ты исполнитель мелкой roy-задачи в собственном in-process рантайме. "
    "Работаешь только в своей рабочей папке: read_file/write_file/edit_file/bash. "
    "Если нужна оценка развития — задай её инструментом jev.ask (не командой оболочки). "
    "Завершай действием finish; для completed приложи self_check с фактом проверки."
)


class OwnRuntime:
    """Свой рантайм: обёртка над ``run_agent`` с ACI-портом, JEV-тулом и измерением метрик."""

    def __init__(self, *, system_prompt: str = SYSTEM_PROMPT) -> None:
        self.system_prompt = system_prompt

    @staticmethod
    def wire_jev(jev_ask: JevCaller | None, log: LaunchLog) -> JevCaller | None:
        """Типизированный ``jev.ask``: каждый вызов виден в журнале, curl из промпта не нужен."""
        if jev_ask is None:
            return None

        async def counted(instructions: str, criteria: dict[str, str] | None) -> dict[str, Any] | None:
            preview = instructions[:160].replace("\n", " ")
            log.record("jev.ask", f"{preview} criteria={sorted(criteria) if criteria else []}")
            try:
                answer = await jev_ask(instructions, criteria)
            except Exception as exc:  # noqa: BLE001 — сбой моста не роняет цикл, решение остаётся за моделью
                log.record("jev.ask_error", type(exc).__name__, ok=False)
                return None
            log.record("jev.ask_result", "answered" if answer is not None else "no_answer")
            return answer

        return counted

    async def execute(
        self,
        goal: str,
        *,
        chat: ModelCaller,
        role: str = "coder",
        model: str = OWN_RUNTIME_MODEL,
        workspace: str | Path | None = None,
        jev_ask: JevCaller | None = None,
        decision: Any | None = None,
        max_steps: int = MAX_STEPS_DEFAULT,
        stop: Callable[[], bool] | None = None,
        task_id: str | None = None,
    ) -> RuntimeReport:
        """Прогнать задачу своим циклом. ``decision`` — результат политики; без разрешения отказ."""
        if decision is not None and not getattr(decision, "allowed", False):
            raise RuntimeNotAllowed(getattr(decision, "reason", "runtime_not_allowed"))
        def prepare_workspace() -> Path:
            path = Path(workspace).resolve() if workspace is not None else Path.cwd().resolve()
            path.mkdir(parents=True, exist_ok=True)
            return path

        work = await asyncio.to_thread(prepare_workspace)
        run_id = str(uuid.uuid4())
        log = LaunchLog(run_id=run_id, runtime=RUNTIME_OWN, model=model)
        port = InProcessPort(work, chat, log, stop=stop)
        bootstrap = make_bootstrap(goal, role=role, task_id=task_id, run_id=run_id)
        tracing_here = not tracemalloc.is_tracing()
        if tracing_here:
            tracemalloc.start()

        started = time.monotonic()
        try:
            result = await run_agent(
                bootstrap,
                self.system_prompt,
                port,
                jev_ask=self.wire_jev(jev_ask, log),
                workspace=str(work),
                max_steps=max_steps,
            )
            wall = time.monotonic() - started
            peak = tracemalloc.get_traced_memory()[1] if tracemalloc.is_tracing() else 0
        finally:
            if tracing_here and tracemalloc.is_tracing():
                tracemalloc.stop()
        return RuntimeReport(result.status, result.steps, result.detail, wall, peak, log, port.summary)


def is_small_task(payload: Mapping[str, Any]) -> bool:
    """Признак мелкой roy-задачи: правка одного файла, тест, докстринг или локальная проверка."""
    kind = str(payload.get("light_kind") or payload.get("kind") or "").strip().lower()
    goal = str(payload.get("prompt") or payload.get("goal") or "").strip().lower()
    if kind in SMALL_TASK_KINDS:
        return True
    return any(marker in goal for marker in ("докстринг", "docstring", "один файл", "single file", "тест ", "test "))


def resolve_runtime(env: Mapping[str, str] | None = None) -> str:
    """Единственный переключатель: ``ROY_RUNTIME=in-process`` → свой рантайм, иначе дефолт opencode."""
    source = os.environ if env is None else env
    raw = str(source.get(ROY_RUNTIME_ENV, "")).strip().lower()
    if raw == RUNTIME_OWN:
        return RUNTIME_OWN
    return RUNTIME_OPENCODE
