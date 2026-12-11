"""Порождение агентов (контракт, раздел 5): права, глубина, число детей (T-33)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from harness.limits import Budget, Limits, finite_limit
from harness.port import ToolError
from harness.stop import CancelToken
from harness.subagent_registry import BUILTIN_CORE_TOOLS, RoleNotFoundError, SubagentRegistry, default_registry

ALWAYS = frozenset({"jev_ask", "finish"})
ROLES = BUILTIN_CORE_TOOLS
MAX_PARALLEL_CHILDREN = 4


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


class ChildStrategy(Protocol):
    """Как агент порождает детей: локальные потоки (`ChildManager`) или серверные задачи (`ServerChildren`)."""

    def spawn(self, role: str, goal: str) -> str: ...

    def wait_children(self) -> str: ...

    def child_status(self, child_id: str) -> dict[str, Any]: ...

    def cancel_child(self, child_id: str) -> bool: ...

    def wait_child(self, child_id: str) -> str: ...

    def state(self) -> dict[str, Any]: ...

    def restore(self, state: dict[str, Any] | None) -> None: ...


Runner = Callable[..., ChildReport]  # (child_id, role, goal, depth, rights, *, limits=None)


class ChildManager:
    """`wait_children` выделяет писателям отдельные ходы, остальные дети могут идти одновременно."""

    def __init__(self, runner: Runner, limits: Limits, *, depth: int, parent_rights: frozenset[str], owner: str = "root",
                 budget: Budget | None = None, cancel: CancelToken | None = None,
                 should_stop: Callable[[], bool] | None = None,
                 registry: SubagentRegistry | None = None) -> None:
        self._runner, self._limits, self._depth = runner, limits, depth
        self._rights, self._owner, self._budget = parent_rights, owner, budget
        self._cancel = cancel
        self._should_stop = should_stop
        self._registry = registry or default_registry()
        self._pending: list[tuple[str, str, str]] = []
        self._child_limits: dict[str, Limits] = {}
        self._child_models: dict[str, str] = {}
        self._child_worktrees: dict[str, bool] = {}
        self._results: dict[str, ChildReport] = {}
        self._cancelled_ids: set[str] = set()
        self._counter = 0
        self._spawn_attempts = 0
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

    def spawn(self, role: str, goal: str, *, limits: Limits | None = None,
              model: str | None = None, worktree: bool = False) -> str:
        try:
            spec = self._registry.get(role)
        except RoleNotFoundError:
            spec = None
        if spec is None or not spec.spawnable:
            avail = ", ".join(s.name for s in self._registry.list_spawnable())
            raise ToolError(f"неизвестная роль {role!r}; доступны: {avail}")
        if self._depth + 1 > self._limits.max_depth:
            raise ToolError(f"лимит порождения: глубина вложенности {self._limits.max_depth} достигнута")
        with self._lock:
            # max_children limits a single concurrent batch (pending until wait_children).
            if self._limits.max_children is not None and len(self._pending) >= self._limits.max_children:
                raise ToolError(f"лимит порождения: одновременно не более {self._limits.max_children} детей; сначала wait_children")
            self._counter += 1
            self._spawn_attempts += 1
            child_id = f"{self._owner}.{self._counter}"
            self._pending.append((child_id, role, goal))
            if limits is not None:
                self._child_limits[child_id] = limits
            if model is not None:
                self._child_models[child_id] = model
            if worktree:
                self._child_worktrees[child_id] = True
        return f"ребёнок {child_id} ({role}) создан; результат — после wait_children"

    def child_status(self, child_id: str) -> dict[str, Any]:
        with self._lock:
            if child_id in self._results:
                r = self._results[child_id]
                state = "completed" if r.stop_reason == "finish" and not r.partial else (
                    "stopped" if r.stop_reason == "stopped" else ("partial" if r.partial else "failed")
                )
                return {"child_id": child_id, "role": r.role, "state": state, "summary": r.summary, "stop_reason": r.stop_reason}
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
                    self._cancelled_ids.add(cid)
                    self._results[cid] = ChildReport(cid, role, "отменено родителем", True, "stopped")
                    return True
        return False

    def wait_child(self, child_id: str) -> str:
        with self._lock:
            if child_id in self._results:
                r = self._results[child_id]
                return f"{r.child_id} ({r.role}){' [partial]' if r.partial else ''}: {r.summary}"
            idx = next((i for i, (cid, _, _) in enumerate(self._pending) if cid == child_id), None)
            if idx is None:
                return f"ребёнок {child_id} не найден"
            item = self._pending.pop(idx)
            lim = self._child_limits.pop(child_id, None)
            model = self._child_models.pop(child_id, None)
            wt = self._child_worktrees.pop(child_id, False)
        return self._run_batch([item], {child_id: lim} if lim else {}, {child_id: model} if model else {}, {child_id: wt} if wt else {})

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

    def wait_children(self) -> str:
        with self._lock:
            if not self._pending:
                return "детей нет"
            if self._budget is not None and not self._budget.reserve_cycle(self._limits.cycles):
                raise ToolError("cycles_exhausted: нет свободного цикла review→fix")
            batch, self._pending = self._pending, []
            limits_by_id, self._child_limits = self._child_limits, {}
            models_by_id, self._child_models = self._child_models, {}
            worktrees_by_id, self._child_worktrees = self._child_worktrees, {}
        return self._run_batch(batch, limits_by_id, models_by_id, worktrees_by_id, cycle_reserved=True)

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
        with self._lock:
            self._results.update(results)
        lines = []
        for child_id, _, _ in batch:
            r = results[child_id]
            lines.append(f"{r.child_id} ({r.role}){' [partial]' if r.partial else ''}: {r.summary}")
        return "\n".join(lines)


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
