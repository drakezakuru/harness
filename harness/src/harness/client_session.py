"""Owner session and server-run core for the CLI: exit-code table, error classification, login from a secret file/environment.

Credentials never touch the config file or the output: the password comes from `SQWIDIX_OWNER_PASSWORD`
(legacy `HARNESS_OWNER_PASSWORD`) or a 0600 `password_file` (`OWNER_PASSWORD=...`); cookie and CSRF stay inside `HttpSwarmdeckClient`. Exit codes follow
`codex` (0 success, 1 failure, 2 usage/config, 128+n signal) and add the owner-API outcomes below.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness._env import getenv
from harness.config import Config, ConfigError, read_secret_file
from harness.safety import redact

from .exit_codes import (
    EXIT_AUTH as EXIT_AUTH,
    EXIT_CODES as EXIT_CODES,
    EXIT_CONFLICT as EXIT_CONFLICT,
    EXIT_INTERRUPTED as EXIT_INTERRUPTED,
    EXIT_OK as EXIT_OK,
    EXIT_PARTIAL as EXIT_PARTIAL,
    EXIT_UNAVAILABLE as EXIT_UNAVAILABLE,
    EXIT_UNKNOWN as EXIT_UNKNOWN,
    EXIT_USAGE as EXIT_USAGE,
)

_CONFLICT_CODES = {"stale_revision", "state_conflict", "idempotency_conflict", "cursor_expired", "stale_run",
                   "approval_required"}
_UNAVAILABLE_CODES = {"network_error", "dependency_unavailable", "authority_unavailable", "network_not_ready",
                      "rate_limited", "system_paused", "resource_wait", "unsupported_feature", "budget_unknown",
                      "budget_exceeded"}
_USAGE_CODES = {"not_found", "validation_error", "unsupported_schema", "payload_too_large"}


class RemotePluginUnavailableError(RuntimeError):
    """Raised when a [server]/[owner] operation runs without sqwidix-remote installed."""


def _require_owner_client_mod():
    try:
        from harness_remote import owner_client

        return owner_client
    except ModuleNotFoundError as exc:
        raise RemotePluginUnavailableError(
            "серверный режим ([server]/[owner]) требует пакета sqwidix-remote; "
            "установите: pip install 'sqwidix[remote]'"
        ) from exc


def classify(exc: BaseException) -> tuple[int, str]:
    """(exit code, short machine code) of a client failure. Messages and bodies are never rendered."""
    if isinstance(exc, RemotePluginUnavailableError):
        return EXIT_UNAVAILABLE, "remote_plugin_unavailable"
    oc_mod = sys.modules.get("harness_remote.owner_client")
    if oc_mod is not None and isinstance(exc, oc_mod.UnsupportedOwnerOperation):
        return EXIT_UNAVAILABLE, "unsupported_by_server"
    if oc_mod is not None and isinstance(exc, oc_mod.OwnerClientError):
        if exc.code == "operation_unknown":
            return EXIT_UNKNOWN, exc.code
        if exc.code in _CONFLICT_CODES:  # includes approval_required (403): a pending owner decision, not a failed login
            return EXIT_CONFLICT, exc.code
        if exc.login_required or exc.status in (401, 403):
            return EXIT_AUTH, exc.code if exc.code != "http_error" else ("unauthenticated" if exc.status == 401 else "forbidden")
        if exc.outcome_unknown:
            return EXIT_UNKNOWN, "outcome_unknown" if exc.status is None else exc.code
        if exc.status in (409, 410):
            return EXIT_CONFLICT, exc.code
        if exc.code in _UNAVAILABLE_CODES or (exc.status is not None and exc.status >= 500) or exc.status is None:
            return EXIT_UNAVAILABLE, exc.code
        if exc.status in (400, 404, 413, 422) or exc.code in _USAGE_CODES:
            return EXIT_USAGE, exc.code
        return EXIT_UNKNOWN, exc.code
    if isinstance(exc, ValueError):
        return EXIT_USAGE, "invalid_argument"
    if isinstance(exc, OSError):
        return EXIT_UNAVAILABLE, "os_error"
    return EXIT_UNKNOWN, type(exc).__name__


def describe(exc: BaseException) -> str:
    """One safe line for stderr: status, code and correlation id only."""
    code, name = classify(exc)
    extra = ""
    oc_mod = sys.modules.get("harness_remote.owner_client")
    if oc_mod is not None and isinstance(exc, oc_mod.OwnerClientError):
        extra = (f" http={exc.status}" if exc.status else "") + (f" correlation_id={exc.correlation_id}" if exc.correlation_id else "")
        if exc.outcome_unknown:
            extra += " outcome_unknown=true"
    return f"{name}{extra} (exit {code})"


def read_password(cfg: Config, environ: Mapping[str, str] | None = None) -> str:
    value = getenv("OWNER_PASSWORD", environ)
    if value:
        return value
    if cfg.owner is not None and cfg.owner.password_file:
        secret = read_secret_file(cfg.owner.password_file).get("OWNER_PASSWORD")
        if secret:
            return secret
    raise ConfigError("не задан пароль владельца: SQWIDIX_OWNER_PASSWORD или [owner].password_file (OWNER_PASSWORD=..., права 600)")


def open_owner_client(cfg: Config, *, environ: Mapping[str, str] | None = None, login: bool = True,
                      allow_loopback_http: bool = False) -> Any:
    """A logged-in owner client for `[owner]` (HTTPS; `allow_loopback_http` is a test-only argument, never an env switch)."""
    if cfg.owner is None:
        raise ConfigError("в конфигурации нет раздела [owner]: серверный режим не выбран")
    oc_mod = _require_owner_client_mod()
    env = os.environ if environ is None else environ
    try:
        client = oc_mod.HttpSwarmdeckClient(
            cfg.owner.api_base, timeout=cfg.owner.timeout,
            allow_loopback_http_for_tests=allow_loopback_http)
    except ValueError as exc:
        raise ConfigError(f"[owner].api_base: {exc}") from None
    if login:
        try:
            client.login(read_password(cfg, env))
        except oc_mod.OwnerClientError as exc:
            if exc.code == "network_error":  # login only opens a session: a lost reply is plain unavailability, not an unknown effect
                raise oc_mod.OwnerClientError(status=None, code="network_error", retryable=True) from None
            raise
    return client


def node_id_of(cfg: Config) -> str:
    """The server node UUID mapped to the local `[server]` label; a label is never converted implicitly."""
    if cfg.server is None:
        raise ConfigError("в конфигурации нет раздела [server]")
    from harness.profile import ProfileError

    try:
        return cfg.server.require_node_id()
    except ProfileError:
        raise ConfigError("[server].node_id: нужен UUID узла сервера для серверного режима") from None


def public(data: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: data.get(k) for k in keys}


# ---- server run / journal following (machine events follow the `codex exec --json` JSONL shape) ----------------

TERMINAL = frozenset({"done", "failed", "cancelled"})
QUIET = frozenset({"none", "not_entered", "quiescent"})
_STEP = re.compile(r"^(\S+) шаг (\d+): (\S+)(?: (.*))?$", re.S)
_REPORT = re.compile(r"^(\S+): ([^:]*): (.*)$", re.S)
ZERO_USAGE = {"input_tokens": 0, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "output_tokens": 0,
              "reasoning_output_tokens": 0, "usage_known": False}


class Sink:
    """stdout carries only machine events (`json_mode`) or the final message; everything else goes to stderr."""

    def __init__(self, json_mode: bool, stdout: Any, stderr: Any) -> None:
        self.json_mode, self._out, self._err = json_mode, stdout, stderr
        self._lock = threading.Lock()

    def event(self, obj: Mapping[str, Any]) -> None:
        with self._lock:
            if self.json_mode:
                self._out.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
                self._out.flush()
            else:
                self._err.write(human_line(obj) + "\n")
                self._err.flush()

    def diag(self, text: str) -> None:
        with self._lock:
            self._err.write(redact(text) + "\n")
            self._err.flush()

    def final(self, text: str) -> None:
        if self.json_mode:
            return
        with self._lock:
            self._out.write(text + ("" if text.endswith("\n") else "\n"))
            self._out.flush()


def human_line(ev: Mapping[str, Any]) -> str:
    item = ev.get("item") or {}
    kind = ev.get("type", "")
    if kind == "item.completed" and item.get("type") == "agent_message":
        return f"[{item.get('agent', 'agent')}] {item.get('text', '')}"
    if kind == "item.completed" and item.get("type") == "command_execution":
        return f"[{item.get('agent', 'agent')}] {item.get('command')} {item.get('aggregated_output', '')}".rstrip()
    if kind.startswith("item.") and item.get("type") == "error" or kind in ("error", "turn.failed"):
        return f"ошибка: {item.get('message') or ev.get('message') or (ev.get('error') or {}).get('message', '')}"
    if kind == "server.event":
        ev_kind = str(ev.get("kind") or "")
        summary = str(ev.get("summary") or "")
        if ev_kind in ("child.started", "child_started", "waiting_children"):
            from .observability import ProgressPhase, render_progress_line
            return render_progress_line(ProgressPhase.CHILD_RUNNING, label=f"{ev_kind}: {summary}" if summary else ev_kind)
        if ev_kind in ("provider.retry", "provider_retry", "waiting_model"):
            from .observability import ProgressPhase, render_progress_line
            return render_progress_line(ProgressPhase.WAITING_MODEL, label=f"{ev_kind}: {summary}" if summary else ev_kind)
        return f"· {ev_kind}: {summary}"
    if kind == "thread.started":
        return f"задача {ev.get('thread_id')}"
    return kind


class StateStore:
    """Durable per-task/per-command client state (cursor, command ids). Never holds credentials."""

    def __init__(self, cfg: Config) -> None:
        self.dir = Path(cfg.session.dir) / "server-tasks"

    def _path(self, name: str) -> Path:
        if not re.fullmatch(r"[0-9a-f-]{36}", name):
            raise ValueError("state key must be a UUID")
        return self.dir / f"{name}.json"

    def load(self, name: str) -> dict[str, Any]:
        try:
            data = json.loads(self._path(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, name: str, data: Mapping[str, Any]) -> None:
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(dict(data), fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def update(self, name: str, **fields: Any) -> dict[str, Any]:
        data = self.load(name)
        data.update(fields)
        self.save(name, data)
        return data


def map_event(ev: Mapping[str, Any], root_task_id: str) -> list[dict[str, Any]]:
    """One journal event -> codex-shaped JSONL objects (pure)."""
    kind, summary = str(ev.get("kind", "")), str(ev.get("summary", ""))
    base = {"id": f"item_{ev.get('cursor')}", "task_id": ev.get("task_id"), "run_id": ev.get("run_id")}
    if kind == "step_done":
        match = _STEP.match(summary)
        agent, action, note = (match.group(1), match.group(3), match.group(4) or "") if match else ("root", "step", summary)
        status = "declined" if note.startswith(("запрещено", "JEV: блок")) else "failed" if note.lower().startswith("ошиб") else "completed"
        item = {**base, "type": "command_execution", "agent": agent, "command": action, "aggregated_output": note,
                "exit_code": 1 if status == "failed" else 0, "status": status}
        return [{"type": "item.started", "item": {**item, "status": "in_progress", "exit_code": None}},
                {"type": "item.completed", "item": item}]
    if kind == "agent_report":
        match = _REPORT.match(summary)
        agent, reason, text = (match.group(1), match.group(2), match.group(3)) if match else ("root", "", summary)
        return [{"type": "item.completed", "item": {**base, "type": "agent_message", "agent": agent, "text": text,
                                                     "stop_reason": reason, "root": ev.get("task_id") == root_task_id}}]
    if kind in ("protocol_error", "crash") or kind.endswith("_error"):
        return [{"type": "item.completed", "item": {**base, "type": "error", "message": summary}}]
    return [{"type": "server.event", "kind": kind, "cursor": ev.get("cursor"), "task_id": ev.get("task_id"), "summary": summary}]


@dataclass
class FollowResult:
    logical: str = ""
    physical: str = ""
    outcome: str | None = None
    run_ids: list[str] = field(default_factory=list)  # runs of the ROOT task only, in journal order
    last_message: str | None = None
    stopped: bool = False  # the watcher was stopped (EOF/disconnect): the server run is untouched


def follow(client: Any, task_id: str, emit: Callable[[dict[str, Any]], None], store: StateStore, *,
           stop: threading.Event | None = None, poll: float = 1.0, settle: float = 15.0, read_retries: int = 3,
           sleep: Callable[[float], None] = time.sleep, until_terminal: bool = True,
           on_page: Callable[[dict[str, Any]], None] | None = None) -> FollowResult:
    """Read the harness journal from the persisted cursor until the task is terminal and its run is physically quiet.

    Only reads are retried (`retryable` GETs). The cursor is persisted after each page was handed to `emit`
    (at-least-once across a crash). `cursor_expired` is raised, never reset silently."""
    oc_mod = _require_owner_client_mod()
    result = FollowResult()
    state = store.load(task_id)
    cursor = state.get("cursor") if isinstance(state.get("cursor"), str) else None
    failures = 0
    quiet_since: float | None = None
    while True:
        if stop is not None and stop.is_set():
            result.stopped = True
            return result
        try:
            page = client.events(task_id, limit=200, cursor=cursor)
        except oc_mod.OwnerClientError as exc:
            if exc.code == "network_error" and not exc.outcome_unknown and failures < read_retries:
                failures += 1
                sleep(min(poll * failures, 5.0))
                continue
            raise
        failures = 0
        for ev in page["items"]:
            if ev.get("kind") == "agent_report" and ev.get("task_id") == task_id:
                m = _REPORT.match(str(ev.get("summary", "")))
                result.last_message = m.group(3) if m else str(ev.get("summary", ""))
            if ev.get("run_id") and ev.get("task_id") == task_id and ev["run_id"] not in result.run_ids:
                result.run_ids.append(ev["run_id"])
            for obj in map_event(ev, task_id):
                emit(obj)
        cursor = page["next_cursor"]
        store.update(task_id, cursor=cursor)
        if page["items"] and on_page is not None:
            on_page(page)
        result.logical = str((page.get("logical") or {}).get("state", ""))
        result.physical = str((page.get("physical") or {}).get("state", ""))
        if page.get("has_more"):
            continue
        if not until_terminal:
            return result
        if result.logical in TERMINAL:
            quiet_since = quiet_since if quiet_since is not None else time.monotonic()
            if result.physical in QUIET or time.monotonic() - quiet_since >= settle:
                return result
        else:
            quiet_since = None
        sleep(poll)


def outcome_exit(outcome: str | None, logical: str) -> int:
    if outcome == "completed" or (outcome is None and logical == "done"):
        return EXIT_OK
    return EXIT_PARTIAL


# ---- server run -----------------------------------------------------------------------------------------------------

@dataclass
class RunOptions:
    json_mode: bool = False
    output_last_message: str | None = None
    command_id: str | None = None
    detach: bool = False
    role: str = "coder"
    important: bool = False
    poll: float = 1.0
    settle: float = 15.0


def _fail(sink: Sink, exc: BaseException, *, command_id: str | None = None) -> int:
    code, name = classify(exc)
    message = describe(exc)
    sink.diag(f"ошибка: {message}")
    oc_mod = sys.modules.get("harness_remote.owner_client")
    if oc_mod is not None and isinstance(exc, oc_mod.OwnerClientError) and exc.outcome_unknown and command_id:
        sink.diag(f"результат неизвестен; повторите ТОТ ЖЕ запрос явно: --command-id {command_id}")
    sink.event({"type": "error", "message": message, "exit_code": code, "code": name})
    return code


def write_last_message(path: str | None, text: str | None, sink: Sink) -> None:
    if not path:
        return
    try:
        target = Path(path)
        fd, tmp = tempfile.mkstemp(dir=target.parent if str(target.parent) else ".", prefix=".olm-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(redact(text or ""))
        os.replace(tmp, target)
    except OSError as exc:
        sink.diag(f"не удалось записать --output-last-message: {type(exc).__name__}")


def _result_entries(result: Any) -> list[dict[str, str]]:
    changes = [{"path": f.path, "kind": "update"} for f in result.files]
    changes += [{"path": p, "kind": "delete"} for p in result.deleted]
    return changes


def stage_run_output(cfg: Config, result: Any, *, staging_id: str, key_resolver: Any,
                     known_hosts_lines: Any, runner: Any, base_hashes: Mapping[str, str] | None = None,
                     input_ref: str | None = None):
    """Stage a verified delta and persist only baseline hashes proven to match its input revision."""
    from harness_remote.sync_preview import PreviewError, _root
    from harness_remote.sync_transport import (
        TransportError,
        WorkspaceRevision,
        _save_local_revision,
        download_run_result,
        load_local_revision,
    )

    assert cfg.server is not None
    owner_id = cfg.server.owner_id
    try:
        root = _root(cfg.workspace.root)
        previous = load_local_revision(root, staging_id)
        if previous is not None and (
            previous.owner_id, previous.server_id, previous.staging_id, previous.revision,
            previous.manifest_sha256, previous.destination,
        ) != (owner_id, cfg.server.server_id, staging_id, result.input_revision,
              result.input_digest, result.remote_path):
            raise TransportError("local staging receipt belongs to another result; use a new staging id")
        saved = StateStore(cfg).load(result.task_id)
        if input_ref != result.input_revision or base_hashes is None:
            base_hashes = saved.get("base_hashes") if saved.get("workspace_revision") == result.input_revision else None
        touched = {f.path for f in result.files} | set(result.deleted)
        base = {p: h for p, h in base_hashes.items() if p in touched} if isinstance(base_hashes, Mapping) else {}
        downloaded = download_run_result(
            cfg, owner_id=owner_id, result=result, staging_id=staging_id, key_resolver=key_resolver,
            known_hosts_lines=known_hosts_lines, runner=runner, reuse_existing=True,
        )
        if previous is not None and previous.result_hashes is not None and (
            previous.result_hashes != downloaded.download.file_hashes
        ):
            raise TransportError("server result differs from the saved staging receipt; use a new staging id")
        if previous is None or previous.result_hashes is None or (not previous.file_hashes and base):
            _save_local_revision(root, WorkspaceRevision(
                revision=result.input_revision, server_id=cfg.server.server_id, owner_id=owner_id,
                staging_id=staging_id, manifest_sha256=result.input_digest, files_count=result.files_count,
                total_bytes=result.total_bytes, destination=result.remote_path, created_at=time.time(),
                file_hashes=(previous.file_hashes if previous else {}) or base,
                result_hashes=downloaded.download.file_hashes,
            ))
        return downloaded
    except (OSError, PreviewError) as exc:
        raise TransportError("could not persist or read local run staging") from exc


def fetch_run_outputs(cfg: Config, client: Any, run_ids: list[str], *, key_resolver: Any, known_hosts_lines: Any,
                      runner: Any, base_hashes: Mapping[str, str] | None = None, input_ref: str | None = None,
                      sink: Any) -> tuple[int, dict[str, Any] | None]:
    """Server result manifest -> verified download into a NEW staging -> local three-way diff. Never applies anything.

    Returns (exit code, summary). 3 = the diff has conflicts, 0 otherwise; failures are classified."""
    from harness_remote.owner_client import OwnerClientError
    from harness_remote.sync_transport import TransportError, compute_local_diff

    assert cfg.server is not None
    result = None
    for run_id in reversed(run_ids):
        try:
            result = client.run_result(run_id)
            break
        except OwnerClientError as exc:
            if exc.status == 404:
                continue
            raise
    if result is None:
        return EXIT_OK, None
    if (result.files or result.deleted) and (key_resolver is None or known_hosts_lines is None):
        sink.diag("результат есть на сервере, но не скачан: нужны --key-file и --known-hosts (или SQWIDIX_SSH_KEY_FILE/SQWIDIX_KNOWN_HOSTS)")
        return EXIT_UNAVAILABLE, {"run_id": result.run_id, "downloaded": False}
    changes = _result_entries(result)
    staging_id = "run-" + result.run_id.replace("-", "")[:24]
    item = {"id": "file_change_" + result.run_id, "type": "file_change", "changes": changes, "status": "in_progress",
            "run_id": result.run_id, "result_digest": result.result_digest}
    sink.event({"type": "item.started", "item": item})
    summary: dict[str, Any] = {"run_id": result.run_id, "staging_id": staging_id, "result_digest": result.result_digest,
                               "files": len(result.files), "deleted": list(result.deleted)}
    try:
        if result.files or result.deleted:
            stage_run_output(cfg, result, staging_id=staging_id, key_resolver=key_resolver,
                             known_hosts_lines=known_hosts_lines, runner=runner, base_hashes=base_hashes,
                             input_ref=input_ref)
            diff = compute_local_diff(cfg, owner_id=cfg.server.owner_id, staging_id=staging_id)
            summary.update(added=list(diff.added), modified=list(diff.modified), conflicts=list(diff.conflicts),
                           deleted_remote=list(diff.deleted))
        else:
            summary.update(added=[], modified=[], conflicts=[], deleted_remote=[])
    except TransportError as exc:
        sink.diag(f"результат не скачан/не сверен: {redact(str(exc))}")
        sink.event({"type": "item.completed", "item": {**item, "status": "failed", "message": "download_failed"}})
        return EXIT_UNAVAILABLE, summary
    sink.event({"type": "item.completed", "item": {**item, "status": "completed", "staging_id": staging_id,
                                                    "conflicts": summary["conflicts"]}})
    sink.diag(f"результат в staging {staging_id}: harness sync diff --staging-id {staging_id}; "
              f"применить: harness sync apply --staging-id {staging_id}")
    return (EXIT_CONFLICT if summary["conflicts"] else EXIT_OK), summary


def server_run(cfg: Config, client: Any, goal: str, opts: RunOptions, sink: Sink, *, key_resolver: Any,
               known_hosts_lines: Any, runner: Any, stop: threading.Event | None = None,
               sleep: Callable[[float], None] = time.sleep) -> int:
    """upload active revision -> create harness Task -> events -> results. Returns a classified exit code."""
    from harness_remote.owner_client import OwnerClientError
    from harness_remote.sync_transport import snapshot_source
    from .upload_client import UploadError, run_upload

    store = StateStore(cfg)
    assert cfg.server is not None
    node_id = cfg.server.require_node_id()
    command_id = opts.command_id or str(uuid.uuid4())
    try:
        uuid.UUID(command_id)
    except ValueError:
        sink.diag("ошибка: --command-id должен быть UUID")
        return 2
    goal_sha = hashlib.sha256(goal.encode()).hexdigest()
    state = store.load(command_id)
    identity = {"goal_sha256": goal_sha, "owner_id": cfg.server.owner_id, "node_id": node_id,
                "role": opts.role, "important": opts.important}
    if state and {k: state.get(k) for k in identity} != identity:
        sink.diag("ошибка: этот --command-id уже использован с другим запросом (цель/владелец/узел)")
        sink.event({"type": "error", "message": "command_id_reused_with_different_payload", "exit_code": EXIT_CONFLICT})
        return EXIT_CONFLICT
    base_hashes: dict[str, str] = dict(state.get("base_hashes") or {})
    try:
        if not state.get("task_id"):
            if not state.get("workspace_revision"):
                staging_label = "run-" + command_id.replace("-", "")[:24]
                snapshot = snapshot_source(cfg, owner_id=cfg.server.owner_id, staging_id=staging_label)
                try:
                    base_hashes = {e.path: e.sha256 for e in snapshot.entries}
                    sink.diag(f"загрузка рабочей папки: файлов={snapshot.files_count}")
                    outcome = run_upload(cfg, client, owner_id=cfg.server.owner_id, staging_label=staging_label,
                                         key_resolver=key_resolver, known_hosts_lines=known_hosts_lines or [],
                                         runner=runner, snapshot=snapshot)
                finally:
                    snapshot.cleanup()
                if outcome.source_changed:
                    sink.diag("ошибка: рабочая папка изменилась во время загрузки; ничего не запущено")
                    return EXIT_CONFLICT
                if not outcome.active:
                    sink.diag(f"ошибка: загрузка не активна (state={outcome.state}, unknown={outcome.unknown_effect}, "
                              f"error={outcome.error_code}); повторите команду")
                    return EXIT_UNKNOWN if outcome.state == "unknown" else EXIT_PARTIAL
                state = store.update(command_id, **identity, workspace_revision=outcome.workspace_revision,
                                     base_hashes=base_hashes)
            if not state.get("chat_session_id"):
                chat = client.create_chat_session("harness run")
                state = store.update(command_id, chat_session_id=chat)
            created = client.create_task(command_id, goal, node_id=node_id, chat_session_id=state["chat_session_id"],
                                         workspace_revision=state["workspace_revision"], role=opts.role,
                                         important=opts.important)
            state = store.update(command_id, task_id=created["task_id"])
    except (OwnerClientError, UploadError, ValueError, OSError) as exc:
        return _fail(sink, exc, command_id=command_id)
    except Exception as exc:  # noqa: BLE001 — TransportError/ProfileError are definite refusals
        code = 1
        sink.diag(f"ошибка: {type(exc).__name__}: {redact(str(exc))[:300]}")
        sink.event({"type": "error", "message": type(exc).__name__, "exit_code": code})
        return code
    task_id = state["task_id"]
    store.update(task_id, command_id=command_id, workspace_revision=state["workspace_revision"], base_hashes=base_hashes)
    sink.event({"type": "thread.started", "thread_id": task_id, "command_id": command_id,
                "workspace_revision": state["workspace_revision"]})
    sink.event({"type": "turn.started"})
    if opts.detach:
        sink.event({"type": "turn.completed", "usage": dict(ZERO_USAGE), "detached": True})
        return EXIT_OK
    return watch_and_finish(cfg, client, task_id, opts, sink, store=store, key_resolver=key_resolver,
                            known_hosts_lines=known_hosts_lines, runner=runner, stop=stop, sleep=sleep)


def watch_and_finish(cfg: Config, client: Any, task_id: str, opts: RunOptions, sink: Sink, *, store: StateStore,
                     key_resolver: Any, known_hosts_lines: Any, runner: Any, stop: threading.Event | None = None,
                     sleep: Callable[[float], None] = time.sleep) -> int:
    oc_mod = _require_owner_client_mod()
    try:
        followed = follow(client, task_id, sink.event, store, stop=stop, poll=opts.poll, settle=opts.settle, sleep=sleep)
    except KeyboardInterrupt:
        sink.diag(f"наблюдение прервано; серверная задача {task_id} продолжается "
                  f"(harness sessions resume {task_id}; отмена только явно: harness sessions cancel {task_id})")
        return 130
    except oc_mod.OwnerClientError as exc:
        sink.diag(f"наблюдение потеряно; серверная задача {task_id} НЕ отменена: harness sessions resume {task_id}")
        return _fail(sink, exc)
    if followed.stopped:
        sink.diag(f"наблюдение остановлено; серверная задача {task_id} продолжается")
        return EXIT_OK
    try:
        summary = client.task_result(task_id)
    except oc_mod.OwnerClientError as exc:
        return _fail(sink, exc)
    outcome = (summary or {}).get("outcome") if isinstance(summary, dict) else None
    snapshot = None
    try:
        snapshot = client.get_task(task_id)
    except oc_mod.OwnerClientError:
        pass
    outcome = (snapshot or {}).get("result_outcome") or outcome
    text = (summary or {}).get("summary") if isinstance(summary, dict) else None
    last = followed.last_message or text
    code = outcome_exit(outcome, followed.logical)
    if not followed.logical or followed.logical not in TERMINAL:
        code = EXIT_UNKNOWN
    sink.event({"type": "item.completed", "item": {"id": "final_" + task_id, "type": "agent_message",
                                                    "text": text or last or "", "outcome": outcome}})
    revision = (store.load(task_id).get("workspace_revision") or "")
    base = store.load(task_id).get("base_hashes") or {}
    if followed.run_ids and cfg.server is not None and code in (EXIT_OK, EXIT_PARTIAL):
        try:
            rc, _ = fetch_run_outputs(cfg, client, followed.run_ids, key_resolver=key_resolver,
                                      known_hosts_lines=known_hosts_lines, runner=runner, base_hashes=base,
                                      input_ref=revision, sink=sink)
        except oc_mod.OwnerClientError as exc:
            rc = _fail(sink, exc)
        except Exception as exc:  # noqa: BLE001
            sink.diag(f"результат не получен: {type(exc).__name__}: {redact(str(exc))[:200]}")
            rc = EXIT_UNAVAILABLE
        if rc != EXIT_OK and code == EXIT_OK:
            code = rc
    if followed.physical not in QUIET:
        sink.diag(f"физическое состояние запуска: {followed.physical or 'unknown'} (остановка не подтверждена)")
    write_last_message(opts.output_last_message, last, sink)
    usage = _usage_from_server(summary, snapshot)
    if code in (EXIT_OK, EXIT_CONFLICT) or outcome in ("completed", "partial"):
        sink.event({"type": "turn.completed", "usage": usage, "outcome": outcome, "exit_code": code})
    else:
        sink.event({"type": "turn.failed", "error": {"message": f"task {followed.logical}: {outcome or 'no outcome'}"},
                    "usage": usage, "exit_code": code})
    sink.final(last or "")
    return code


def _usage_from_server(summary: Any, snapshot: Any) -> dict[str, Any]:
    usage = dict(ZERO_USAGE)
    for src in (summary, snapshot):
        if not isinstance(src, dict):
            continue
        raw = src.get("usage") if isinstance(src.get("usage"), dict) else src
        ti = raw.get("input_tokens", raw.get("tokens_in"))
        to = raw.get("output_tokens", raw.get("tokens_out"))
        if isinstance(ti, int) and isinstance(to, int):
            usage["input_tokens"] = ti
            usage["output_tokens"] = to
            usage["usage_known"] = bool(raw.get("usage_known", True))
        for key in ("cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens"):
            if isinstance(raw.get(key), int):
                usage[key] = raw[key]
        if isinstance(raw.get("usd", raw.get("cost_usd")), (int, float)):
            usage["usd"] = round(float(raw.get("usd", raw.get("cost_usd"))), 6)
        if usage["usage_known"]:
            break
    return usage
