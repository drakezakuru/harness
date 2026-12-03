"""Порождение агентов (контракт, раздел 5): права, глубина, число детей (T-33)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from harness.limits import Budget, Limits, finite_limit
from harness.port import ToolError
from harness.stop import CancelToken
from harness.subagent_registry import RoleNotFoundError, SubagentRegistry, default_registry

ALWAYS = frozenset({"jev_ask", "finish"})
READ_ONLY = frozenset({"read", "search_files", "browser_open", "browser_screenshot", "web_search", "web_fetch"})
ROLES: dict[str, frozenset[str]] = {
    "researcher": READ_ONLY | ALWAYS,
    "browser": frozenset({"browser_open", "browser_click", "browser_type", "browser_screenshot", "web_fetch"}) | ALWAYS,
    "coder": frozenset({"read", "write", "search_files", "web_search", "web_fetch"}) | ALWAYS,
    "lead": frozenset({"read", "write", "search_files", "browser_open", "browser_click", "browser_type", "browser_screenshot",
                       "web_search", "web_fetch", "spawn", "wait_children"}) | ALWAYS,
}


def child_rights(role: str, parent_allowed: frozenset[str], *, registry: SubagentRegistry | None = None) -> frozenset[str]:
    """Права ребёнка — пересечение роли и прав родителя, не расширение. Порождать дети не могут."""
    base = ROLES[role] if role in ROLES else (registry or default_registry()).get(role).tools
    return ((base & parent_allowed) - {"spawn", "wait_children", "ask_user"}) | ALWAYS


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
        self._counter = 0
        self._spawn_attempts = 0
        self._lock = threading.Lock()

    def _is_stopped(self) -> bool:
        if self._cancel is not None and self._cancel.is_set:
            return True
        if self._should_stop is not None:
            try:
                return bool(self._should_stop())
            except Exception:  # noqa: BLE001 — fail closed on stop check error
                return True
        return False

    def spawn(self, role: str, goal: str, *, limits: Limits | None = None) -> str:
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
        return f"ребёнок {child_id} ({role}) создан; результат — после wait_children"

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
        results: dict[str, ChildReport] = {}

        def work(child_id: str, role: str, goal: str) -> None:
            try:
                results[child_id] = self._runner(
                    child_id, role, goal, self._depth + 1,
                    child_rights(role, self._rights, registry=self._registry),
                    limits=limits_by_id.get(child_id),
                )
            except Exception as exc:  # noqa: BLE001 — падение ребёнка не валит родителя
                results[child_id] = ChildReport(child_id, role, f"ребёнок упал: {type(exc).__name__}", True, "crash")

        started: list[threading.Thread] = []

        def join_readers() -> None:
            for thread in started:
                thread.join()
            started.clear()

        try:
            for idx, item in enumerate(batch):
                if self._is_stopped():
                    for rem_id, rem_role, _ in batch[idx:]:
                        results[rem_id] = ChildReport(rem_id, rem_role, "остановлено до запуска", True, "stopped")
                    break
                if "write" in child_rights(item[1], self._rights, registry=self._registry):
                    # A writer's whole read/modify/write sequence owns the shared workspace.
                    join_readers()
                    if self._is_stopped():
                        for rem_id, rem_role, _ in batch[idx:]:
                            results[rem_id] = ChildReport(rem_id, rem_role, "остановлено до запуска", True, "stopped")
                        break
                    work(*item)
                    continue
                thread = threading.Thread(target=work, args=item, daemon=True)
                thread.start()
                started.append(thread)
        finally:
            join_readers()
            if self._budget is not None:
                self._budget.settle_cycle()
        lines = []
        for child_id, role, _ in batch:
            r = results.get(child_id) or ChildReport(child_id, role, "остановлено", True, "stopped")
            lines.append(f"{r.child_id} ({r.role}){' [partial]' if r.partial else ''}: {r.summary}")
        return "\n".join(lines)


_LIMITS_FIELDS = {"steps", "minutes", "usd", "hard_usd", "max_children", "max_depth", "tokens", "seconds", "cycles"}


def _parse_child_limits(raw: object, known_ids: set[str]) -> dict[str, Limits] | None:
    """Лимиты детей из чекпоинта. Нет ключа — пусто; повреждённый — None (снимок игнорируется)."""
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
            elif not finite_limit(item) or item <= 0:
                return None
            clean[key] = item
        result[cid] = Limits(**clean)
    return result
