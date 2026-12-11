"""Серверные дети (этап 06-B2): ребёнок — настоящая серверная задача, а не локальный поток.

`ServerChildren` — стратегия порождения для корня в серверном режиме: `spawn` сразу создаёт задачу на сервере через
`ChildTransport` (создание на сервере и есть долговечная запись), `wait_children` просит сервер приостановить родителя
(`WaitSuspended`) либо отдаёт готовые итоги. Локальных запускателей здесь нет вовсе. Итоги проецируются в наблюдение
ровно один раз: идентификатор потребления `child_id:result_id` хранится в чекпоинте.

Слияние результатов двух детей, работавших в РАЗНЫХ каталогах от одного неизменяемого входа, — чистая функция
`merge_results`; `materialize_merge` раскладывает результат слияния и конфликтные версии на диск.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from harness.breakage_report import REVIEWER, WATCHDOG, BreakageReporter, action_for
from .children import MAX_LIVE_CHILDREN, MAX_SPAWNS_PER_CALL
from harness.limits import Budget, Limits
from harness.port import ToolError
from harness.subagent_registry import SubagentRegistry, default_registry
from harness.workspace_manifest import (
    ManifestEntry,
    ManifestError,
    parse_entries,
    validate_path,
)

OUTCOMES = ("completed", "partial", "failed", "cancelled")
_STATUS_FOR_OUTCOME = {"completed": "SUCCEEDED", "partial": "SUCCEEDED", "failed": "FAILED", "cancelled": "CANCELLED"}
_NONTERMINAL_STATUSES = frozenset({"PENDING", "STARTING", "RUNNING", "INTERRUPTED", "CANCEL_REQUESTED", "UNKNOWN"})
SUMMARY_LIMIT = 2000
QUIET_OUTCOMES = ("completed", "cancelled")  # успех и намеренная остановка — не поломки; partial/failed — поломки
LOGGER = logging.getLogger(__name__)


# --- транспорт ----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SpawnReceipt:
    child_id: str
    key: str
    role: str
    goal: str
    existing: bool  # True: по этому ключу ребёнок уже был создан; цель/роль — те, что записаны на сервере
    capability_handle: str | None = None  # только в памяти транспорта, не в журнале/чекпоинте


@dataclass(frozen=True)
class ChildOutcome:
    child_id: str
    key: str
    role: str
    terminal: bool
    outcome: str | None  # completed | partial | failed | cancelled; None пока не терминален
    summary: str = ""
    limitations: tuple[str, ...] = ()
    result_id: str | None = None
    attempt_no: int | None = None
    status: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    unknown_usage: bool = False
    usd: float | None = None
    elapsed_s: float = 0.0
    model_profile: str | None = None


@dataclass(frozen=True)
class WaitResult:
    suspended: bool  # True: сервер перевёл родителя в ожидание и отозвал этот запуск — рантайм обязан остановиться
    outcomes: tuple[ChildOutcome, ...] = ()


class ChildTransport(Protocol):
    """Синхронный потокобезопасный мост к серверу (реализует бэкенд)."""

    def spawn(self, key: str, role: str, goal: str) -> SpawnReceipt:
        """Идемпотентно по `key`: тот же ключ — тот же `child_id`, квитанция главнее новой цели (existing=True)."""
        ...

    def wait(self, child_ids: Sequence[str], *, handles: Mapping[str, str] | None = None) -> WaitResult: ...

    def collect(self, child_ids: Sequence[str], *, handles: Mapping[str, str] | None = None) -> tuple[ChildOutcome, ...]:
        """Текущее состояние детей (терминальное или нет); побочных эффектов на стороне харнесса не требуется."""
        ...


class WaitSuspended(Exception):
    """Сервер приостановил родителя в ожидании детей: этот запуск отозван, цикл должен остановиться."""


def consumption_id(outcome: ChildOutcome) -> str:
    """Идентификатор потребления результата: `child_id:result_id`; без result_id — по номеру попытки."""
    tail = outcome.result_id if outcome.result_id else f"a{outcome.attempt_no or 0}"
    return f"{outcome.child_id}:{tail}"


def _aggregate(outcomes: Sequence[ChildOutcome]) -> str:
    done = [o.outcome == "completed" for o in outcomes]
    if all(done):
        return "success"
    if any(done) or any(o.outcome == "partial" for o in outcomes):
        return "partial"
    return "failure"


class ServerChildren:
    """Дети одного родителя как серверные задачи. Реализует `ChildStrategy`."""

    def __init__(self, transport: ChildTransport, limits: Limits, *, depth: int, parent_rights: frozenset[str],
                 owner: str = "root", budget: Budget | None = None,
                 breakage: BreakageReporter | None = None,
                 registry: SubagentRegistry | None = None) -> None:
        self._t, self._limits, self._depth, self._rights, self._owner = transport, limits, depth, parent_rights, owner
        self._budget = budget
        self._breakage = breakage
        self._registry = registry or default_registry()
        self._counter = 0
        self._spawns_since_wait = 0
        self._queue: list[str] = []                    # метки детей, чей итог ещё не потреблён
        self._observed: dict[str, dict[str, str]] = {}  # метка -> {child_id, role, goal}
        self._consumed: set[str] = set()
        self._pending: dict[str, int | None] = {}      # child_id -> последняя известная попытка (ждали, не потребили)
        self._handles: dict[str, str] = {}             # only in memory; never part of state()
        self._waiting: list[str] = []
        self.last_cancel_errors: dict[str, str] = {}
        self._lock = threading.Lock()

    # --- порождение ---
    def spawn(self, role: str, goal: str, *, model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None) -> str:
        if task_id is not None:
            raise ToolError("task_id: возобновление recipe доступно только для локальных детей")
        if self._limits.tokens is not None or self._limits.seconds is not None or self._limits.cycles is not None:
            raise ToolError("physical_tree_budget_unavailable")
        if not self._registry.has(role) or not self._registry.get(role).spawnable:
            avail = ", ".join(s.name for s in self._registry.list_spawnable())
            raise ToolError(f"неизвестная роль {role!r}; доступны: {avail}")
        if self._depth + 1 > self._limits.max_depth:
            raise ToolError(f"лимит порождения: глубина вложенности {self._limits.max_depth} достигнута")
        with self._lock:
            # S139-13: the same explicit guards as local children.
            if self._spawns_since_wait >= MAX_SPAWNS_PER_CALL:
                raise ToolError(
                    f"лимит порождения: не более {MAX_SPAWNS_PER_CALL} порождений на вызов; сначала wait_children"
                )
            if len(self._queue) >= MAX_LIVE_CHILDREN:
                raise ToolError(f"лимит порождения: живое дерево не более {MAX_LIVE_CHILDREN} детей")
            if self._limits.max_children is not None and len(self._queue) >= self._limits.max_children:
                raise ToolError(f"лимит порождения: одновременно не более {self._limits.max_children} детей; сначала wait_children")
            label = f"{self._owner}.{self._counter + 1}"
            try:
                receipt = self._t.spawn(label, role, goal)
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001 — сервер не создал ребёнка: счётчик не двигаем, повтор даст тот же ключ
                raise ToolError(f"сервер не создал ребёнка: {type(exc).__name__}") from None
            self._counter += 1
            self._spawns_since_wait += 1
            self._observed[label] = {"child_id": receipt.child_id, "role": receipt.role, "goal": receipt.goal}
            if receipt.capability_handle is not None:
                self._handles[receipt.child_id] = receipt.capability_handle
            self._queue.append(label)
        text = f"ребёнок {label} ({receipt.role}) создан на сервере, id {receipt.child_id}; результат — после wait_children"
        if receipt.existing and receipt.goal != goal:
            text += "; задача с этим ключом уже была создана раньше — прежняя цель остаётся в силе"
        if background:
            text += "; серверный ребёнок уже асинхронен — событие background-result не требуется"
        return text

    def child_status(self, child_id: str) -> dict[str, Any]:
        with self._lock:
            handle_args = self._handle_args([child_id]) if child_id in self._handles else {}
        try:
            outcomes = self._t.collect((child_id,), **handle_args)
        except Exception:  # noqa: BLE001
            return {"child_id": child_id, "state": "unknown"}
        if not outcomes:
            return {"child_id": child_id, "state": "unknown"}
        o = outcomes[0]
        return {
            "child_id": o.child_id,
            "role": o.role,
            "state": o.outcome or (o.status or "unknown").lower(),
            "terminal": o.terminal,
            "summary": o.summary,
        }

    def cancel_child(self, child_id: str) -> bool:
        cancel_fn = getattr(self._t, "cancel", None)
        if not callable(cancel_fn):
            return False
        with self._lock:
            handle_args = self._handle_args([child_id]) if child_id in self._handles else {}
        try:
            cancel_fn((child_id,), **handle_args)
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_cancel_errors[child_id] = type(exc).__name__
            return False

    def wait_child(self, child_id: str) -> str:
        with self._lock:
            self._spawns_since_wait = 0
        return self._wait([child_id])

    # --- ожидание ---
    def _unconsumed_ids(self) -> list[str]:
        return [self._observed[label]["child_id"] for label in self._queue]

    def _handle_args(self, ids: list[str]) -> dict[str, dict[str, str]]:
        # Called under the lock. A fresh bridge can reissue handles for restored IDs.
        return {"handles": {cid: self._handles[cid] for cid in ids}} if ids and all(cid in self._handles for cid in ids) else {}

    def wait_children(self) -> str:
        with self._lock:
            self._spawns_since_wait = 0
            ids = self._unconsumed_ids()
        if not ids:
            return "детей нет"
        return self._wait(ids)

    def _wait(self, ids: list[str]) -> str:
        with self._lock:
            for cid in ids:
                self._pending.setdefault(cid, None)
            handle_args = self._handle_args(ids)
        try:
            result = self._t.wait(tuple(ids), **handle_args)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"сервер не ответил на ожидание детей: {type(exc).__name__}") from None
        if result.suspended:
            with self._lock:
                self._waiting = list(ids)
                self._note_attempts(result.outcomes)
            raise WaitSuspended("сервер приостановил родителя до завершения детей")
        return self._project(result.outcomes)

    def resume_wait(self) -> str | None:
        """После resume: если запуск был приостановлен в ожидании — собрать итоги (или снова ждать). Ровно один раз."""
        with self._lock:
            known = set(self._unconsumed_ids())
            ids = [cid for cid in self._waiting if cid in known]
            if not ids:
                self._waiting = []
                return None
            handle_args = self._handle_args(ids)
        try:
            now = {o.child_id: o for o in self._t.collect(tuple(ids), **handle_args)}
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"сервер не отдал состояние детей: {type(exc).__name__}") from None
        with self._lock:
            self._note_attempts(tuple(now.values()))
            ready = all(cid in now and self._status(now[cid]) in _STATUS_FOR_OUTCOME.values() for cid in ids)
        if ready:
            return self._project(tuple(now[cid] for cid in ids))
        return self._wait(ids)

    # --- проекция ---
    def _note_attempts(self, outcomes: Sequence[ChildOutcome]) -> None:
        """Под замком. Запомнить текущую попытку ожидаемого ребёнка (только вперёд)."""
        for o in outcomes:
            if o.child_id in self._pending and o.attempt_no is not None:
                old = self._pending[o.child_id]
                if old is None or o.attempt_no > old:
                    self._pending[o.child_id] = o.attempt_no

    def _status(self, o: ChildOutcome) -> str:
        """Под замком: противоречивое или устаревшее наблюдение не завершает ожидание.

        Явный `status` требует подтверждения (L10). Его отсутствие (`None`, legacy-вызовы
        стороны master) означает доверие терминальному `outcome` — так живой отчёт о поломке
        ребёнка не теряется, а не confirmed-наблюждение по-прежнему маскируется в UNKNOWN.
        """
        known_attempt = self._pending.get(o.child_id)
        if known_attempt is not None and (o.attempt_no is None or o.attempt_no < known_attempt):
            return "UNKNOWN"
        if o.terminal:
            if o.status is None:
                return _STATUS_FOR_OUTCOME.get(o.outcome, "UNKNOWN") if o.outcome is not None else "UNKNOWN"
            if o.outcome is not None and _STATUS_FOR_OUTCOME.get(o.outcome) == o.status:
                return o.status
        elif o.outcome is None and o.status in _NONTERMINAL_STATUSES:
            return o.status
        return "UNKNOWN"

    def _project(self, outcomes: Sequence[ChildOutcome]) -> str:
        """Превратить итоги в наблюдение. Терминальный итог потребляется один раз; уже потреблённый — пропускается.

        failed/partial ребёнок — это поломка надзирателя/ревьюера: она обязана стать actionable
        отчётом, а не тихой строкой журнала. Уведомление уходит вне блокировки ``self._lock``.
        """
        reporter = self._breakage
        bad: list[tuple[str, ChildOutcome]] = []
        with self._lock:
            self._note_attempts(outcomes)
            by_id = {o.child_id: o for o in outcomes}
            done: list[str] = []
            pending: list[str] = []
            taken: list[ChildOutcome] = []
            for label in list(self._queue):
                info = self._observed[label]
                cid, o = info["child_id"], by_id.get(info["child_id"])
                status = "UNKNOWN" if o is None else self._status(o)
                if o is None or status not in _STATUS_FOR_OUTCOME.values():
                    pending.append(f"{label} ({info['role']}): {status}")
                    continue
                self._queue.remove(label)
                self._pending.pop(cid, None)
                self._handles.pop(cid, None)
                if cid in self._waiting:
                    self._waiting.remove(cid)
                if consumption_id(o) in self._consumed:
                    continue  # уже проецировался (повторный resume): второй раз не показываем
                self._consumed.add(consumption_id(o))
                taken.append(o)
                if reporter is not None and o.outcome not in QUIET_OUTCOMES:
                    bad.append((info["role"], o))
                tag = {"completed": "", "partial": " [partial]", "cancelled": " [cancelled]"}.get(o.outcome or "", " [failed]")
                profile_note = f" [{o.model_profile}]" if o.model_profile else ""
                usage_note = (
                    f" ({o.tokens_in + o.tokens_out} tok)"
                    if (o.tokens_in or o.tokens_out)
                    else (" (расход неизвестен)" if o.unknown_usage else "")
                )
                text = f"{label} ({info['role']}){profile_note}{tag}{usage_note}: {o.summary[:SUMMARY_LIMIT]}"
                if o.limitations:
                    text += f" (ограничения: {'; '.join(o.limitations)})"
                done.append(text)
            if not taken:
                result = "результатов пока нет:\n" + "\n".join(pending) if pending else "результаты детей уже учтены ранее"
            else:
                if self._budget is not None:
                    self._budget.add_cycle()  # один потреблённый итог детей = цикл review→fix
                    for o in taken:
                        if o.tokens_in > 0 or o.tokens_out > 0:
                            self._budget.add_tokens(o.tokens_in, o.tokens_out)
                        if o.unknown_usage:
                            self._budget.note_unknown()
                        if o.usd is not None and o.usd > 0:
                            self._budget.add_usd(o.usd)
                result = "\n".join(done + pending + [f"итог детей: {_aggregate(taken)}"])
        if reporter is not None:
            for role, o in bad:
                source = REVIEWER if role == "reviewer" else WATCHDOG
                reporter.report(source, o.outcome or "failed", o.summary, action_for(o.outcome or ""),
                                agent=self._owner, key=consumption_id(o))
        return result

    def cancel_children(self, child_ids: Sequence[str] | None = None) -> list[str]:
        """Отменить активных серверных детей (если транспорт поддерживает `cancel`)."""
        cancel_fn = getattr(self._t, "cancel", None)
        if not callable(cancel_fn):
            return []
        with self._lock:
            targets = list(child_ids) if child_ids is not None else [
                self._observed[label]["child_id"] for label in self._queue if label in self._observed
            ]
        cancelled: list[str] = []
        errors: dict[str, str] = {}
        for cid in targets:
            try:
                cancel_fn(cid)
                cancelled.append(cid)
            except Exception as exc:  # noqa: BLE001 — не скрываем сбой отмены; продолжаем отменять остальных
                err = f"{type(exc).__name__}: {exc}"
                errors[cid] = err
                LOGGER.warning("Не удалось отменить серверного ребёнка %s: %s", cid, err)
        self.last_cancel_errors = errors
        if errors and self._breakage is not None:
            summary = "; ".join(f"{cid}: {msg}" for cid, msg in errors.items())
            self._breakage.report(
                WATCHDOG, "failed", f"ошибка отмены серверных детей: {summary}",
                "проверьте статус дочерних задач на сервере", agent=self._owner,
                key=f"cancel_children:{','.join(sorted(errors))}",
            )
        return cancelled

    # --- чекпоинт ---
    def state(self) -> dict[str, Any]:
        with self._lock:
            return {"schema_version": 1, "kind": "server", "counter": self._counter, "queue": list(self._queue),
                    "observed": {k: dict(v) for k, v in self._observed.items()}, "consumed": sorted(self._consumed),
                    "pending_attempts": dict(self._pending), "waiting": list(self._waiting)}

    def restore(self, state: dict[str, Any] | None) -> None:
        """Чужой, повреждённый или неизвестной версии снимок молча игнорируется (состояние остаётся прежним)."""
        parsed = _parse_state(state)
        if parsed is None:
            return
        with self._lock:
            (self._counter, self._queue, self._observed, self._consumed, self._pending, self._waiting) = parsed
            self._handles.clear()


def _parse_state(state: object) -> tuple[int, list[str], dict[str, dict[str, str]], set[str], dict[str, int | None], list[str]] | None:
    if not isinstance(state, dict) or state.get("kind") != "server" or state.get("schema_version") != 1:
        return None
    counter, queue, observed = state.get("counter"), state.get("queue"), state.get("observed")
    consumed, pending, waiting = state.get("consumed"), state.get("pending_attempts"), state.get("waiting")
    if type(counter) is not int or counter < 0 or not isinstance(observed, dict) or not isinstance(pending, dict):
        return None
    if not all(isinstance(x, list) and all(isinstance(i, str) for i in x) for x in (queue, consumed, waiting)):
        return None
    clean: dict[str, dict[str, str]] = {}
    for label, info in observed.items():
        if not isinstance(info, dict) or not all(isinstance(info.get(k), str) for k in ("child_id", "role", "goal")):
            return None
        clean[label] = {k: info[k] for k in ("child_id", "role", "goal")}
    if any(label not in clean for label in queue):
        return None
    if not all(isinstance(k, str) and (v is None or type(v) is int) for k, v in pending.items()):
        return None
    return counter, list(queue), clean, set(consumed), dict(pending), list(waiting)


# --- слияние результатов детей --------------------------------------------------------------------------

@dataclass(frozen=True)
class PartResult:
    label: str
    files: tuple[ManifestEntry, ...]   # то, что вернул compute_result ребёнка: изменённые/новые файлы
    deleted: tuple[str, ...] = ()      # удалённые пути относительно общего входа


@dataclass(frozen=True)
class MergeEntry:
    path: str
    sha256: str
    size: int
    mode: int
    source: str


@dataclass(frozen=True)
class MergeSide:
    source: str
    action: str            # edit | delete
    sha256: str | None


@dataclass(frozen=True)
class MergeConflict:
    path: str
    kind: str              # both_modified | delete_vs_edit
    sides: tuple[MergeSide, ...]


@dataclass(frozen=True)
class MergeManifest:
    entries: tuple[MergeEntry, ...]
    deleted: tuple[str, ...]
    conflicts: tuple[MergeConflict, ...]
    digest: str


def _merge_digest(entries: Sequence[MergeEntry], deleted: Sequence[str], conflicts: Sequence[MergeConflict]) -> str:
    body = {"entries": [[e.path, e.sha256, e.size, e.mode, e.source] for e in entries], "deleted": list(deleted),
            "conflicts": [[c.path, c.kind, [[s.source, s.action, s.sha256] for s in c.sides]] for c in conflicts]}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def merge_results(base: Sequence[ManifestEntry], parts: Sequence[PartResult]) -> MergeManifest:
    """Трёхстороннее слияние: общий вход `base` и правки частей. Порядок `parts` на результат не влияет."""
    try:
        parse_entries(base)
    except ManifestError:
        raise ValueError("invalid_base_manifest") from None
    labels = [p.label for p in parts]
    if len(set(labels)) != len(labels):
        raise ValueError("duplicate_part_label")
    touched: dict[str, list[tuple[str, ManifestEntry | None]]] = {}  # путь -> [(источник, запись | None = удаление)]
    for part in sorted(parts, key=lambda p: p.label):
        files = parse_entries(part.files)
        deleted = sorted({validate_path(d) for d in part.deleted})
        if {f.path for f in files} & set(deleted):
            raise ValueError("path_edited_and_deleted")
        for f in files:
            touched.setdefault(f.path, []).append((part.label, f))
        for d in deleted:
            touched.setdefault(d, []).append((part.label, None))
    entries: list[MergeEntry] = []
    deleted_out: list[str] = []
    conflicts: list[MergeConflict] = []
    for path in sorted(touched):
        sides = sorted(touched[path], key=lambda s: s[0])
        outcomes = {None if e is None else (e.sha256, e.mode) for _, e in sides}
        if len(outcomes) == 1:
            source, entry = sides[0]
            if entry is None:
                deleted_out.append(path)
            else:
                entries.append(MergeEntry(path, entry.sha256, entry.size, entry.mode, source))
            continue
        kind = "delete_vs_edit" if None in outcomes else "both_modified"
        conflicts.append(MergeConflict(path, kind, tuple(
            MergeSide(src, "delete" if e is None else "edit", None if e is None else e.sha256) for src, e in sides)))
    try:  # итог не должен нарушать контракт манифеста (файл/каталог): иначе слияние неприменимо
        parse_entries(ManifestEntry(e.path, e.size, e.sha256, e.mode) for e in entries)
    except ManifestError:
        raise ValueError("merged_paths_invalid") from None
    return MergeManifest(tuple(entries), tuple(deleted_out), tuple(conflicts), _merge_digest(entries, deleted_out, conflicts))


def _safe_target(root: Path, rel: str) -> Path:
    validate_path(rel)
    return root.joinpath(*rel.split("/"))


def _copy_verified(src: Path, dst: Path, want_sha: str, want_size: int, mode: int | None) -> None:
    from harness import (
        server_runtime as sr,  # ленивый импорт: server_runtime импортирует этот модуль
    )

    try:
        info = os.lstat(src)
    except OSError:
        raise sr.ServerRuntimeError("copy_failed") from None
    fd = sr._open_regular(src, info)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        with open(dst, "xb") as out:
            while chunk := sr._read_chunk(fd, 1 << 16):
                digest.update(chunk)
                size += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    except OSError:
        raise sr.ServerRuntimeError("copy_failed") from None
    finally:
        os.close(fd)
    if digest.hexdigest() != want_sha or size != want_size:
        raise sr.ServerRuntimeError("changed_during_copy")
    os.chmod(dst, mode if mode is not None else (os.stat(src).st_mode & 0o777))


def materialize_merge(merge: MergeManifest, roots: Mapping[str, Path], out_dir: Path, conflicts_dir: Path) -> None:
    """Собрать слитые файлы в новый `out_dir` (из каталога результата источника) и версии конфликтов в `conflicts_dir`.

    `roots[source]` — каталог результата источника (то, что опубликовал compute_result). Версии конфликтующих сторон
    пишутся в `conflicts_dir/<источник>/<путь>`; сторона-удаление ничего не пишет. Хэш скопированных байтов сверяется
    с манифестом, иначе `ServerRuntimeError("changed_during_copy")`. Любая ошибка убирает частичный результат."""
    from harness.server_runtime import ServerRuntimeError

    out_dir, conflicts_dir = Path(out_dir), Path(conflicts_dir)
    for target in (out_dir, conflicts_dir):
        if os.path.lexists(target):
            raise ServerRuntimeError("destination_exists")
    for e in merge.entries:
        if e.source not in roots:
            raise ServerRuntimeError("unknown_source")
    created: list[Path] = []
    try:
        out_dir.mkdir(parents=True, mode=0o700)
        created.append(out_dir)
        for e in merge.entries:
            _copy_verified(_safe_target(Path(roots[e.source]), e.path), _safe_target(out_dir, e.path), e.sha256, e.size, e.mode)
        conflicts_dir.mkdir(parents=True, mode=0o700)
        created.append(conflicts_dir)
        for c in merge.conflicts:
            for side in c.sides:
                if side.action != "edit" or side.sha256 is None:
                    continue
                if side.source not in roots:
                    raise ServerRuntimeError("unknown_source")
                src = _safe_target(Path(roots[side.source]), c.path)
                try:
                    size = os.lstat(src).st_size
                except OSError:
                    raise ServerRuntimeError("copy_failed") from None
                _copy_verified(src, _safe_target(conflicts_dir / side.source, c.path), side.sha256, size, None)
    except BaseException:
        for d in created:
            shutil.rmtree(d, ignore_errors=True)
        raise
