"""ACP-сервер на stdio (`S134-07`) поверх существующего движка.

Протокол — JSON-RPC 2.0, по одному JSON-объекту на строку (как у ACP/stdio):
`initialize`, `session/new`, `session/load`, `session/cancel` (notification),
`session/prompt` и агентские `session/update` (`agent_message_chunk`,
`tool_call`, `tool_call_update`) плюс `session/request_permission` (ACP v1).

Движок не дублируется: `session/prompt` запускает обычный `run_task`; шаги
действий приходят из `Deps.action_observer` (события pending/start/progress/done
цикла с одним стабильным `toolCallId` на действие), а
подтверждения — из `confirm_action` с `Action`, поэтому human-only правила
`[approvals].human_only` проверяются прямо здесь и «разрешить всегда» их не
обходит (`S132-07`). Секреты ACP-клиента (`S134-25`) живут только в
`ClientSecretStore` в памяти; наружу и в ответы уходят лишь имена.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, IO

from harness import __version__
from harness.acp_secrets import ClientSecretStore
from harness.approvals import ApprovalPolicy
from harness.atomic_write import atomic_write_text
from harness.config import Config
from harness.loop import Deps, Report, run_task
from harness.session import new_session_id
from harness.stop import CancelToken

ACP_PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 1024 * 1024
MAX_PROMPT_CHARS = 200_000
MAX_SERVERS = 32
MAX_TRANSCRIPT_TURNS = 10
MAX_TRANSCRIPT_CHARS = 2000
DEFAULT_PERMISSION_TIMEOUT_S = 600.0
PERMISSION_OPTIONS = (
    {"optionId": "allow_once", "name": "Разрешить один раз", "kind": "allow_once"},
    {"optionId": "allow_always", "name": "Разрешить в этой ACP-сессии", "kind": "allow_always"},
    {"optionId": "reject_once", "name": "Отклонить", "kind": "reject_once"},
)
_TOOL_KINDS = {
    "read": "read", "grep": "search", "search_text": "search", "search_files": "search",
    "code_search": "search", "skill_view": "read", "todo_read": "read",
    "write": "edit", "plan_write": "edit",
    "browser_open": "fetch", "browser_click": "other", "browser_type": "other",
    "browser_screenshot": "fetch", "web_search": "search", "web_fetch": "fetch",
    "mcp_call": "other", "spawn": "other", "wait_children": "other",
}
_FAILURE_MARKERS = ("ошибка", "запрещено", "отказ", "блок", "таймаут", "failed", "не выполнен")
_ACP_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


class AcpError(ValueError):
    """Некорректный ACP-запрос; код ошибки JSON-RPC задаёт вызывающий."""


@dataclass
class _Waiter:
    event: threading.Event = field(default_factory=threading.Event)
    message: dict[str, Any] | None = None


@dataclass
class AcpSession:
    session_id: str
    cwd: str
    turns: list[str] = field(default_factory=list)
    transcript: list[tuple[str, str]] = field(default_factory=list)
    cancel: CancelToken | None = None
    running: bool = False
    allow_always: set[str] = field(default_factory=set)
    open_calls: dict[str, dict[str, str]] = field(default_factory=dict)
    armed_call: dict[str, Any] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


def _tool_kind(action: str) -> str:
    return _TOOL_KINDS.get(action, "other")


def _failed_note(note: str) -> bool:
    lowered = note.casefold()
    return any(marker in lowered for marker in _FAILURE_MARKERS)


def _secret_name(prefix: str, *parts: str) -> str:
    raw = "_".join([prefix, *parts])
    cleaned = "".join(char if char.isalnum() or char == "_" else "_" for char in raw).upper()
    return cleaned if cleaned[:1].isalpha() else f"S_{cleaned}"


class AcpServer:
    """Один stdio ACP-сервер; сессии движка живут в `cfg.session.dir`."""

    def __init__(
        self,
        cfg: Config,
        *,
        deps: Deps,
        stdin: IO[str] | None = None,
        stdout: IO[str] | None = None,
        secrets: ClientSecretStore | None = None,
        approval_mode: str = "careful",
        permission_timeout_s: float = DEFAULT_PERMISSION_TIMEOUT_S,
        run_task_fn: Callable[[Config, Deps, str, str], Report] = run_task,
        clock: Callable[[], float] = time.monotonic,
        wait_progress_interval_s: float = 5.0,
        active_workers_provider: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        import sys

        self.cfg = cfg
        self._deps = deps
        self._stdin = stdin if stdin is not None else sys.stdin
        self._stdout = stdout if stdout is not None else sys.stdout
        self.secrets = secrets if secrets is not None else ClientSecretStore()
        self._approval_mode = approval_mode
        self._permission_timeout_s = max(1.0, float(permission_timeout_s))
        self._run_task = run_task_fn
        self._clock = clock
        self._wait_progress_interval_s = max(0.0, float(wait_progress_interval_s))
        self._active_workers_provider = active_workers_provider
        self._policy = ApprovalPolicy.from_config(cfg)
        self._sessions: dict[str, AcpSession] = {}
        self._waiters: dict[str, _Waiter] = {}
        self._progress_stops: dict[tuple[str, str], threading.Event] = {}
        self._threads: list[threading.Thread] = []
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._closed = False

    # --- транспорт ---------------------------------------------------------------------------------------------
    def _write(self, message: dict[str, Any]) -> None:
        line = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            self._stdout.write(line + "\n")
            self._stdout.flush()

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"method": method, "params": params})

    def _error(self, request_id: Any, code: int, message: str) -> None:
        self._write({"id": request_id, "error": {"code": code, "message": self.secrets.redact_text(message)}})

    def _ok(self, request_id: Any, result: dict[str, Any]) -> None:
        self._write({"id": request_id, "result": result})

    # --- цикл --------------------------------------------------------------------------------------------------
    def serve(self) -> int:
        try:
            for raw in self._stdin:
                if len(raw.encode("utf-8", errors="replace")) > MAX_LINE_BYTES:
                    self._error(None, -32600, "ACP frame exceeds the line limit")
                    continue
                line = raw.strip()
                if not line:
                    continue
                self._dispatch(line)
        finally:
            self._shutdown()
        return 0

    def _shutdown(self) -> None:
        with self._state_lock:
            self._closed = True
            sessions = list(self._sessions.values())
            threads = list(self._threads)
            progress_stops = list(self._progress_stops.values())
            self._progress_stops.clear()
        for stop_ev in progress_stops:
            stop_ev.set()
        for session in sessions:
            if session.cancel is not None:
                session.cancel.request("interrupt", reason="eof")
        with self._state_lock:
            waiters = list(self._waiters.values())
            self._waiters.clear()
        for waiter in waiters:
            waiter.event.set()
        for thread in threads:
            thread.join(timeout=5.0)

    def _dispatch(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self._error(None, -32700, "ACP parse error")
            return
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            self._error(None, -32600, "ACP requires a JSON-RPC 2.0 object")
            return
        method = message.get("method")
        if isinstance(method, str):
            params = message.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                self._error(message.get("id"), -32602, "ACP params must be an object")
                return
            request_id = message.get("id")
            if method == "session/prompt":
                if request_id is None:
                    self._error(None, -32600, "session/prompt requires an id")
                    return
                thread = threading.Thread(target=self._prompt, args=(request_id, params), daemon=True,
                                          name=f"acp-prompt-{request_id}")
                with self._state_lock:
                    self._threads.append(thread)
                thread.start()
                return
            if request_id is None:
                self._notification(method, params)
                return
            try:
                result = self._request(method, params)
            except AcpError as exc:
                self._error(request_id, -32602, str(exc))
            except Exception as exc:  # noqa: BLE001 — сервер не должен падать на одном запросе
                self._error(request_id, -32603, f"ACP internal error: {type(exc).__name__}")
            else:
                self._ok(request_id, result)
            return
        if "id" in message:
            self._resolve_response(message)
            return
        self._error(None, -32600, "ACP message has neither method nor id")

    def _notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/cancel":
            return
        session = self._session(params.get("sessionId"))
        if session is None:
            return
        if session.cancel is not None:
            session.cancel.request("interrupt", reason="acp_cancel")
        self._stop_session_progress(session.session_id)
        self._cancel_waiters(session.session_id)

    def _resolve_response(self, message: dict[str, Any]) -> None:
        with self._state_lock:
            waiter = self._waiters.get(str(message.get("id")))
            if waiter is None or waiter.event.is_set():
                return
            waiter.message = message
            waiter.event.set()

    def _cancel_waiters(self, session_id: str) -> None:
        prefix = f"perm:{session_id}:"
        with self._state_lock:
            waiters = [waiter for key, waiter in self._waiters.items() if key.startswith(prefix)]
        for waiter in waiters:
            waiter.event.set()

    # --- методы ------------------------------------------------------------------------------------------------
    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": False, "audio": False, "embeddedContext": False},
                },
                "authMethods": [],
                "agentInfo": {"name": "sqwidix", "version": __version__},
            }
        if method == "session/new":
            return self._session_new(params)
        if method == "session/load":
            return self._session_load(params)
        if method == "session/close":
            session_id = params.get("sessionId")
            if isinstance(session_id, str):
                with self._state_lock:
                    self._sessions.pop(session_id, None)
            return {}
        raise AcpError(f"ACP method не поддерживается: {method}")

    def _session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        cwd = params.get("cwd")
        if not isinstance(cwd, str) or not cwd or "\x00" in cwd:
            raise AcpError("session/new требует строковый cwd")
        servers = params.get("mcpServers") or []
        if not isinstance(servers, list) or len(servers) > MAX_SERVERS:
            raise AcpError("session/new: mcpServers — массив до 32 серверов")
        self._remember_client_secrets(servers)
        session = AcpSession(session_id=f"acp-{secrets.token_hex(16)}", cwd=cwd)
        with self._state_lock:
            self._sessions[session.session_id] = session
        self._write_binding(session)
        return {"sessionId": session.session_id}

    def _session_load(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not _ACP_ID.fullmatch(session_id):
            raise AcpError("session/load требует корректный sessionId")
        with self._state_lock:
            session = self._sessions.get(session_id)
        if session is None:
            binding = self._read_binding(session_id)
            if binding is None:
                raise AcpError("session/load: сессия не найдена")
            session = AcpSession(session_id=session_id, cwd=str(params.get("cwd") or binding.get("cwd") or ""),
                                 turns=[turn for turn in binding.get("turns") or [] if isinstance(turn, str)])
            with self._state_lock:
                self._sessions[session_id] = session
        return {"sessionId": session_id}

    # --- S134-25: на диске — только идентификаторы ходов, без секретов и заголовков ---
    def _binding_path(self, session_id: str) -> Path:
        return Path(self.cfg.session.dir) / "acp" / f"{session_id}.json"

    def _write_binding(self, session: AcpSession) -> None:
        path = self._binding_path(session.session_id)
        atomic_write_text(path, json.dumps({"version": 1, "sessionId": session.session_id, "cwd": session.cwd,
                                            "turns": session.turns}, ensure_ascii=False) + "\n",
                          mode=0o600, create_parents=True)

    def _read_binding(self, session_id: str) -> dict[str, Any] | None:
        path = self._binding_path(session_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("sessionId") != session_id:
            return None
        return data

    def _remember_client_secrets(self, servers: list[Any]) -> None:
        """S134-25: значения заголовков клиента — только в память; в сессию не пишутся."""
        for entry in servers:
            if not isinstance(entry, dict):
                continue
            headers = entry.get("headers")
            if not isinstance(headers, dict):
                continue
            server_name = str(entry.get("name") or "server")
            for key, value in headers.items():
                if not isinstance(key, str) or not isinstance(value, str) or not value:
                    continue
                try:
                    self.secrets.add(_secret_name("HEADER", server_name, key), value)
                except ValueError:
                    continue

    def _prompt_text(self, params: dict[str, Any]) -> str:
        blocks = params.get("prompt")
        if not isinstance(blocks, list) or not blocks:
            raise AcpError("session/prompt требует непустой prompt (content blocks)")
        parts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str):
                raise AcpError("session/prompt принимает только текстовые content blocks")
            parts.append(block["text"])
        text = "\n".join(parts).strip()
        if not text:
            raise AcpError("session/prompt: пустой текст")
        if len(text) > MAX_PROMPT_CHARS:
            raise AcpError("session/prompt: текст слишком длинный")
        return text

    def _prompt(self, request_id: Any, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId")
        session = self._session(session_id) if isinstance(session_id, str) else None
        if session is None:
            self._error(request_id, -32001, "session/prompt: неизвестная сессия")
            return
        try:
            text = self._prompt_text(params)
        except AcpError as exc:
            self._error(request_id, -32602, str(exc))
            return
        with session.lock:
            if session.running:
                self._error(request_id, -32002, "session/prompt: сессия уже выполняет ход")
                return
            session.running = True
            token = CancelToken()
            session.cancel = token
        try:
            task = self._task_text(session, text)
            deps = replace(
                self._deps,
                approval_mode=self._approval_mode,
                cancel=token,
                should_stop=lambda: token.is_set,
                confirm_action=lambda action, label, reason: self._confirm(session, action, label, reason),
                action_observer=lambda event: self._tool_event(session, event),
                out=lambda _text: None,
                non_interactive=False,
            )
            report = self._run_task(self.cfg, deps, task, new_session_id())
            self._stop_session_progress(session.session_id)
            self._finalize_open_calls(session)
            summary = self.secrets.redact_text(report.summary)
            session.transcript.append(("user", text[:MAX_TRANSCRIPT_CHARS]))
            session.transcript.append(("assistant", summary[:MAX_TRANSCRIPT_CHARS]))
            del session.transcript[:-2 * MAX_TRANSCRIPT_TURNS * 2]
            session.turns.append(report.session)
            self._write_binding(session)
            self._notify("session/update", {
                "sessionId": session.session_id,
                "update": {"sessionUpdate": "agent_message_chunk",
                           "content": {"type": "text", "text": summary}},
            })
            # ACP cancel wins over a finish the model produced after the request:
            # the owner asked to stop, so the prompt result is `cancelled`.
            self._ok(request_id, {"stopReason": "cancelled" if token.is_set else _stop_reason(report)})
        except Exception as exc:  # noqa: BLE001 — ошибка хода возвращается клиенту, сервер живёт
            self._stop_session_progress(session.session_id)
            self._finalize_open_calls(session)
            self._error(request_id, -32603, f"session/prompt failed: {type(exc).__name__}")
        finally:
            self._stop_session_progress(session.session_id)
            self._finalize_open_calls(session)
            session.cancel = None
            with session.lock:
                session.running = False

    def _task_text(self, session: AcpSession, text: str) -> str:
        if not session.transcript:
            return text
        lines = ["История этой ACP-сессии (предыдущие ходы):"]
        for role, content in session.transcript:
            lines.append(f"{role}: {content}")
        lines += ["", "Текущий запрос владельца:", text]
        return "\n".join(lines)

    def _session(self, session_id: Any) -> AcpSession | None:
        if not isinstance(session_id, str):
            return None
        with self._state_lock:
            return self._sessions.get(session_id)

    # --- ACP-события -------------------------------------------------------------------------------------------
    def _active_workers_snapshot(self) -> list[dict[str, Any]]:
        if self._active_workers_provider is None:
            return []
        try:
            workers = self._active_workers_provider()
            if isinstance(workers, list):
                return [dict(w) if isinstance(w, dict) else {"worker_id": str(w)} for w in workers]
        except Exception:  # noqa: BLE001 — progress snapshot must never crash ACP server
            pass
        return []

    def _start_wait_progress(self, session: AcpSession, call_id: str, title: str) -> None:
        if self._wait_progress_interval_s <= 0:
            return
        key = (session.session_id, call_id)
        stop_ev = threading.Event()
        with self._state_lock:
            prev = self._progress_stops.pop(key, None)
            self._progress_stops[key] = stop_ev
        if prev is not None:
            prev.set()
        started = self._clock()
        interval = max(0.01, self._wait_progress_interval_s)

        def _ticker() -> None:
            while not stop_ev.wait(interval):
                if self._closed or (session.cancel is not None and session.cancel.is_set):
                    break
                workers = self._active_workers_snapshot()
                elapsed_s = round(max(0.0, self._clock() - started), 3)
                self._notify("session/update", {
                    "sessionId": session.session_id,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": call_id,
                        "title": title,
                        "kind": _tool_kind("wait_children"),
                        "status": "in_progress",
                        "progress": {
                            "elapsed_s": elapsed_s,
                            "active_workers": workers,
                            "active_count": len(workers),
                        },
                    },
                })

        thread = threading.Thread(target=_ticker, name=f"acp-progress-{call_id}", daemon=True)
        with self._state_lock:
            self._threads.append(thread)
        thread.start()

    def _stop_wait_progress(self, session_id: str, call_id: str) -> None:
        with self._state_lock:
            stop_ev = self._progress_stops.pop((session_id, call_id), None)
        if stop_ev is not None:
            stop_ev.set()

    def _stop_session_progress(self, session_id: str) -> None:
        with self._state_lock:
            keys = [k for k in self._progress_stops if k[0] == session_id]
            stops = [self._progress_stops.pop(k) for k in keys]
        for stop_ev in stops:
            stop_ev.set()

    @staticmethod
    def _event_call_id(event: dict[str, Any], action: str) -> str:
        explicit = event.get("toolCallId") or event.get("tool_call_id")
        if isinstance(explicit, str) and explicit:
            return explicit
        return f"call-{event.get('step', 0)}-{action}"

    def _announce_tool_pending(self, session: AcpSession, call_id: str, title: str, kind: str) -> None:
        """Emit the ACP v1 pending tool call before asking permission for its stable id."""
        if call_id in session.open_calls:
            return
        session.open_calls[call_id] = {"title": title, "kind": kind, "status": "pending"}
        self._notify("session/update", {
            "sessionId": session.session_id,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": title,
                "kind": kind,
                "status": "pending",
            },
        })

    def _finalize_open_calls(self, session: AcpSession) -> None:
        """Close every orphaned pending/in-progress call with a terminal failed update."""
        open_calls = session.open_calls
        session.open_calls = {}
        session.armed_call = None
        if not open_calls:
            return
        text = self.secrets.redact_text("ACP: действие не завершено (ход остановлен)")[:2000]
        for call_id, info in open_calls.items():
            title = self.secrets.redact_text(str(info.get("title") or ""))
            kind = str(info.get("kind") or "other")
            try:
                self._notify("session/update", {
                    "sessionId": session.session_id,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": call_id,
                        "title": title,
                        "kind": kind,
                        "status": "failed",
                        "content": [{"type": "content",
                                     "content": {"type": "text", "text": text}}],
                    },
                })
            except Exception:  # noqa: BLE001 — closing an open call must not crash shutdown
                pass

    def _tool_event(self, session: AcpSession, event: dict[str, Any]) -> None:
        action = str(event.get("action") or "")
        if action in ("finish", ""):
            return
        call_id = self._event_call_id(event, action)
        title = self.secrets.redact_text(str(event.get("label") or action))
        kind = _tool_kind(action)
        phase = event.get("phase")
        if phase == "pending":
            # Armed by the loop before confirm_action; emitted to the client only when
            # the client actually has to be asked (allow_always/saved decisions skip it).
            session.armed_call = {"toolCallId": call_id, "title": title, "kind": kind}
            return
        if phase == "start":
            existing = session.open_calls.get(call_id)
            if existing is not None:
                existing.update({"title": title, "kind": kind, "status": "in_progress"})
                update: dict[str, Any] = {
                    "sessionUpdate": "tool_call_update", "toolCallId": call_id,
                    "title": title, "kind": kind, "status": "in_progress",
                }
            else:
                session.open_calls[call_id] = {"title": title, "kind": kind, "status": "in_progress"}
                update = {
                    "sessionUpdate": "tool_call", "toolCallId": call_id,
                    "title": title, "kind": kind, "status": "in_progress",
                }
            if session.armed_call and session.armed_call.get("toolCallId") == call_id:
                session.armed_call = None
            self._notify("session/update", {"sessionId": session.session_id, "update": update})
            if action == "wait_children":
                self._start_wait_progress(session, call_id, title)
            return
        if phase == "progress":
            workers = event.get("active_workers")
            if not isinstance(workers, list):
                workers = self._active_workers_snapshot()
            elapsed = event.get("elapsed_s", 0.0)
            self._notify("session/update", {"sessionId": session.session_id, "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "title": title,
                "kind": kind,
                "status": "in_progress",
                "progress": {
                    "elapsed_s": round(float(elapsed), 3) if isinstance(elapsed, (int, float)) else 0.0,
                    "active_workers": workers,
                    "active_count": len(workers),
                },
            }})
            return
        self._stop_wait_progress(session.session_id, call_id)
        note = str(event.get("note") or "")
        session.open_calls.pop(call_id, None)
        if session.armed_call and session.armed_call.get("toolCallId") == call_id:
            session.armed_call = None
        update = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": call_id,
            "title": title,
            "kind": kind,
            "status": "failed" if _failed_note(note) else "completed",
            "content": [{"type": "content",
                         "content": {"type": "text", "text": self.secrets.redact_text(note)[:2000]}}],
        }
        self._notify("session/update", {"sessionId": session.session_id, "update": update})

    def _confirm(self, session: AcpSession, action: Any, label: str, reason: str) -> bool:
        human = self._policy.human_reason(action, Path(self.cfg.workspace.root)) is not None
        if not human and action.type in session.allow_always:
            return True
        armed = session.armed_call or {}
        call_id = armed.get("toolCallId") if isinstance(armed, dict) else None
        if not isinstance(call_id, str) or not call_id:
            call_id = f"call-{secrets.token_hex(6)}"
        title = self.secrets.redact_text(label)[:200]
        kind = _tool_kind(action.type)
        self._announce_tool_pending(session, call_id, title, kind)
        if session.armed_call and session.armed_call.get("toolCallId") == call_id:
            session.armed_call = None
        request_id = f"perm:{session.session_id}:{secrets.token_hex(8)}"
        waiter = _Waiter()
        with self._state_lock:
            self._waiters[request_id] = waiter
        try:
            self._write({"id": request_id, "method": "session/request_permission", "params": {
                "sessionId": session.session_id,
                "toolCall": {
                    "toolCallId": call_id,
                    "title": title,
                    "kind": kind,
                    "status": "pending",
                },
                "options": [dict(option) for option in PERMISSION_OPTIONS],
                # The owner sees the same reason the engine would show; secrets already redacted.
                "reason": self.secrets.redact_text(reason)[:500],
            }})
            deadline = self._clock() + self._permission_timeout_s
            while not waiter.event.wait(0.1):
                if self._closed or (session.cancel is not None and session.cancel.is_set):
                    return False
                if self._clock() >= deadline:
                    return False
            message = waiter.message or {}
            result = message.get("result")
            if not isinstance(result, dict):
                return False
            outcome = result.get("outcome")
            if not isinstance(outcome, dict) or outcome.get("outcome") != "selected":
                return False
            option_id = outcome.get("optionId")
            if option_id == "allow_once":
                return True
            if option_id == "allow_always" and not human:
                session.allow_always.add(action.type)
                return True
            return False
        finally:
            with self._state_lock:
                self._waiters.pop(request_id, None)


def _stop_reason(report: Report) -> str:
    reason = report.stop_reason
    if reason == "finish":
        return "end_turn"
    if reason in {"stopped", "input_required"}:
        return "cancelled"
    if reason in {"permission_required", "secret_required", "protocol_errors", "invalid_role_result"}:
        return "refusal"
    if reason in {"steps", "minutes", "usd", "seconds_exhausted", "cycles_exhausted", "tool_timeouts",
                  "hard_usd", "model_error", "crash"}:
        return "max_turn_requests"
    return "end_turn" if not report.partial else "max_turn_requests"
