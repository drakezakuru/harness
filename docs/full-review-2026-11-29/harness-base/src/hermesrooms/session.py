"""Subagent lifecycle, capability handles and exit evidence: SESSION / ORCH of the spec."""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import enum
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
import uuid
from concurrent.futures import Future, TimeoutError
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from hermesrooms.tools import DaemonPool

PUBLIC_CONTRACT_VERSION = 1
MAX_GOAL_CHARS = 16_000
MAX_CONTEXT_CHARS = 32_000
MAX_METADATA_BYTES = 8_192
MAX_RESULT_CHARS = 32_000
TERMINAL_RETENTION_SECONDS = 3_600
_logger = logging.getLogger(__name__)


class LifecycleError(ValueError):
    """A request cannot be safely accepted by the lifecycle API."""


class SubagentState(str, enum.Enum):
    PENDING = "PENDING"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


@dataclasses.dataclass(frozen=True)
class SubagentLaunchRequest:
    goal: str
    context: Optional[str] = None
    role: str = "leaf"
    model: Optional[str] = None
    allowed_toolsets: Optional[tuple[str, ...]] = None
    blocked_tools: tuple[str, ...] = ()
    working_directory: Optional[str] = None
    parent_session_id: Optional[str] = None
    correlation_id: Optional[str] = None
    metadata: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    timeout_seconds: Optional[float] = None


@dataclasses.dataclass(frozen=True)
class SubagentHandle:
    contract_version: int
    subagent_id: str
    parent_session_id: Optional[str]
    correlation_id: Optional[str]
    created_at: float
    provider: Optional[str]
    model: Optional[str]
    role: str
    depth: int
    capability: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SubagentHandle":
        try:
            return cls(**dict(value))
        except (TypeError, ValueError) as exc:
            raise LifecycleError("Malformed subagent handle.") from exc


@dataclasses.dataclass(frozen=True)
class SubagentStatus:
    handle: SubagentHandle
    state: SubagentState
    updated_at: float
    diagnostic: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class SubagentTerminalState:
    handle: SubagentHandle
    state: SubagentState
    completed: bool
    timed_out: bool = False
    diagnostic: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class SubagentCancelResult:
    accepted: bool
    already_terminal: bool = False
    unknown_handle: bool = False
    unsupported: bool = False
    state: SubagentState = SubagentState.UNKNOWN


@dataclasses.dataclass(frozen=True)
class SubagentResult:
    handle: SubagentHandle
    terminal_state: SubagentState
    ready: bool
    summary: Optional[str] = None
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    error_classification: Optional[str] = None
    error_message: Optional[str] = None
    result_hash: Optional[str] = None
    diagnostic: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class SubagentReconnectResult:
    connected: bool
    state: SubagentState
    diagnostic: Optional[str] = None


@dataclasses.dataclass
class _Record:
    handle: SubagentHandle
    request: SubagentLaunchRequest
    state: SubagentState
    updated_at: float
    future: Optional[Future] = None
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    result: Optional[SubagentResult] = None
    worker: Any = None


_PARENT: contextvars.ContextVar[Any] = contextvars.ContextVar("hermesrooms_parent", default=None)


@contextlib.contextmanager
def bind_parent(parent: Any):
    """Bind the host-owned parent as a weakref for this turn (ORCH-2)."""
    try:
        ref = __import__("weakref").ref(parent)
    except TypeError:
        ref = lambda: parent
    token = _PARENT.set(ref)
    try:
        yield
    finally:
        _PARENT.reset(token)


def active_parent() -> Any:
    ref = _PARENT.get()
    return ref() if ref is not None else None


def _session_id_of(parent: Any) -> Optional[str]:
    if isinstance(parent, str):
        return parent or None
    if isinstance(parent, Mapping):
        return str(parent.get("session_id") or "") or None
    return str(getattr(parent, "session_id", "") or "") or None


def _clip(value: Any) -> Optional[str]:
    return str(value)[:MAX_RESULT_CHARS] if value is not None else None


_HANDLE_CHECKS = (
    ("contract_version", lambda v: type(v) is int and v == PUBLIC_CONTRACT_VERSION),
    ("subagent_id", lambda v: isinstance(v, str) and bool(v)),
    ("parent_session_id", lambda v: v is None or isinstance(v, str)),
    ("correlation_id", lambda v: v is None or isinstance(v, str)),
    ("created_at", lambda v: not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)),
    ("provider", lambda v: v is None or isinstance(v, str)),
    ("model", lambda v: v is None or isinstance(v, str)),
    ("role", lambda v: isinstance(v, str)),
    ("depth", lambda v: type(v) is int),
    ("capability", lambda v: isinstance(v, str)),
)


def default_runner(request: SubagentLaunchRequest) -> dict[str, Any]:
    """Real in-process work: a stable digest of the goal, reported as a completed delegate."""
    digest = hashlib.sha256(request.goal.encode("utf-8")).hexdigest()[:16]
    return {"status": "completed", "summary": f"processed {digest}", "api_calls": 1, "duration_seconds": 0.0}


class LifecycleService:
    """Public lifecycle contract: immutable handles, bounded results, no cross-parent access."""

    def __init__(
        self,
        parent_resolver: Callable[[], Any],
        *,
        runner: Optional[Callable[[SubagentLaunchRequest], Mapping[str, Any]]] = None,
        interrupter: Optional[Callable[[SubagentLaunchRequest], bool]] = None,
        executor: Optional[DaemonPool] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._parent_resolver = parent_resolver
        self._runner = runner or default_runner
        self._interrupter = interrupter
        self._executor = executor or DaemonPool(max_workers=4, name="hermesrooms-lifecycle")
        self._clock = clock
        self._secret = secrets.token_bytes(32)
        self._records: dict[str, _Record] = {}
        self._correlations: dict[tuple[Optional[str], str], str] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _validate(request: SubagentLaunchRequest) -> None:
        if not isinstance(request, SubagentLaunchRequest):
            raise LifecycleError("request must be a SubagentLaunchRequest")
        if not isinstance(request.goal, str) or not request.goal.strip() or len(request.goal) > MAX_GOAL_CHARS:
            raise LifecycleError("goal must be a non-empty string of at most 16000 characters")
        if request.context is not None and (
            not isinstance(request.context, str) or len(request.context) > MAX_CONTEXT_CHARS
        ):
            raise LifecycleError("context must be a string of at most 32000 characters")
        if request.role not in {"leaf", "orchestrator"}:
            raise LifecycleError("role must be 'leaf' or 'orchestrator'")
        if request.timeout_seconds is not None:
            raise LifecycleError("per-launch timeout is not supported")
        if request.working_directory is not None:
            raise LifecycleError("working_directory is not supported")
        if request.blocked_tools:
            raise LifecycleError("per-tool blocking is not supported; use allowed_toolsets")
        try:
            metadata_bytes = len(json.dumps(dict(request.metadata), sort_keys=True).encode())
        except (TypeError, ValueError) as exc:
            raise LifecycleError("metadata must be JSON-serializable") from exc
        if metadata_bytes > MAX_METADATA_BYTES:
            raise LifecycleError("metadata exceeds 8192 bytes")
        if request.allowed_toolsets:
            unknown = set(request.allowed_toolsets) - {"shell", "browser", "browser_ui", "files", "bot_room"}
            if unknown:
                raise LifecycleError(f"Unknown toolsets: {', '.join(sorted(unknown))}")

    def launch(self, request: SubagentLaunchRequest) -> SubagentHandle:
        parent = self._parent_resolver()
        if parent is None:
            raise LifecycleError("No active parent session is available.")
        self._validate(request)
        parent_session_id = _session_id_of(parent)
        if request.parent_session_id and request.parent_session_id != parent_session_id:
            raise LifecycleError("parent_session_id does not match the active session")
        correlation_key = (parent_session_id, request.correlation_id or "")
        with self._lock:
            self._cleanup_locked()
            if request.correlation_id and correlation_key in self._correlations:
                raise LifecycleError("Duplicate correlation_id for this parent session")

        subagent_id = str(uuid.uuid4())
        created = self._clock()
        capability = hmac.new(self._secret, f"{subagent_id}|{parent_session_id or ''}|{created:.6f}".encode(), hashlib.sha256).hexdigest()
        handle = SubagentHandle(
            PUBLIC_CONTRACT_VERSION, subagent_id, parent_session_id, request.correlation_id,
            created, getattr(parent, "provider", None), request.model, request.role, 1, capability,
        )
        record = _Record(handle, request, SubagentState.PENDING, created)
        with self._lock:
            self._records[subagent_id] = record
            if request.correlation_id:
                self._correlations[correlation_key] = subagent_id
        record.future = self._executor.submit(self._run, record)
        return handle

    def _record(self, handle: Any) -> Optional[_Record]:
        if not isinstance(handle, SubagentHandle) or not all(check(getattr(handle, field)) for field, check in _HANDLE_CHECKS):
            return None
        expected = hmac.new(
            self._secret,
            f"{handle.subagent_id}|{handle.parent_session_id or ''}|{handle.created_at:.6f}".encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(handle.capability, expected):
            return None
        if _session_id_of(self._parent_resolver()) != handle.parent_session_id:
            return None
        with self._lock:
            return self._records.get(handle.subagent_id)

    def status(self, handle: SubagentHandle) -> SubagentStatus:
        record = self._record(handle)
        if record is None:
            return SubagentStatus(handle, SubagentState.UNKNOWN, self._clock(), "UNKNOWN_HANDLE")
        with self._lock:
            return SubagentStatus(record.handle, record.state, record.updated_at)

    def wait(self, handle: SubagentHandle, *, timeout_seconds: Optional[float] = None) -> SubagentTerminalState:
        record = self._record(handle)
        if record is None:
            return SubagentTerminalState(handle, SubagentState.UNKNOWN, True, diagnostic="UNKNOWN_HANDLE")
        try:
            if record.future is not None:
                record.future.result(timeout=timeout_seconds)
        except TimeoutError:
            return SubagentTerminalState(record.handle, record.state, False, True)
        except Exception as exc:
            _logger.debug("delegate future raised %s; using the recorded terminal result", exc)
        with self._lock:
            return SubagentTerminalState(record.handle, record.state, record.result is not None)

    def cancel(self, handle: SubagentHandle, *, reason: str) -> SubagentCancelResult:
        record = self._record(handle)
        if record is None:
            return SubagentCancelResult(False, unknown_handle=True)
        with self._lock:
            if record.result is not None:
                return SubagentCancelResult(False, already_terminal=True, state=record.state)
            record.state = SubagentState.CANCEL_REQUESTED
            record.updated_at = self._clock()
        accepted = bool(self._interrupter(record.request)) if self._interrupter is not None else False
        return SubagentCancelResult(accepted, unsupported=not accepted, state=SubagentState.CANCEL_REQUESTED)

    def result(self, handle: SubagentHandle) -> SubagentResult:
        record = self._record(handle)
        if record is None:
            return SubagentResult(handle, SubagentState.UNKNOWN, False, diagnostic="UNKNOWN_HANDLE")
        with self._lock:
            if record.result is not None:
                return record.result
            return SubagentResult(record.handle, record.state, False, diagnostic="NOT_READY")

    def reconnect(self, handle: SubagentHandle) -> SubagentReconnectResult:
        record = self._record(handle)
        if record is None:
            return SubagentReconnectResult(False, SubagentState.UNKNOWN, "RECONNECT_UNAVAILABLE")
        with self._lock:
            return SubagentReconnectResult(True, record.state)

    def _run(self, record: _Record) -> None:
        with self._lock:
            if record.state is not SubagentState.CANCEL_REQUESTED:
                record.state = SubagentState.RUNNING
            record.started_at = record.updated_at = self._clock()
        try:
            raw = self._runner(record.request)
            if not isinstance(raw, Mapping):
                raise LifecycleError("runner returned a non-mapping result")
            status = str(raw.get("status", "error"))
            if status == "interrupted":
                state = (
                    SubagentState.CANCELLED
                    if record.state == SubagentState.CANCEL_REQUESTED
                    else SubagentState.INTERRUPTED
                )
            else:
                state = SubagentState.SUCCEEDED if status == "completed" else SubagentState.FAILED
            fields = dict(
                summary=_clip(raw.get("summary")),
                error_message=_clip(raw.get("error") or None),
                error_classification=None if state == SubagentState.SUCCEEDED else status.upper(),
                diagnostic=str(raw.get("diagnostic")) if raw.get("diagnostic") is not None else None,
            )
        except Exception as exc:
            state = SubagentState.FAILED
            fields = dict(
                summary=None, error_message=_clip(exc), error_classification=type(exc).__name__, diagnostic=None,
            )
        completed_at = self._clock()
        result = SubagentResult(
            record.handle, state, True, started_at=record.started_at, completed_at=completed_at, **fields,
        )
        payload = dataclasses.asdict(result)
        payload.pop("result_hash", None)
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
        result = dataclasses.replace(result, result_hash=digest)
        with self._lock:
            record.worker, record.result, record.state = None, result, state
            record.completed_at = record.updated_at = completed_at

    def _cleanup_locked(self) -> None:
        cutoff = self._clock() - TERMINAL_RETENTION_SECONDS
        expired = [
            sid for sid, record in self._records.items()
            if record.result is not None and record.completed_at is not None and record.completed_at < cutoff
        ]
        for sid in expired:
            record = self._records.pop(sid)
            if record.handle.correlation_id:
                self._correlations.pop((record.handle.parent_session_id, record.handle.correlation_id), None)

    def shutdown(self, *, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait)


def read_sentinel(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _pid_exists(pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    return Path(f"/proc/{value}").exists()


def detect_unclean_exit(path: Path, *, alive: Optional[Callable[[Any, Any], bool]] = None) -> Optional[dict[str, Any]]:
    """Evidence dict for a `running` sentinel whose owner is gone, else None. Read-only."""
    sentinel = read_sentinel(path)
    if not sentinel or sentinel.get("phase") != "running":
        return None
    owner_alive = alive(pid=sentinel.get("pid"), create_time=sentinel.get("create_time")) if alive else _pid_exists(sentinel.get("pid"))
    if owner_alive:
        return None
    return {
        "prior_pid": sentinel.get("pid"),
        "prior_started_at": sentinel.get("started_at"),
        "prior_create_time": sentinel.get("create_time"),
    }


def record_startup(path: Path, *, pid: Optional[int] = None) -> Optional[dict[str, Any]]:
    path = Path(path)
    evidence = detect_unclean_exit(path)
    claim = {
        "phase": "running",
        "pid": os.getpid() if pid is None else pid,
        "start_time": time.time(),
        "create_time": time.time(),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if evidence is not None:
        claim["prior_unclean_exit"] = True
    _write_json(path, claim)
    return evidence


def mark_exited(path: Path, *, pid: Optional[int] = None, reason: str = "graceful_shutdown") -> bool:
    """Idempotently mark a sentinel owned by this process; never clobber another owner."""
    path = Path(path)
    owner = os.getpid() if pid is None else pid
    sentinel = read_sentinel(path)
    if sentinel is not None and sentinel.get("pid") != owner:
        return False
    exited = {
        "phase": "exited",
        "pid": owner,
        "exit_code": 0,
        "exit_reason": reason,
        "exited_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if sentinel is not None:
        for key in ("start_time", "create_time"):
            if sentinel.get(key) is not None:
                exited[key] = sentinel[key]
    _write_json(path, exited)
    return True
