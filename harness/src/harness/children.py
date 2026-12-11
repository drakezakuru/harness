"""Порождение агентов (контракт, раздел 5): права, глубина, число детей (T-33).

S133-04: `spawn(background=True)` возвращает `child_id` сразу, ребёнок идёт в своём
потоке, а завершение приходит событием `background-result` (наблюдение в сессии и
строка в консоль). `wait_children` остаётся блокирующим.
S134-18: субагент-сессия сохраняет recipe (`role`, цель, лимиты, модель, worktree,
`max_turns`) в каталог сессии и возобновляется по `task_id`.
S139-13: явные предохранители — не более 6 порождений за один вызов-пакет и не более
20 живых детей дерева, поверх `max_children`/`max_depth`.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from .atomic_write import atomic_write_text
from harness.limits import Budget, Limits, finite_limit
from harness.port import ToolError
from harness.stop import CancelToken
from harness.subagent_registry import BUILTIN_CORE_TOOLS, RoleNotFoundError, SubagentRegistry, default_registry

ALWAYS = frozenset({"jev_ask", "finish"})
ROLES = BUILTIN_CORE_TOOLS
MAX_PARALLEL_CHILDREN = 4
# S139-13: Codebuff MAX_SPAWN_AGENTS_PER_CALL / MAX_LIVE_SUBAGENTS_PER_ROOT.
MAX_SPAWNS_PER_CALL = 6
MAX_LIVE_CHILDREN = 20
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RECIPE_SCHEMA = 1
RECIPE_KIND = "subagent-recipe"
STATE_KIND = "subagent-state"


def child_rights(role: str, parent_allowed: frozenset[str], *, registry: SubagentRegistry | None = None) -> frozenset[str]:
    """Права ребёнка — пересечение роли и прав родителя, не расширение. Порождать дети не могут."""
    reg = registry or default_registry()
    if reg.has(role):
        return reg.allowed_tools(role, parent_allowed, is_root=False)
    return ((parent_allowed) - {"spawn", "wait_children", "ask_user"}) | ALWAYS


@dataclass(frozen=True)
class ChildReport:
    child_id: str
    role: str
    summary: str
    partial: bool
    stop_reason: str
    report: str | dict[str, Any] = ""
    # S134-18: последнее состояние сессии ребёнка для recipe-файла (не в отчёт родителю).
    resume_state: dict[str, Any] | None = None


class ChildStrategy(Protocol):
    """Как агент порождает детей: локальные потоки (`ChildManager`) или серверные задачи (`ServerChildren`)."""

    # S136-02: серверная стратегия помечает себя флагом; ядро не импортирует её класс.
    remote: bool

    def spawn(self, role: str, goal: str, *, limits: Limits | None = None, model: str | None = None,
              worktree: bool = False, background: bool = False, task_id: str | None = None) -> str: ...

    def wait_children(self) -> str: ...

    def child_status(self, child_id: str) -> dict[str, Any]: ...

    def cancel_child(self, child_id: str) -> bool: ...

    def wait_child(self, child_id: str) -> str: ...

    def state(self) -> dict[str, Any]: ...

    def restore(self, state: dict[str, Any] | None) -> None: ...


Runner = Callable[..., ChildReport]  # (child_id, role, goal, depth, rights, *, limits=None, ...)


def _format_report(r: ChildReport) -> str:
    return f"{r.child_id} ({r.role}){' [partial]' if r.partial else ''}: {r.summary}"


class ChildManager:
    """`wait_children` выделяет писателям отдельные ходы, остальные дети могут идти одновременно."""

    # S136-02: локальная стратегия — не серверная.
    remote = False

    def __init__(self, runner: Runner, limits: Limits, *, depth: int, parent_rights: frozenset[str], owner: str = "root",
                 budget: Budget | None = None, cancel: CancelToken | None = None,
                 should_stop: Callable[[], bool] | None = None,
                 registry: SubagentRegistry | None = None,
                 recipe_dir: Path | None = None,
                 on_background_result: Callable[[ChildReport], None] | None = None) -> None:
        self._runner, self._limits, self._depth = runner, limits, depth
        self._rights, self._owner, self._budget = parent_rights, owner, budget
        self._cancel = cancel
        self._should_stop = should_stop
        self._registry = registry or default_registry()
        self._recipe_dir = Path(recipe_dir) if recipe_dir is not None else None
        self._on_background_result = on_background_result
        self._pending: list[tuple[str, str, str]] = []
        self._child_limits: dict[str, Limits] = {}
        self._child_models: dict[str, str] = {}
        self._child_worktrees: dict[str, bool] = {}
        self._child_tasks: dict[str, str] = {}
        self._child_resume: dict[str, dict[str, Any] | None] = {}
        self._child_recipes: dict[str, dict[str, Any]] = {}
        self._results: dict[str, ChildReport] = {}
        self._cancelled_ids: set[str] = set()
        self._counter = 0
        self._spawn_attempts = 0
        # S139-13: counters, not token budgets (A20).
        self._spawns_since_wait = 0
        self._live: set[str] = set()
        # S133-04: background work; a result is reported to the parent exactly once.
        self._background_threads: dict[str, threading.Thread] = {}
        self._reported_background: set[str] = set()
        self._background_slots = threading.BoundedSemaphore(MAX_PARALLEL_CHILDREN)
        self._lock = threading.Lock()

    def _is_stopped(self, child_id: str | None = None) -> bool:
        if child_id is not None and child_id in self._cancelled_ids:
            return True
        if self._cancel is not None and self._cancel.is_set:
            return True
        if self._should_stop is not None:
            try:
                return bool(self._should_stop())
            except Exception:  # noqa: BLE001 — fail closed on stop check error
                return True
        return False

    # --- S134-18: recipe файлов субагент-сессий ---------------------------------------------------------
    def _recipe_path(self, task_id: str) -> Path:
        assert self._recipe_dir is not None
        return self._recipe_dir / f"{task_id}.json"

    def _state_path(self, task_id: str) -> Path:
        assert self._recipe_dir is not None
        return self._recipe_dir / f"{task_id}.state.json"

    def _load_recipe(self, task_id: str) -> dict[str, Any] | None:
        if self._recipe_dir is None:
            return None
        path = self._recipe_path(task_id)
        if path.is_symlink() or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ToolError(f"рецепт субагент-сессии {task_id} повреждён: {type(exc).__name__}") from None
        if not isinstance(data, dict) or data.get("schema") != RECIPE_SCHEMA or data.get("kind") != RECIPE_KIND:
            raise ToolError(f"рецепт субагент-сессии {task_id} не соответствует формату")
        if data.get("task_id") != task_id:
            raise ToolError(f"рецепт субагент-сессии {task_id} не совпадает по task id")
        if not isinstance(data.get("role"), str) or not isinstance(data.get("goal"), str):
            raise ToolError(f"рецепт субагент-сессии {task_id}: нет роли или цели")
        attempts = data.get("attempts")
        if type(attempts) is not int or attempts < 0:
            raise ToolError(f"рецепт субагент-сессии {task_id}: некорректный счётчик попыток")
        return data

    def _load_resume_state(self, task_id: str) -> dict[str, Any] | None:
        if self._recipe_dir is None:
            return None
        path = self._state_path(task_id)
        if path.is_symlink() or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ToolError(f"состояние субагент-сессии {task_id} повреждено: {type(exc).__name__}") from None
        if not isinstance(data, dict) or data.get("schema") != RECIPE_SCHEMA or data.get("kind") != STATE_KIND:
            raise ToolError(f"состояние субагент-сессии {task_id} не соответствует формату")
        messages = data.get("messages")
        step = data.get("step")
        if not isinstance(messages, list) or type(step) is not int or step < 0:
            raise ToolError(f"состояние субагент-сессии {task_id}: некорректные messages/step")
        if any(not isinstance(m, dict) or not isinstance(m.get("role"), str) or not isinstance(m.get("content"), str)
               for m in messages):
            raise ToolError(f"состояние субагент-сессии {task_id}: некорректное сообщение")
        return data

    def _save_recipe(self, task_id: str, role: str, goal: str, *, limits: Limits | None, model: str | None,
                     worktree: bool, attempts: int, status: str, summary: str = "",
                     partial: bool = False, stop_reason: str = "") -> None:
        if self._recipe_dir is None:
            return
        spec = self._registry.get(role) if self._registry.has(role) else None
        data = {
            "schema": RECIPE_SCHEMA,
            "kind": RECIPE_KIND,
            "task_id": task_id,
            "role": role,
            "goal": goal,
            "limits": _limits_payload(limits),
            "model": model,
            "worktree": bool(worktree),
            "max_turns": spec.max_turns if spec is not None else None,
            "attempts": attempts,
            "status": status,
            "summary": summary[:2000],
            "partial": bool(partial),
            "stop_reason": stop_reason,
        }
        atomic_write_text(self._recipe_path(task_id), json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                          mode=0o600, create_parents=True)

    def _save_resume_state(self, task_id: str, report: ChildReport) -> None:
        if self._recipe_dir is None or report.resume_state is None:
            return
        state = report.resume_state
        data = {
            "schema": RECIPE_SCHEMA,
            "kind": STATE_KIND,
            "messages": state.get("messages", []),
            "step": int(state.get("step") or 0),
            "protocol_errors": int(state.get("protocol_errors") or 0),
        }
        atomic_write_text(self._state_path(task_id), json.dumps(data, ensure_ascii=False) + "\n",
                          mode=0o600, create_parents=True)

    # --- порождение ---------------------------------------------------------------------------------------
    def spawn(self, role: str, goal: str, *, limits: Limits | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None) -> str:
        try:
            spec = self._registry.get(role)
        except RoleNotFoundError:
            spec = None
        if spec is None or not spec.spawnable:
            avail = ", ".join(s.name for s in self._registry.list_spawnable())
            raise ToolError(f"неизвестная роль {role!r}; доступны: {avail}")
        if self._depth + 1 > self._limits.max_depth:
            raise ToolError(f"лимит порождения: глубина вложенности {self._limits.max_depth} достигнута")
        if not isinstance(background, bool):
            raise ToolError("background должен быть булевым значением")
        if task_id is not None and (not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id)):
            raise ToolError("task_id должен быть слагом [A-Za-z0-9_.-], до 64 символов")
        if background:
            rights = child_rights(role, self._rights, registry=self._registry)
            if "write" in rights and not worktree:
                raise ToolError("фоновая писательская роль требует worktree=true: родитель продолжает работу")
        # S134-18: an existing recipe wins over the new call's role/goal/limits.
        resume_state: dict[str, Any] | None = None
        attempts = 1
        recipe: dict[str, Any] | None = None
        if task_id is not None:
            recipe = self._load_recipe(task_id)
            if recipe is not None:
                if recipe["role"] != role:
                    raise ToolError(f"task_id {task_id} сохранён для роли {recipe['role']!r}, не {role!r}")
                saved_goal = recipe["goal"]
                if not goal.strip():
                    goal = saved_goal
                limits = _limits_from_payload(recipe.get("limits"))
                model = recipe.get("model") if isinstance(recipe.get("model"), str) else model
                worktree = bool(recipe.get("worktree", worktree))
                saved_turns = recipe.get("max_turns")
                if type(saved_turns) is int and saved_turns > 0:
                    base = limits if limits is not None else Limits()
                    if base.steps is None or saved_turns < base.steps:
                        limits = replace(base, steps=saved_turns)
                attempts = int(recipe["attempts"]) + 1
                resume_state = self._load_resume_state(task_id)
        with self._lock:
            if self._spawns_since_wait >= MAX_SPAWNS_PER_CALL:
                raise ToolError(
                    f"лимит порождения: не более {MAX_SPAWNS_PER_CALL} порождений на вызов; сначала wait_children"
                )
            if len(self._live) >= MAX_LIVE_CHILDREN:
                raise ToolError(f"лимит порождения: живое дерево не более {MAX_LIVE_CHILDREN} детей")
            # max_children limits a single concurrent batch (pending until wait_children).
            if self._limits.max_children is not None and len(self._pending) >= self._limits.max_children:
                raise ToolError(f"лимит порождения: одновременно не более {self._limits.max_children} детей; сначала wait_children")
            self._counter += 1
            self._spawn_attempts += 1
            self._spawns_since_wait += 1
            child_id = f"{self._owner}.{self._counter}"
            self._live.add(child_id)
            if not background:
                self._pending.append((child_id, role, goal))
            if limits is not None:
                self._child_limits[child_id] = limits
            if model is not None:
                self._child_models[child_id] = model
            if worktree:
                self._child_worktrees[child_id] = True
            if task_id is not None:
                self._child_tasks[child_id] = task_id
                self._child_recipes[child_id] = {
                    "task_id": task_id, "role": role, "goal": goal,
                    "limits": limits, "model": model, "worktree": worktree, "attempts": attempts,
                }
            self._child_resume[child_id] = resume_state
        if task_id is not None:
            self._save_recipe(task_id, role, goal, limits=limits, model=model, worktree=worktree,
                              attempts=attempts, status="spawned")
        if background:
            thread = threading.Thread(
                target=self._background_run,
                args=(child_id, role, goal),
                name=f"harness-child-{child_id}",
                daemon=True,
            )
            with self._lock:
                self._background_threads[child_id] = thread
            thread.start()
            text = (f"ребёнок {child_id} ({role}) запущен в фоне; управление возвращено, "
                    "итог придёт событием background-result; wait_children ждёт всех")
        else:
            text = f"ребёнок {child_id} ({role}) создан; результат — после wait_children"
        if recipe is not None:
            text += f"; сессия возобновлена по task id {task_id} (попытка {attempts})"
        return text

    def _background_run(self, child_id: str, role: str, goal: str) -> None:
        try:
            if self._is_stopped(child_id):
                report = ChildReport(child_id, role, "отменено до запуска", True, "stopped")
            else:
                with self._background_slots:
                    self._run_batch([(child_id, role, goal)],
                                    {child_id: self._child_limits[child_id]} if child_id in self._child_limits else {},
                                    {child_id: self._child_models[child_id]} if child_id in self._child_models else {},
                                    {child_id: True} if self._child_worktrees.get(child_id) else {},
                                    cycle_reserved=False)
                report = self._results.get(child_id)
                if report is None:
                    report = ChildReport(child_id, role, "фон завершился без отчёта", True, "crash")
        except ToolError as exc:
            report = ChildReport(child_id, role, f"фоновый ребёнок не запущен: {exc}", True, "crash")
        except Exception as exc:  # noqa: BLE001 — падение фонового ребёнка не валит родителя
            report = ChildReport(child_id, role, f"ребёнок упал: {type(exc).__name__}", True, "crash")
        self._finalize(child_id, report)
        with self._lock:
            report = self._results.get(child_id, report)
        if self._on_background_result is not None:
            try:
                self._on_background_result(report)
            except Exception:  # noqa: BLE001 — событие не должно ронять фоновый поток
                pass

    def child_status(self, child_id: str) -> dict[str, Any]:
        with self._lock:
            if child_id in self._results:
                r = self._results[child_id]
                state = "completed" if r.stop_reason == "finish" and not r.partial else (
                    "stopped" if r.stop_reason == "stopped" else ("partial" if r.partial else "failed")
                )
                return {"child_id": child_id, "role": r.role, "state": state, "summary": r.summary, "stop_reason": r.stop_reason}
            if child_id in self._background_threads:
                thread = self._background_threads[child_id]
                if thread.is_alive():
                    return {"child_id": child_id, "state": "running"}
            for cid, role, goal in self._pending:
                if cid == child_id:
                    return {"child_id": cid, "role": role, "state": "pending", "goal": goal}
        return {"child_id": child_id, "state": "unknown"}

    def cancel_child(self, child_id: str) -> bool:
        with self._lock:
            for idx, (cid, role, _) in enumerate(self._pending):
                if cid == child_id:
                    self._pending.pop(idx)
                    self._child_limits.pop(cid, None)
                    self._child_models.pop(cid, None)
                    self._child_worktrees.pop(cid, None)
                    self._child_tasks.pop(cid, None)
                    self._child_resume.pop(cid, None)
                    self._cancelled_ids.add(cid)
                    self._live.discard(cid)
                    self._results[cid] = ChildReport(cid, role, "отменено родителем", True, "stopped")
                    return True
            if child_id in self._background_threads:
                # A running thread cannot be killed safely; the flag makes the final report "stopped".
                self._cancelled_ids.add(child_id)
                return True
        return False

    def wait_child(self, child_id: str) -> str:
        with self._lock:
            self._spawns_since_wait = 0
            thread = self._background_threads.get(child_id)
            if thread is not None:
                already = child_id in self._reported_background
            else:
                already = False
            if child_id in self._results and thread is None:
                r = self._results[child_id]
                return _format_report(r)
            idx = next((i for i, (cid, _, _) in enumerate(self._pending) if cid == child_id), None)
            if idx is None and thread is None:
                return f"ребёнок {child_id} не найден"
            item = None
            if idx is not None:
                item = self._pending.pop(idx)
                lim = self._child_limits.pop(child_id, None)
                model = self._child_models.pop(child_id, None)
                wt = self._child_worktrees.pop(child_id, False)
        if item is not None:
            return self._run_batch([item], {child_id: lim} if lim else {}, {child_id: model} if model else {},
                                  {child_id: wt} if wt else {})
        thread.join()
        with self._lock:
            r = self._results.get(child_id)
            if r is not None:
                self._reported_background.add(child_id)
            else:
                return f"ребёнок {child_id} завершился без отчёта"
        return _format_report(r) + ("; итог уже был доставлен событием" if already else "")

    def state(self) -> dict[str, Any]:
        """Снимок для чекпоинта: счётчик меток и очередь ещё не запущенных детей."""
        with self._lock:
            snapshot: dict[str, Any] = {"schema_version": 1, "kind": "local", "counter": self._counter,
                                        "queue": [[cid, role, goal] for cid, role, goal in self._pending]}
            if self._spawn_attempts != self._counter:
                snapshot["spawn_attempts"] = self._spawn_attempts
            if self._child_limits:
                snapshot["child_limits"] = {cid: asdict(lim) for cid, lim in self._child_limits.items()}
            return snapshot

    def restore(self, state: dict[str, Any] | None) -> None:
        """Чужой, повреждённый или неизвестной версии снимок молча игнорируется."""
        if not isinstance(state, dict) or state.get("kind") != "local" or state.get("schema_version") != 1:
            return
        counter, queue = state.get("counter"), state.get("queue")
        if type(counter) is not int or counter < 0 or not isinstance(queue, list):
            return
        raw_attempts = state.get("spawn_attempts")
        if raw_attempts is not None and (type(raw_attempts) is not int or raw_attempts < 0):
            return
        items = [tuple(i) for i in queue if isinstance(i, (list, tuple)) and len(i) == 3 and all(isinstance(x, str) for x in i)]
        if len(items) != len(queue) or any(not self._registry.has(role) or not self._registry.get(role).spawnable for _, role, _ in items):
            return
        child_limits = _parse_child_limits(state.get("child_limits"), {cid for cid, _, _ in items})
        if child_limits is None:
            return
        with self._lock:
            self._counter, self._pending, self._child_limits = counter, items, child_limits  # type: ignore[assignment]
            self._spawn_attempts = raw_attempts if raw_attempts is not None else len(items)
            self._live = {cid for cid, _, _ in items}
            self._spawns_since_wait = len(items)

    def wait_children(self) -> str:
        with self._lock:
            self._spawns_since_wait = 0
            unreported = set(self._background_threads) - self._reported_background
            if not self._pending and not unreported:
                return "детей нет"
            if not self._pending and not any(self._background_threads[cid].is_alive() for cid in unreported):
                # Everything already finished: consumer still gets the results once.
                lines = []
                for cid in sorted(unreported, key=_child_order):
                    r = self._results.get(cid)
                    if r is not None:
                        lines.append(_format_report(r))
                        self._reported_background.add(cid)
                return "\n".join(lines) if lines else "детей нет"
            if self._pending and self._budget is not None and not self._budget.reserve_cycle(self._limits.cycles):
                raise ToolError("cycles_exhausted: нет свободного цикла review→fix")
            batch, self._pending = self._pending, []
            limits_by_id, self._child_limits = self._child_limits, {}
            models_by_id, self._child_models = self._child_models, {}
            worktrees_by_id, self._child_worktrees = self._child_worktrees, {}
            bg_ids = sorted(unreported, key=_child_order)
        lines = []
        if batch:
            text = self._run_batch(batch, limits_by_id, models_by_id, worktrees_by_id, cycle_reserved=True)
            if text:
                lines.append(text)
        for cid in bg_ids:
            with self._lock:
                thread = self._background_threads.get(cid)
            if thread is not None:
                thread.join()
            with self._lock:
                r = self._results.get(cid)
                if r is not None:
                    lines.append(_format_report(r))
                    self._reported_background.add(cid)
        return "\n".join(lines)

    def _finalize(self, child_id: str, report: ChildReport) -> None:
        with self._lock:
            if child_id in self._cancelled_ids:
                report = ChildReport(child_id, report.role, "отменено родителем", True, "stopped")
            self._results[child_id] = report
            self._live.discard(child_id)
            self._child_tasks.pop(child_id, None)
            self._child_resume.pop(child_id, None)
            recipe = self._child_recipes.pop(child_id, None)
        if recipe is not None:
            task_id = recipe["task_id"]
            status = ("completed" if report.stop_reason == "finish" and not report.partial
                      else "partial" if report.partial else "failed")
            self._save_recipe(task_id, str(recipe["role"]), str(recipe["goal"]),
                              limits=recipe["limits"], model=recipe["model"], worktree=bool(recipe["worktree"]),
                              attempts=int(recipe["attempts"]), status=status,
                              summary=report.summary, partial=report.partial, stop_reason=report.stop_reason)
            self._save_resume_state(task_id, report)

    def _run_batch(
        self,
        batch: list[tuple[str, str, str]],
        limits_by_id: dict[str, Limits],
        models_by_id: dict[str, str],
        worktrees_by_id: dict[str, bool],
        *,
        cycle_reserved: bool = False,
    ) -> str:
        if not cycle_reserved and self._budget is not None and not self._budget.reserve_cycle(self._limits.cycles):
            raise ToolError("cycles_exhausted: нет свободного цикла review→fix")
        results: dict[str, ChildReport] = {}
        slots = threading.BoundedSemaphore(MAX_PARALLEL_CHILDREN)

        def work(child_id: str, role: str, goal: str) -> None:
            try:
                kwargs: dict[str, Any] = {"limits": limits_by_id.get(child_id)}
                if child_id in models_by_id:
                    kwargs["per_invocation_model"] = models_by_id[child_id]
                if worktrees_by_id.get(child_id):
                    kwargs["worktree"] = True
                if child_id in self._child_tasks:
                    kwargs["task_id"] = self._child_tasks[child_id]
                resume_state = self._child_resume.pop(child_id, None)
                if resume_state is not None:
                    kwargs["resume_state"] = resume_state
                results[child_id] = self._runner(
                    child_id, role, goal, self._depth + 1,
                    child_rights(role, self._rights, registry=self._registry),
                    **kwargs,
                )
            except Exception as exc:  # noqa: BLE001 — падение ребёнка не валит родителя
                results[child_id] = ChildReport(child_id, role, f"ребёнок упал: {type(exc).__name__}", True, "crash")

        started: list[threading.Thread] = []

        def join_readers() -> None:
            for thread in started:
                thread.join()
            started.clear()

        def run_in_slot(child_id: str, role: str, goal: str) -> None:
            try:
                if not self._is_stopped(child_id):
                    work(child_id, role, goal)
            finally:
                slots.release()

        try:
            for item in batch:
                child_id, _, _ = item
                if self._is_stopped():
                    break
                if self._is_stopped(child_id):
                    continue
                is_writer = "write" in child_rights(item[1], self._rights, registry=self._registry)
                if is_writer and not worktrees_by_id.get(child_id):
                    # The full read/modify/write sequence owns the shared workspace.
                    join_readers()
                    if not self._is_stopped(child_id):
                        work(*item)
                    continue
                while not self._is_stopped(child_id):
                    if not slots.acquire(timeout=0.05):
                        continue
                    try:
                        thread = threading.Thread(target=run_in_slot, args=item, daemon=True)
                        thread.start()
                    except BaseException:
                        slots.release()
                        raise
                    started.append(thread)
                    break
        finally:
            join_readers()
            if self._budget is not None:
                self._budget.settle_cycle()
        for child_id, role, _ in batch:
            results.setdefault(child_id, ChildReport(child_id, role, "остановлено до запуска", True, "stopped"))
        for child_id, report in results.items():
            self._finalize(child_id, report)
        lines = []
        for child_id, _, _ in batch:
            r = self._results[child_id]
            lines.append(_format_report(r))
        return "\n".join(lines)


def _child_order(child_id: str) -> tuple[int, str]:
    tail = child_id.rsplit(".", 1)[-1]
    return (int(tail), child_id) if tail.isdigit() else (10**9, child_id)


def _limits_payload(limits: Limits | None) -> dict[str, Any] | None:
    """S134-18: only spawn-time physical limits are part of a recipe."""
    if limits is None:
        return None
    return {
        "steps": limits.steps,
        "seconds": limits.seconds,
        "cycles": limits.cycles,
    }


def _limits_from_payload(raw: object) -> Limits | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"steps", "seconds", "cycles"}:
        raise ToolError("рецепт субагент-сессии: некорректные limits")
    clean: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key == "steps":
            if type(value) is not int or value <= 0:
                raise ToolError("рецепт субагент-сессии: некорректный steps")
        elif not finite_limit(value) or value <= 0:
            raise ToolError(f"рецепт субагент-сессии: некорректный {key}")
        clean[key] = value
    return Limits(**clean)


_LIMITS_FIELDS = {"steps", "minutes", "usd", "hard_usd", "max_children", "max_depth", "tokens", "seconds", "cycles",
                  "protocol_errors", "repeated_actions", "no_progress_steps"}
# S135-17 / S139-11: cycle-guard thresholds share the configured ranges; a snapshot
# outside them cannot have come from config, so the whole snapshot is ignored.
_LIMITS_RANGES = {"repeated_actions": (2, 10), "no_progress_steps": (3, 40)}


def _parse_child_limits(raw: object, known_ids: set[str]) -> dict[str, Limits] | None:
    """Лимиты детей из чекпоинта. Нет ключа — пусто; повреждённый — None (снимок игнорируется).

    `tokens` остаётся допустимым ключом: A20 закрывает только входные поверхности (конфиг,
    spawn-команда), а снимок сессии обязан восстанавливаться с теми лимитами, с которыми был записан."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    result: dict[str, Limits] = {}
    for cid, value in raw.items():
        if not isinstance(cid, str) or cid not in known_ids or not isinstance(value, dict):
            return None
        if set(value) - _LIMITS_FIELDS:
            return None
        clean: dict[str, Any] = {}
        for key, item in value.items():
            if item is None:
                continue
            if key == "max_depth":
                if type(item) is not int or item <= 0:
                    return None
            elif key == "protocol_errors":
                if type(item) is not int or item < 1:
                    return None
            elif key in _LIMITS_RANGES:
                low, high = _LIMITS_RANGES[key]
                if type(item) is not int or not low <= item <= high:
                    return None
            elif not finite_limit(item) or item <= 0:
                return None
            clean[key] = item
        result[cid] = Limits(**clean)
    return result
