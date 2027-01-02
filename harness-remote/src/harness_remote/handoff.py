"""Handoff-контракт (harness-ux-handoff-review §3): терминальный статус обязателен даже при смерти агента.

Корень до выполнения сохраняет идентификатор попытки под блокировкой сессии. Если
процесс не успел записать итог, следующий читатель или запуск закрывает попытку
как ``died/unknown``. Запись невозможна, пока никто не открыл сессию после SIGKILL.

Два файла на сессию:

* ``handoff.jsonl`` — append-only история всех квитанций (включая детей и повторные запуски);
  дедупликация по ``receipt_id``, повтор не плодит записи;
* ``handoff.json`` — текущий терминальный статус главного агента сессии (обновляется только
  корнем). Следующий агент/рой читает его через ``load_handoff`` и продолжает по ``continuation``.

``summary`` проходит через ``harness.safety.redact``. Ошибки хранилища не являются ACK.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from sqwidix.proc_identity import (
    current_process_identity,
    is_pid_reused,
    is_same_process_alive,
)
from sqwidix.atomic_write import _check_regular_stat, _open_dir_chain
from sqwidix.port import ToolError
from sqwidix.safety import redact
from sqwidix.session import SessionError, _clean

HANDOFF_VERSION = 1
TERMINAL_LOG = "handoff.jsonl"
TERMINAL_STATE = "handoff.json"
ATTEMPT_STATE = "handoff-attempt.json"
RUN_LOCK_FILE = ".handoff-run.lock"


class HandoffError(SessionError):
    """Невозможно безопасно установить или записать статус сессии."""


class HandoffBusy(HandoffError):
    """Сессию ещё удерживает другой запуск."""


@contextmanager
def _lock(path: Path, *, blocking: bool = False, record_owner: bool = False) -> Iterator[None]:
    root_fd = lock_fd = -1
    try:
        root_fd, dev = _open_dir_chain(path.parent, ())
        lock_fd = os.open(path.name, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                          | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=root_fd)
        _check_regular_stat(os.fstat(lock_fd), dev)
    except (OSError, ToolError) as exc:
        if lock_fd >= 0:
            os.close(lock_fd)
        raise HandoffError("небезопасная блокировка сессии") from exc
    finally:
        if root_fd >= 0:
            os.close(root_fd)
    with os.fdopen(lock_fd, "r+b") as fd:
        if os.name == "nt":
            import msvcrt

            fd.seek(0)
            try:
                msvcrt.locking(fd.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except PermissionError as exc:
                raise HandoffBusy("сессия уже выполняется другим запуском") from exc
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                raise HandoffBusy("сессия уже выполняется другим запуском") from exc
        if record_owner:
            ident = current_process_identity()
            payload = (json.dumps(ident.to_dict(), sort_keys=True) + "\n").encode("utf-8")
            fd.seek(0)
            fd.truncate(0)
            fd.write(payload)
            fd.flush()
        yield


def _sync_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as fh:
            tmp = Path(fh.name)
            json.dump(data, fh, ensure_ascii=False, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        _sync_dir(path.parent)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


class TerminalStatus(StrEnum):
    finished = "finished"
    partial = "partial"
    failed = "failed"
    cancelled = "cancelled"
    stopped = "stopped"
    crashed = "crashed"
    died = "died"


TERMINAL_STATUSES = frozenset(TerminalStatus)


class Outcome(StrEnum):
    completed = "completed"
    partial = "partial"
    failed = "failed"
    unknown = "unknown"


DEATH_STATUSES = frozenset({TerminalStatus.died, TerminalStatus.crashed})


def status_for_stop(stop_reason: str, partial: bool) -> TerminalStatus:
    """Карта ``stop_reason`` цикла на терминальный статус контракта."""
    if stop_reason == "finish":
        return TerminalStatus.partial if partial else TerminalStatus.finished
    if stop_reason in ("waiting_children", "waiting_resources", "permission_required", "secret_required", "input_required",
                       "no_progress", "waiting_plan"):
        return TerminalStatus.partial
    if stop_reason in ("stopped", "cancelled"):
        return TerminalStatus.stopped
    if stop_reason == "crash":
        return TerminalStatus.crashed
    return TerminalStatus.failed


def outcome_for(status: TerminalStatus) -> Outcome:
    """Наблюдаемый исход. ``unknown`` — только смерть без наблюдателя, не «наверное успех»."""
    if status is TerminalStatus.finished:
        return Outcome.completed
    if status in (TerminalStatus.partial, TerminalStatus.stopped):
        return Outcome.partial
    if status is TerminalStatus.died:
        return Outcome.unknown
    return Outcome.failed


def validate_outcome(status: TerminalStatus, outcome: Outcome) -> None:
    """Fail-closed: терминальный статус и исход квитанции обязаны совпадать.

    Смерть без наблюдателя (``died``/``crashed``) не может выдаваться за успех:
    иначе повреждённая или подменённая квитанция превращает тихую смерть в
    «агент завершился успешно» для следующего агента/роя — ровно тот случай,
    который контракт запрещает. Несоответствие отклоняется ``HandoffError``.
    """
    expected = outcome_for(status)
    if outcome is not expected:
        raise HandoffError(
            f"исход квитанции {outcome} не соответствует терминальному статусу {status} "
            f"(ожидался {expected})"
        )


@dataclass(frozen=True)
class HandoffReceipt:
    """Долговечная квитанция терминального статуса: что случилось, исход и как продолжить."""

    schema_version: int
    receipt_id: str
    session_id: str
    agent_id: str
    status: TerminalStatus
    outcome: Outcome
    stop_reason: str
    summary: str
    steps: int
    usd: float
    cause: str
    created_at: str
    continuation: dict[str, Any]
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "status": str(self.status),
            "outcome": str(self.outcome),
            "stop_reason": self.stop_reason,
            "summary": self.summary,
            "steps": self.steps,
            "usd": self.usd,
            "cause": self.cause,
            "created_at": self.created_at,
            "continuation": dict(self.continuation),
            "evidence": dict(self.evidence),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HandoffReceipt:
        if not isinstance(data, Mapping) or data.get("schema_version") != HANDOFF_VERSION:
            raise HandoffError("неизвестная версия handoff")
        try:
            status = TerminalStatus(str(data["status"]))
            outcome = Outcome(str(data["outcome"]))
            validate_outcome(status, outcome)
            return cls(
                schema_version=HANDOFF_VERSION,
                receipt_id=str(data["receipt_id"]),
                session_id=str(data["session_id"]),
                agent_id=str(data["agent_id"]),
                status=status,
                outcome=outcome,
                stop_reason=str(data["stop_reason"]),
                summary=str(data["summary"]),
                steps=int(data["steps"]),
                usd=float(data["usd"]),
                cause=str(data["cause"]),
                created_at=str(data["created_at"]),
                continuation=dict(data["continuation"]),
                evidence=dict(data["evidence"]),
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise HandoffError("повреждённая квитанция handoff") from exc


def new_receipt(
    *,
    session_id: str,
    agent_id: str,
    status: TerminalStatus,
    stop_reason: str,
    summary: str,
    steps: int,
    usd: float,
    cause: str,
    continuation: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    outcome: Outcome | None = None,
    receipt_id: str | None = None,
    now: Callable[[], datetime] | None = None,
) -> HandoffReceipt:
    moment = (now or (lambda: datetime.now(UTC)))()
    if moment.tzinfo is None or moment.utcoffset() is None:
        moment = moment.replace(tzinfo=UTC)
    resolved_outcome = outcome or outcome_for(status)
    validate_outcome(status, resolved_outcome)
    return HandoffReceipt(
        schema_version=HANDOFF_VERSION,
        receipt_id=receipt_id or uuid.uuid4().hex,
        session_id=str(session_id),
        agent_id=str(agent_id),
        status=status,
        outcome=resolved_outcome,
        stop_reason=str(stop_reason),
        summary=redact(str(summary)),
        steps=int(steps),
        usd=float(usd),
        cause=str(cause),
        created_at=moment.astimezone(UTC).isoformat(),
        continuation=dict(continuation or {}),
        evidence=dict(evidence or {}),
    )


def continuation_for(session_dir: Path | str, session_id: str, *, step: int, reason: str) -> dict[str, Any]:
    """Указатели для следующего агента/роя: по файлам и сессии, без абсолютных секретов."""
    base = Path(session_dir)
    return {
        "session_id": str(session_id),
        "session_dir": str(base),
        "checkpoint": str(base / "checkpoint.json"),
        "journal": str(base / "session.jsonl"),
        "handoff_log": str(base / TERMINAL_LOG),
        "resume_command": f"harness run --resume {session_id}",
        "from_step": int(step),
        "reason": str(reason),
        "reconcile_before_continue": True,
    }


class HandoffStore:
    """Долговечное хранилище терминальных статусов одной сессии."""

    def __init__(self, session_dir: Path | str) -> None:
        self.dir = Path(session_dir)

    @contextmanager
    def claim(self) -> Iterator[None]:
        """Удерживать право запуска/восстановления до записи терминального результата."""
        try:
            with _lock(self.dir / RUN_LOCK_FILE, record_owner=True):
                yield
        except OSError as exc:
            raise HandoffError("ошибка доступа к файлам handoff или сессии") from exc

    def read_lock_owner(self) -> dict[str, Any] | None:
        """Read recorded ``{pid, owner_started_at}`` from ``.handoff-run.lock`` if present."""
        lock_path = self.dir / RUN_LOCK_FILE
        try:
            raw = lock_path.read_text("utf-8").strip()
            if not raw:
                return None
            data = json.loads(raw)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("pid"), int):
            return None
        return data

    def is_lock_owner_alive(
        self,
        *,
        proc_root: Path | str = "/proc",
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> bool:
        """Check whether the recorded ``.handoff-run.lock`` owner is still the same live process."""
        owner = self.read_lock_owner()
        if owner is None:
            return False
        return is_same_process_alive(
            owner.get("pid"),
            owner.get("owner_started_at"),
            proc_root=proc_root,
            pid_alive_fn=pid_alive_fn,
        )

    def read_attempt_marker(self, *, agent_id: str = "root") -> dict[str, Any] | None:
        """Read attempt marker JSON (including ``pid`` and ``owner_started_at``)."""
        name = ATTEMPT_STATE if agent_id == "root" else f"handoff-attempt-{agent_id}.json"
        try:
            data = json.loads((self.dir / name).read_text("utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def is_attempt_owner_alive(
        self,
        *,
        agent_id: str = "root",
        proc_root: Path | str = "/proc",
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> bool:
        """Return ``True`` only if the process recorded in the attempt marker is still the same live process."""
        marker = self.read_attempt_marker(agent_id=agent_id)
        if marker is None:
            return False
        return is_same_process_alive(
            marker.get("pid"),
            marker.get("owner_started_at"),
            proc_root=proc_root,
            pid_alive_fn=pid_alive_fn,
        )

    def can_reclaim_orphan(
        self,
        *,
        agent_id: str = "root",
        proc_root: Path | str = "/proc",
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> bool:
        """Return ``True`` when the recorded attempt owner is dead or its PID was reused."""
        marker = self.read_attempt_marker(agent_id=agent_id)
        if marker is None:
            return not self.is_lock_owner_alive(proc_root=proc_root, pid_alive_fn=pid_alive_fn)
        return not is_same_process_alive(
            marker.get("pid"),
            marker.get("owner_started_at"),
            proc_root=proc_root,
            pid_alive_fn=pid_alive_fn,
        )

    def begin(self, attempt_id: str, *, agent_id: str = "root",
              initial: dict[str, Any] | None = None) -> None:
        name = ATTEMPT_STATE if agent_id == "root" else f"handoff-attempt-{agent_id}.json"
        ident = current_process_identity()
        _atomic_json(
            self.dir / name,
            {
                "attempt_id": attempt_id,
                "agent_id": agent_id,
                "pid": ident.pid,
                "owner_started_at": ident.owner_started_at,
                "initial": _clean(initial),
            },
        )
        _sync_dir(self.dir.parent)

    def initial_checkpoint(self, attempt_id: str) -> dict[str, Any] | None:
        marker = json.loads((self.dir / ATTEMPT_STATE).read_text("utf-8"))
        initial = marker.get("initial")
        return initial if marker.get("attempt_id") == attempt_id and isinstance(initial, dict) else None

    def recover(self, *, session_id: str | None = None, cause: str = "death:orphan_detected",
                now: Callable[[], datetime] | None = None) -> HandoffReceipt | None:
        """Project terminal receipts or close interrupted attempts under claim()."""
        return _recover(self, session_id, cause, now)

    @property
    def log_path(self) -> Path:
        return self.dir / TERMINAL_LOG

    @property
    def state_path(self) -> Path:
        return self.dir / TERMINAL_STATE

    def _append(self, receipt: HandoffReceipt) -> None:
        line = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True) + "\n"
        with self.log_path.open("a+b") as fh:
            if fh.tell():
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    # Не затираем хвост оборванной записи; отделяем следующую строку.
                    fh.write(b"\n")
            fh.write(line.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        _sync_dir(self.dir)

    def _sync_log(self) -> None:
        # Surviving bytes are not proof that the previous process finished fsync.
        with self.log_path.open("r+b") as fh:
            os.fsync(fh.fileno())
        _sync_dir(self.dir)

    def _write_state(self, receipt: HandoffReceipt) -> None:
        _atomic_json(self.state_path, receipt.to_dict())

    def emit(self, receipt: HandoffReceipt, *, primary: bool = True) -> bool:
        """Идемпотентно по receipt_id: True — записано, False — такой receipt уже был.

        ``primary`` обновляет текущий статус сессии; только корневой агент пишет ``handoff.json``.
        """
        self.dir.mkdir(parents=True, exist_ok=True)
        with _lock(self.dir / ".handoff-log.lock", blocking=True):
            if any(r.receipt_id == receipt.receipt_id for r in self.history()):
                return False
            self._append(receipt)
            if primary:
                self._write_state(receipt)
            return True

    def history(self) -> tuple[HandoffReceipt, ...]:
        try:
            lines = self.log_path.read_bytes().splitlines()
        except FileNotFoundError:
            return ()
        items: list[HandoffReceipt] = []
        for line in lines:
            try:
                items.append(HandoffReceipt.from_dict(json.loads(line)))
            except (ValueError, HandoffError):
                continue
        return tuple(items)

    def load(self) -> HandoffReceipt | None:
        try:
            data = json.loads(self.state_path.read_text("utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise HandoffError("терминальный статус сессии не читается") from exc
        return HandoffReceipt.from_dict(data)


def load_handoff(session_dir: Path | str) -> HandoffReceipt | None:
    """Прочитать актуальный терминал с восстановлением; активная попытка не является терминалом."""
    base = Path(session_dir)
    if not base.is_dir():
        return None
    store = HandoffStore(base)
    with store.claim():
        store.recover()
        return store.load()


def finalize_orphan(
    session_dir: Path | str,
    *,
    session_id: str | None = None,
    cause: str = "death:orphan_detected",
    now: Callable[[], datetime] | None = None,
) -> HandoffReceipt | None:
    base = Path(session_dir)
    if not base.is_dir():
        return None
    store = HandoffStore(base)
    with store.claim():
        return store.recover(session_id=session_id, cause=cause, now=now)


def _legacy_result(base: Path) -> tuple[int | None, dict[str, Any] | None]:
    try:
        lines = (base / "session.jsonl").read_bytes().splitlines()
    except FileNotFoundError:
        return None, None
    steps = None
    report = None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("agent", "root") != "root":
            continue
        if record.get("kind") == "agent_started":
            steps = 0
            report = None
        if steps is not None and type(record.get("step")) is int:
            steps = max(steps, record["step"])
        if (steps is not None and record.get("kind") == "report"
                and isinstance(record.get("stop_reason"), str)
                and type(record.get("steps")) is int
                and type(record.get("usd")) in (int, float)
                and type(record.get("partial")) is bool):
            report = record
    return steps, report


def _recover(store: HandoffStore, session_id: str | None, cause: str,
             now: Callable[[], datetime] | None) -> HandoffReceipt | None:
    base = store.dir
    sid = str(session_id or base.name)
    current = store.load()
    history = store.history()
    paths = [base / ATTEMPT_STATE, *sorted(base.glob("handoff-attempt-root.*.json"))]
    root_receipt = None
    for path in paths:
        is_root = path.name == ATTEMPT_STATE
        try:
            marker = json.loads(path.read_text("utf-8"))
            attempt_id, agent_id = marker["attempt_id"], marker["agent_id"]
            if not isinstance(attempt_id, str) or not isinstance(agent_id, str):
                raise ValueError("неверный маркер")
        except FileNotFoundError:
            if not is_root:
                continue
            attempt_id, agent_id = None, "root"
        except (ValueError, TypeError, KeyError) as exc:
            raise HandoffError("повреждён маркер попытки handoff") from exc
        if is_root and current is not None and (attempt_id is None or current.receipt_id == attempt_id):
            if current.evidence.get("ack", {}).get("durable"):
                store._sync_log()
                with store.state_path.open("r+b") as fh:
                    os.fsync(fh.fileno())
                _sync_dir(base)
            continue
        logged = next((r for r in reversed(history) if r.agent_id == agent_id
                       and (attempt_id is None or r.receipt_id == attempt_id)), None)
        if logged is not None:
            if is_root:
                store._sync_log()
                store._write_state(logged)
            continue
        steps = 0
        usd = 0.0
        checkpoint_ref = None
        legacy_report = None
        initial = None if attempt_id is None else marker.get("initial")
        if is_root:
            if attempt_id is None:
                legacy, legacy_report = _legacy_result(base)
                if legacy is None:
                    continue
                steps = legacy
            else:
                try:
                    checkpoint = json.loads((base / "checkpoint.json").read_text("utf-8"))
                except (FileNotFoundError, ValueError):
                    checkpoint = {}
                if isinstance(checkpoint, dict) and checkpoint.get("handoff_attempt_id") == attempt_id:
                    saved = checkpoint
                    checkpoint_ref = base / "checkpoint.json"
                else:
                    saved = initial if isinstance(initial, dict) else {}
                    if saved:
                        checkpoint_ref = base / ATTEMPT_STATE
                steps, usd = saved.get("step", 0), saved.get("usd", 0.0)
        status = TerminalStatus.died
        reason = "died"
        summary = "попытка прервана без подтверждённого терминального отчёта"
        receipt_cause = cause
        if legacy_report is not None:
            reason = legacy_report["stop_reason"]
            status = status_for_stop(reason, legacy_report["partial"])
            summary = legacy_report.get("summary", "терминальный отчёт из журнала сессии")
            steps, usd = legacy_report["steps"], legacy_report["usd"]
            receipt_cause = "legacy:report"
        continuation = continuation_for(base, sid, step=steps,
                                        reason="orphan_finalized" if legacy_report is None else reason)
        if checkpoint_ref is not None:
            continuation["checkpoint"] = str(checkpoint_ref)
        owner_pid = marker.get("pid") if attempt_id is not None else None
        owner_started_at = marker.get("owner_started_at") if attempt_id is not None else None
        evidence: dict[str, Any] = {
            "source": "handoff.finalize_orphan",
            "attempt_marked": attempt_id is not None,
            "cost_accounting": "not_reconciled",
            "ack": {"method": "fsync+replace", "durable": True},
        }
        if owner_pid is not None:
            evidence["owner_pid"] = owner_pid
            evidence["owner_started_at"] = owner_started_at
            evidence["pid_reused"] = is_pid_reused(owner_pid, owner_started_at)
        receipt = new_receipt(
            session_id=sid, agent_id=agent_id, status=status, stop_reason=reason,
            summary=summary, steps=steps, usd=usd, cause=receipt_cause, now=now, receipt_id=attempt_id,
            continuation=continuation,
            evidence=evidence,
        )
        if store.emit(receipt, primary=is_root) and is_root and status is TerminalStatus.died:
            root_receipt = receipt
    return root_receipt


__all__ = [
    "DEATH_STATUSES",
    "HANDOFF_VERSION",
    "TERMINAL_LOG",
    "TERMINAL_STATE",
    "TERMINAL_STATUSES",
    "HandoffError",
    "HandoffReceipt",
    "HandoffStore",
    "Outcome",
    "TerminalStatus",
    "continuation_for",
    "finalize_orphan",
    "load_handoff",
    "new_receipt",
    "outcome_for",
    "status_for_stop",
    "validate_outcome",
]
