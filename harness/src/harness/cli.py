"""CLI: `sqwidix` core commands (`run`, `chat`, `sessions`, `surfaces`, `doctor`, `init`, `status`, `cancel`, `plan`)
and plugin dispatch via `sqwidix.cli_plugins`.

Modes. With `[server]` and `[owner]` every command talks to the owner API (requires `sqwidix-remote`; password only from
`SQWIDIX_OWNER_PASSWORD`, legacy `HARNESS_OWNER_PASSWORD`, or a 0600 file). `--offline` (or no `[server]`) is the separate
local mode. A `[server]` profile without `[owner]` never falls back to a local model.

stdout carries only the final message or, with `--json`, JSONL events (codex-compatible); diagnostics go to stderr.
"""

from __future__ import annotations

import sys

if __name__ == "__main__" and sys.argv[1:3] in (["cycle", "export"], ["cycle", "rewind-points"]):
    from ._cycle_entry import try_cycle_entry

    result = try_cycle_entry(sys.argv[1:])
    if result is not None:
        raise SystemExit(result)

import argparse
import dataclasses
import hashlib
import inspect
import json
import os
import re
import shlex
import stat
import subprocess
import time
import uuid
import warnings
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import plan_ingest, swarm_helpers
from ._env import getenv
from .atomic_write import atomic_write_text
from .cli_parser import APPROVAL_CHOICES
from .cli_parser import _build_parser as _build_parser
from .cli_plugins import CliContext
from .client_session import (
    EXIT_CONFLICT,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_UNAVAILABLE,
    EXIT_UNKNOWN,
    EXIT_USAGE,
    RemotePluginUnavailableError,
    RunOptions,
    Sink,
    StateStore,
    classify,
    describe,
    follow,
    map_event,
    open_owner_client,
    server_run,
    watch_and_finish,
    write_last_message,
)
from .config import Config, ConfigError, ModelConfig, load
from .goal import GoalError, GoalSpec, parse_checks
from .intake import IntakeError, IntakeMode, conduct, direct_request, is_approve
from .jev import HttpJevBridge
from .local_mode import DEFAULT_CONFIG_NAME, LocalModeError, init_local
from .loop import Deps, resume_task, run_task
from .model import FallbackModel, HttpModel, ProviderCallBudget
from .modes import (
    MODE_DEPRECATION_WARNING,
    MODE_PHASE_ALIASES,
    PHASE_BUILD,
    ModeFlagConflict,
    resolve_cli_flags,
)
from .notify import TelegramNotifier
from .observability import ProgressPhase, agent_events, format_progress, render_progress_line
from .profile import ProfileError
from .project import (
    cancel_session,
    choose_config,
    init_project,
    read_cancel_marker,
    session_state,
    session_views,
)
from .safety import APPROVAL_MODES, redact
from .saved_approvals import CONFIRM_PROMPT, owner_answer
from .secret_paths import is_secret_path, is_vcs_or_config_path
from .session_export_guard import (
    SessionExportGuardError,
    SourceChangedDuringRead,
    _validate_output_path,
    check_export_output,
    read_session_journal,
    safe_write_export_text,
    validate_session_id,
)
from .session_summary import (
    SummaryOutputTooLarge,
    build_summary_output,
    read_session_snapshot,
)
from . import session as session_module
from .session import (
    SESSION_ID,
    VALID_WORKSPACE_STATUSES,
    Session,
    SessionError,
    new_session_id,
    validate_session_path,
    set_session_archived,
)
from .stdout_guard import take_over_stdout, takeOverStdout
from .summary_cards import (
    CARD_VERSION,
    MAX_CARD_BYTES,
    SUMMARY_CARD_FILENAME,
    VALID_ACTION_STATUSES,
    classify_action_status,
    render_html,
    summarize_action_receipts,
)
from .surfaces import format_manifest, surface_manifest
from .tools import workspace_capabilities
from .tui import (
    DoctorCheck,
    SwarmdeckClient,
    format_agent_tree,
    format_step_line,
    run_doctor,
)
from .tui.chat_repl import (
    export_session_markdown,
    list_sessions,
    read_session_records,
    run_chat_repl,
    run_server_repl,
)
from .tui.chat_sessions import render_session_markdown

REMOTE_COMMANDS: frozenset[str] = frozenset({
    "sync",
    "server",
    "self-install",
    "parity",
    "desktop-resources",
    "desktop-workspace",
    "execution-policy",
    "sidecar",
    "handoff",
})


def _owner_error_types() -> tuple[type[BaseException], ...]:
    mod = sys.modules.get("harness_remote.owner_client")
    if mod is None:
        return ()
    return (mod.OwnerClientError, mod.UnsupportedOwnerOperation)


def _is_owner_client_error(exc: BaseException) -> bool:
    mod = sys.modules.get("harness_remote.owner_client")
    return mod is not None and isinstance(exc, mod.OwnerClientError)


def _local_model(
    cfg: Config,
    *,
    wait_window_s: float = 0.0,
    retry_delay_s: float = 1.0,
    on_wait: Callable[[int, float, str], None] | None = None,
    provider_call_budget: ProviderCallBudget | None = None,
) -> HttpModel | FallbackModel:
    kw: dict[str, Any] = {"retry_max": cfg.model.retry_max, "retry_base_s": cfg.model.retry_base_s}
    if wait_window_s > 0.0 or on_wait is not None or retry_delay_s != 1.0:
        kw.update({"wait_window_s": wait_window_s, "retry_delay_s": retry_delay_s, "on_wait": on_wait})
    if provider_call_budget is not None:
        kw["provider_call_budget"] = provider_call_budget
    if cfg.fallback_model is not None:
        return FallbackModel(cfg.model, cfg.fallback_model, **kw)
    return HttpModel(cfg.model, **kw)


def _default_deps(cfg: Config, *, network_mode: str = "denied", ask_network=None,
                  trusted_commands: dict[str, str] | None = None, mcp_file: str | None = None,
                  provider_call_budget: ProviderCallBudget | None = None) -> Deps:
    capabilities = workspace_capabilities(cfg, network_mode=network_mode,
                                          ask_network=ask_network, trusted_commands=trusted_commands)
    mcp_call = None
    if mcp_file:
        from .mcp import McpError, McpGate, mcp_executor
        from .mcp_stdio import load_trusted_mcp_file
        from .port import ToolError

        try:
            trusted = load_trusted_mcp_file(Path(mcp_file), workspace=Path(cfg.workspace.root))
        except (McpError, OSError, ValueError) as exc:
            raise ConfigError("не удалось загрузить доверенный профиль MCP") from exc
        gate = McpGate(trusted, permission_mode="ask")
        executor = mcp_executor(capabilities.network_gate)

        def mcp_call(server: str, tool: str, arguments: dict[str, Any] | None = None) -> str:
            try:
                return gate.call_tool(server, tool, executor, arguments=arguments)
            except McpError as exc:
                raise ToolError(str(exc)) from None

    route_factory = None
    if cfg.architect_model is not None or cfg.editor_model is not None:
        def route_factory(route_cfg: ModelConfig) -> tuple[HttpModel, ModelConfig]:
            kwargs = {"retry_max": route_cfg.retry_max, "retry_base_s": route_cfg.retry_base_s}
            if provider_call_budget is not None:
                kwargs["provider_call_budget"] = provider_call_budget
            return HttpModel(route_cfg, **kwargs), route_cfg

    from .llm_profiles import switch_profile

    # An existing profile switch would construct an uncapped route outside this
    # factory. It is absent only for callers that explicitly opt into a bound.
    if provider_call_budget is None:
        def llm_switch(name: str):
            return switch_profile(cfg, name)
    else:
        llm_switch = None

    local_model = _local_model(cfg) if provider_call_budget is None \
        else _local_model(cfg, provider_call_budget=provider_call_budget)
    mini_model = None
    if cfg.mini_model is not None:
        mini_kwargs = {} if provider_call_budget is None else {"provider_call_budget": provider_call_budget}
        mini_model = HttpModel(cfg.mini_model, **mini_kwargs)
    return Deps(
        model=local_model,
        bridge=HttpJevBridge(cfg.jev.url, timeout=cfg.jev.timeout),
        notifier=TelegramNotifier(cfg.notify.key_file) if cfg.notify else None,
        web=capabilities.web,
        project_memory=capabilities.project_memory,
        skills_index=capabilities.skills_index,
        project_commands=capabilities.project_commands,
        mcp_call=mcp_call,
        mini_model=mini_model,
        route_model_factory=route_factory,
        llm_switch=llm_switch,
        approval_mode="careful",
    )


def _resolve_ssh_inputs(
    args: argparse.Namespace,
    *,
    key_resolver: Callable[[str], Any] | None,
    known_hosts_lines: Sequence[str] | None,
    environ: Mapping[str, str] | None = None,
) -> tuple[Callable[[str], Any], Sequence[str]]:
    try:
        from harness_remote.sync_transport import TransportError
    except ModuleNotFoundError as exc:
        raise RemotePluginUnavailableError(
            "работа с SSH/rsync требует пакета sqwidix-remote; установите: pip install 'sqwidix[remote]'"
        ) from exc

    if key_resolver is None:
        key_file = getattr(args, "key_file", None) or getenv("SSH_KEY_FILE", environ)
        if not key_file:
            raise TransportError("не указан локальный SSH-ключ (--key-file или SQWIDIX_SSH_KEY_FILE)")
        key_resolver = lambda _ref: key_file
    if known_hosts_lines is None:
        kh_path = getattr(args, "known_hosts", None) or getenv("KNOWN_HOSTS", environ)
        if not kh_path or not Path(kh_path).is_file():
            raise TransportError("не указан файл known_hosts (--known-hosts или SQWIDIX_KNOWN_HOSTS)")
        known_hosts_lines = Path(kh_path).read_text(encoding="utf-8").splitlines()
    return key_resolver, known_hosts_lines


def _emit(obj: object, stdout=None, *, secret_manager=None) -> None:
    out = stdout or sys.stdout
    safe_obj = swarm_helpers.scrub_event_payload(secret_manager, obj) if isinstance(obj, Mapping) else obj
    out.write(json.dumps(safe_obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    out.flush()


def build_model_substitution_fields(
    *,
    requested_model: str | None,
    actual_model: str | None,
    reason: str = "",
) -> dict[str, Any]:
    """H08-S08-11: emit explicit `requested_model` + `model_fallback` on any substitution."""
    req = str(requested_model).strip() if isinstance(requested_model, str) else ""
    act = str(actual_model).strip() if isinstance(actual_model, str) else ""
    if not req or not act or req == act:
        return {}
    return {
        "requested_model": req,
        "model_fallback": {
            "actual_model": act,
            "reason": str(reason or "fallback"),
        },
    }


def _extract_report_model_substitution(report: Any, requested_model: str | None = None) -> dict[str, Any]:
    """Extract explicit model fallback metadata from a run report without silent substitution."""
    existing_fb = getattr(report, "model_fallback", None)
    req = getattr(report, "requested_model", None) or requested_model
    act = getattr(report, "actual_model", None) or getattr(report, "model", None)
    if isinstance(existing_fb, Mapping):
        fb_actual = existing_fb.get("actual_model") or act
        fb_reason = str(existing_fb.get("reason") or "fallback")
        if req and fb_actual and str(req) != str(fb_actual):
            return {
                "requested_model": str(req),
                "model_fallback": {
                    "actual_model": str(fb_actual),
                    "reason": fb_reason,
                },
            }
        if fb_actual:
            return {
                "requested_model": str(req or fb_actual),
                "model_fallback": dict(existing_fb),
            }
    return build_model_substitution_fields(
        requested_model=str(req) if req else None,
        actual_model=str(act) if act else None,
        reason=str(getattr(report, "model_fallback_reason", "") or ""),
    )


def classify_workspace_status(*, has_checkpoint: bool, workspace_exists: bool) -> str:
    """H08-S08-11: classify workspace state on turn interruption (`kept` | `checkpoint` | `lost`)."""
    if not workspace_exists:
        return "lost"
    if has_checkpoint:
        return "checkpoint"
    return "kept"


def build_interruption_payload(
    *,
    workspace_status: str,
    effects_may_repeat: bool,
    reason: str = "interrupted",
    session_id: str = "",
    exit_code: int = EXIT_INTERRUPTED,
) -> dict[str, Any]:
    """H08-S08-11: construct explicit interruption payload with `workspace_status` and `effects_may_repeat`."""
    if workspace_status not in VALID_WORKSPACE_STATUSES:
        raise ValueError(f"invalid workspace_status: {workspace_status!r}")
    if not isinstance(effects_may_repeat, bool):
        raise TypeError("effects_may_repeat must be a bool")
    payload: dict[str, Any] = {
        "type": "turn.failed",
        "stop_reason": str(reason or "interrupted"),
        "workspace_status": workspace_status,
        "effects_may_repeat": effects_may_repeat,
        "error": {"message": str(reason or "interrupted")},
        "exit_code": int(exit_code),
    }
    if session_id:
        payload["session"] = session_id
    return payload


def _is_uuid(value: str | None) -> bool:
    try:
        return value is not None and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _read_prompt(args: argparse.Namespace, stdin) -> str:
    """Read a positional prompt or stdin."""
    text = args.prompt
    if text is None or text == "-":
        try:
            if getattr(stdin, "isatty", lambda: False)():
                raise ValueError("нужна задача: аргумент или stdin")
            text = stdin.read()
        except (OSError, UnicodeError) as exc:
            raise ValueError("нужна задача: аргумент или stdin") from exc
    if not text or not text.strip():
        raise ValueError("пустая задача")
    return text


class _Env:
    """Everything `main` injects, so tests/automation can replace the process boundaries."""

    def __init__(self, cfg, args, deps, client, runner, key_resolver, known_hosts_lines, input_fn, stdin, stdout, stderr,
                 environ, owner_factory, parser):
        self.cfg, self.args, self.deps, self.client, self.runner = cfg, args, deps, client, runner
        self.key_resolver, self.known_hosts_lines, self.input_fn = key_resolver, known_hosts_lines, input_fn
        self.stdin, self.stdout, self.stderr, self.environ = stdin, stdout, stderr, environ
        self.owner_factory, self.parser = owner_factory, parser
        self._owner = None
        # W045-13: разовые предупреждения на весь запуск `main` (copy(env) делит этот set).
        self.notices: set[str] = set()

    def notice_once(self, key: str) -> bool:
        """True только при первом вызове с `key` за запуск: повтор предупреждения не печатается."""
        if key in self.notices:
            return False
        self.notices.add(key)
        return True

    @property
    def server_mode(self) -> bool:
        return self.cfg.server is not None and self.cfg.owner is not None and not getattr(self.args, "offline", False)

    def err(self, text: str) -> None:
        self.stderr.write(text + "\n")
        self.stderr.flush()

    def out(self, text: str) -> None:
        self.stdout.write(text + "\n")
        self.stdout.flush()

    def owner(self):
        if self._owner is None:
            self._owner = self.client if self.client is not None else self.owner_factory(self.cfg)
        return self._owner

    def require_ssh(self):
        return _resolve_ssh_inputs(self.args, key_resolver=self.key_resolver, known_hosts_lines=self.known_hosts_lines,
                                   environ=self.environ)

    def ssh(self):
        """(key_resolver, known_hosts_lines) or (None, None) when they were not supplied (resolved lazily by need)."""
        try:
            return self.require_ssh()
        except Exception as exc:
            if type(exc).__name__ == "TransportError":
                return None, None
            raise

    def fail(self, exc: BaseException, *, json_mode: bool = False) -> int:
        code, name = classify(exc)
        self.err(f"ошибка: {describe(exc)}")
        if json_mode:
            frame = {"type": "error", "message": describe(exc), "code": name, "exit_code": code}
            if _is_owner_client_error(exc):
                frame.update(status=exc.status, code=exc.code, outcome_unknown=exc.outcome_unknown,  # type: ignore[attr-defined]
                             login_required=exc.login_required)  # type: ignore[attr-defined]
            _emit(frame, self.stdout)
        return code


def _trusted_command_hashes(values: Sequence[str]) -> dict[str, str]:
    trusted: dict[str, str] = {}
    for value in values:
        name, _, digest = value.partition("=")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", name) or not re.fullmatch(r"[a-f0-9]{64}", digest) or name in trusted:
            raise ConfigError("--trusted-command: нужен уникальный NAME=SHA256")
        trusted[name] = digest
    return trusted


def _local_deps_for_env(env: _Env) -> Deps:
    def ask_network(action: str, _url: str, host: str) -> str:
        if not getattr(env.stdin, "isatty", lambda: False)():
            return "deny"
        env.err(f"Сетевой запрос {action}: {host}")
        try:
            return "allow_once" if is_approve(env.input_fn("Разрешить один раз? [y/N] ")) else "deny"
        except (EOFError, OSError):
            return "deny"

    deps = _default_deps(env.cfg, network_mode=getattr(env.args, "network", "denied"), ask_network=ask_network,
                         trusted_commands=_trusted_command_hashes(getattr(env.args, "trusted_command", ())),
                         mcp_file=getattr(env.args, "trusted_mcp_file", None))
    from .file_claims import FileClaimStore
    from .cli_extras import _workspace_mcp_ledger

    try:
        ledger = _workspace_mcp_ledger(Path(env.cfg.workspace.root))
        if not ledger.verify_startup_extension_hashes().ok:
            raise ConfigError("проверка хешей расширений не пройдена")
    except ValueError as exc:
        raise ConfigError("ledger расширений повреждён") from exc

    root = Path.home() / ".cache" / "sqwidix" / "file-claims"
    key = hashlib.sha256(str(Path(env.cfg.workspace.root).resolve()).encode()).hexdigest()
    claims = root / key
    if any(path.is_symlink() for path in (root, root.parent, claims, claims / "claims", claims / "steps")):
        raise ConfigError("небезопасное хранилище file claims")
    deps = dataclasses.replace(deps, file_claims=FileClaimStore(claims))
    seconds = getattr(env.args, "sprint_seconds", None)
    if seconds is not None:
        from .sprint_mode import SprintConfig, SprintPacer

        try:
            deps = dataclasses.replace(deps, sprint_pacer=SprintPacer(
                SprintConfig(enabled=True, budget_seconds=seconds)))
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
    return deps


def _cli_intake(env: _Env, goal: str, mode: str, session_id: str) -> str:
    def ask(question) -> str:
        env.err(f"intake-вопрос [{question.id}]: {question.text}")
        if question.options:
            env.err("  варианты: " + "; ".join(question.options))
        return env.input_fn("ответ: ")

    def approve(idea) -> bool:
        env.err(f"feature-идея [{idea.id}]: {idea.title} — {idea.why}")
        return is_approve(env.input_fn("одобрить? [y/N] "))

    skill = conduct(goal, ask=ask, approve=approve, mode=IntakeMode(mode), session_id=session_id,
                    store=Path(env.cfg.session.dir) / f"intake-{session_id}.json")
    env.err(f"spec одобрена (режим={skill.mode.value}, идей={len(skill.ideas)}); начинаю реализацию")
    return skill.handoff()


def _confirm_callback(env: _Env) -> Callable[[str, str], bool | str]:
    """S133-03/A1-Z2: `once`/`always`/`reject` для владельца."""
    def confirm(action: str, reason: str) -> bool | str:
        if not getattr(env.stdin, "isatty", lambda: False)():
            return False
        env.err(redact(f"Подтвердите действие: {action} ({reason})"))
        try:
            return owner_answer(env.input_fn(CONFIRM_PROMPT))
        except (EOFError, OSError):
            return False

    return confirm


def _cmd_run(env: _Env) -> int:
    """`run` entry: keeps the legacy text/JSONL contract and adds `--output-format json` (S132-09)."""
    args = env.args
    output_format = getattr(args, "output_format", "text")
    if getattr(args, "json", False) and output_format == "json":
        env.err("ошибка: --json (JSONL) несовместим с --output-format json")
        return EXIT_USAGE
    if output_format == "json":
        return _cmd_run_single_json(env)
    if output_format == "jsonl":
        args.json = True
    if getattr(args, "json", False):
        args.output_format = "jsonl"
        with take_over_stdout(protocol_stream=env.stdout, redirect_to=env.stderr) as proto_out:
            prev_out = env.stdout
            env.stdout = proto_out
            try:
                return _cmd_run_impl(env)
            finally:
                env.stdout = prev_out
    return _cmd_run_impl(env)


def _cmd_run_single_json(env: _Env) -> int:
    import io
    import time

    args = env.args
    real_stdout = env.stdout
    real_stderr = env.stderr
    buffer = io.StringIO()
    stderr_lines: list[str] = []

    class _TeeStderr:
        def write(self, text: str) -> int:
            stderr_lines.append(text)
            return real_stderr.write(text)

        def flush(self) -> None:
            real_stderr.flush()

    args.json = True
    args.output_format = "jsonl"
    env.stdout = buffer
    env.stderr = _TeeStderr()
    started = time.monotonic()
    try:
        with take_over_stdout(protocol_stream=buffer, redirect_to=env.stderr):
            code = _cmd_run_impl(env)
    finally:
        env.stdout = real_stdout
        env.stderr = real_stderr
        args.json = False
        args.output_format = "json"
    elapsed = round(max(0.0, time.monotonic() - started), 3)
    stderr_tail = next((line.strip() for line in reversed(stderr_lines) if line.strip()), "")

    def _human(message: str) -> str:
        return stderr_tail if (not message or " " not in message) and stderr_tail else message

    frames: list[dict[str, Any]] = []
    for line in buffer.getvalue().splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            frames.append(item)

    session_id = ""
    response = ""
    warnings_list: list[str] = []
    stats: dict[str, Any] = {"steps": 0, "usd": 0.0, "tokens_in": 0, "tokens_out": 0, "duration_s": elapsed}
    error: dict[str, Any] | None = None
    requested_model: str | None = None
    model_fallback: dict[str, Any] | None = None
    workspace_status: str | None = None
    effects_may_repeat: bool | None = None
    for frame in frames:
        kind = frame.get("type")
        if isinstance(frame.get("requested_model"), str) and frame.get("model_fallback"):
            requested_model = frame["requested_model"]
            model_fallback = dict(frame["model_fallback"]) if isinstance(frame["model_fallback"], Mapping) else frame["model_fallback"]
        if kind == "thread.started":
            session_id = str(frame.get("thread_id") or session_id)
        elif kind == "item.completed":
            item = frame.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text") is not None:
                response = str(item.get("text") or "")
            warnings_list.extend(str(value) for value in item.get("assumptions") or [] if str(value))
            if isinstance(item.get("requested_model"), str) and item.get("model_fallback"):
                requested_model = item["requested_model"]
                model_fallback = dict(item["model_fallback"]) if isinstance(item["model_fallback"], Mapping) else item["model_fallback"]
        elif kind == "turn.completed":
            usage = frame.get("usage") or {}
            session_id = str(frame.get("session") or session_id)
            stats.update(
                steps=int(usage.get("steps") or 0),
                usd=float(usage.get("usd") or 0.0),
                tokens_in=int(usage.get("input_tokens") or 0),
                tokens_out=int(usage.get("output_tokens") or 0),
            )
            _stats_diff(usage, stats)
        elif kind == "turn.failed":
            usage = frame.get("usage") or {}
            if usage:
                stats.update(
                    steps=int(usage.get("steps") or 0),
                    usd=float(usage.get("usd") or 0.0),
                    tokens_in=int(usage.get("input_tokens") or 0),
                    tokens_out=int(usage.get("output_tokens") or 0),
                )
                _stats_diff(usage, stats)
            if frame.get("workspace_status") in VALID_WORKSPACE_STATUSES:
                workspace_status = str(frame["workspace_status"])
            if isinstance(frame.get("effects_may_repeat"), bool):
                effects_may_repeat = frame["effects_may_repeat"]
            message = str((frame.get("error") or {}).get("message") or "")
            error = {"type": str(frame.get("stop_reason") or "turn_failed"), "message": _human(message),
                     "code": int(frame.get("exit_code") if frame.get("exit_code") is not None else code)}
        elif kind == "error":
            error = {"type": str(frame.get("code") or frame.get("message") or "error"),
                     "message": _human(str(frame.get("message") or "")),
                     "code": int(frame.get("exit_code") if frame.get("exit_code") is not None else code)}
    if error is None and code != 0:
        error = {"type": _error_type_for_exit(code), "message": stderr_tail, "code": code}

    payload: dict[str, Any] = {
        "session_id": session_id,
        "response": response,
        "stats": stats,
        "error": error,
        "warnings": warnings_list,
    }
    if requested_model and model_fallback is not None:
        payload["requested_model"] = requested_model
        payload["model_fallback"] = model_fallback
    if workspace_status is not None:
        payload["workspace_status"] = workspace_status
    if effects_may_repeat is not None:
        payload["effects_may_repeat"] = effects_may_repeat
    _emit(payload, real_stdout)
    return code


def _error_type_for_exit(code: int) -> str:
    return {EXIT_USAGE: "usage", EXIT_PARTIAL: "partial", EXIT_CONFLICT: "conflict",
            EXIT_UNAVAILABLE: "unavailable", EXIT_UNKNOWN: "unknown", EXIT_INTERRUPTED: "interrupted"}.get(
                code, "error")


def _stats_diff(usage: dict[str, Any], stats: dict[str, Any]) -> None:
    if usage.get("diff_status"):
        stats["diff_status"] = str(usage["diff_status"])
        if usage.get("diff_artifact"):
            stats["diff_artifact"] = str(usage["diff_artifact"])


RUN_APPROVAL_MODES: frozenset[str] = frozenset(APPROVAL_CHOICES)
_MODE_CAUSE = re.compile(r"режим (careful|always)\s*$")


def _approval_phase(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """W045-04: `(phase, approval)` из `--approval`/`--phase` или устаревшего `--mode`."""
    return resolve_cli_flags(mode=getattr(args, "mode", None), approval=getattr(args, "approval", None),
                             phase=getattr(args, "phase", None), approval_modes=RUN_APPROVAL_MODES)


def _permission_hint(stop_reason: str, summary: str) -> dict[str, Any]:
    """W045-04: какой флаг снимает именно эту причину `permission_required` (или что флага нет).

    `approval` — значение `--approval` для подсказки resume; `None`, если блок — жёсткий пол
    или правило политики: их не снимает ни `--approval`, ни `--phase`.
    """
    text = str(summary or "")
    action = ""
    head = text.split(":", 1)[0]
    if head.startswith("требуется участие владельца для "):
        action = head.removeprefix("требуется участие владельца для ").strip()
    subject = f"{action} " if action else ""
    if stop_reason == "secret_required":
        return {"cause": "secret", "approval": None,
                "text": (f"действие {subject}касается секретов — жёсткий пол безопасности: флага, который его "
                         "снимает, нет (--approval и --phase не помогут); подтвердите действие в интерактивном "
                         "запуске (без --non-interactive) или измените задачу")}
    match = _MODE_CAUSE.search(text)
    if match:
        return {"cause": "approval_mode", "approval": "ultra",
                "text": (f"действие {subject}внутри рабочей папки ждёт подтверждения режима {match.group(1)}; "
                         "без вопросов его разрешает --approval ultra (пол безопасности сохраняется)")}
    if "вне рабочей папки" in text:
        return {"cause": "safety_floor", "approval": None,
                "text": (f"{subject}вне рабочей папки — жёсткий пол безопасности: флага, который его снимает, "
                         "нет (--approval ultra и --phase build не помогут); измените задачу или подтвердите "
                         "действие в интерактивном запуске (без --non-interactive)")}
    if "не помечена доверенной" in text:
        return {"cause": "workspace_trust", "approval": None, "text": ""}
    return {"cause": "policy", "approval": None,
            "text": ("подтверждения требует правило политики прав или пол безопасности — флагом --approval/--phase "
                     "не снимается; подтвердите действие в интерактивном запуске (без --non-interactive) "
                     "или измените правило")}


def _cmd_run_impl(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    json_mode = args.json
    sink = Sink(json_mode, env.stdout, env.stderr)
    non_interactive = getattr(args, "non_interactive", False)
    intake_mode = getattr(args, "intake", "off")
    ephemeral = bool(getattr(args, "ephemeral", False))
    if ephemeral:
        if args.resume:
            return _project_error(env, "ephemeral_resume", "ошибка: --ephemeral несовместим с --resume "
                                  "(эфемерная сессия не сохраняется)")
        if cfg.server is not None and not args.offline:
            return _project_error(env, "ephemeral_server", "ошибка: --ephemeral работает только локально "
                                  "(--offline); серверная задача живёт на сервере")
        if intake_mode in ("careful", "ultra"):
            return _project_error(env, "ephemeral_intake", "ошибка: --ephemeral несовместим с интерактивным --intake")
        if getattr(args, "detach", False):
            return _project_error(env, "ephemeral_detach", "ошибка: --ephemeral несовместим с --detach")
    if non_interactive:
        if cfg.server is not None and not args.offline:
            return _project_error(env, "local_mode_required", "--non-interactive требует локального профиля или --offline")
        if intake_mode == "careful":
            return _project_error(env, "input_required", "--intake careful требует ответов владельца до запуска")
        if getattr(args, "unsafe_auto", False):
            return _project_error(env, "invalid_permission_mode", "--non-interactive несовместим с --unsafe-auto")
    auto_mode = intake_mode == "auto"
    if auto_mode:
        intake_mode = "off"
    if intake_mode != "off" and cfg.server is not None and not args.offline:
        env.err("ошибка: --intake работает только в локальном режиме (--offline); серверный запуск не опрашивает владельца")
        return EXIT_USAGE
    if intake_mode != "off" and args.resume:
        env.err("ошибка: --intake несовместим с --resume")
        return EXIT_USAGE
    try:
        if args.resume and args.prompt is not None:
            raise ValueError("--resume несовместим с новой задачей")
        prompt = "" if args.resume else _read_prompt(args, env.stdin)
    except ValueError as exc:
        if not json_mode:
            env.parser.error(str(exc))
        return _project_error(env, "invalid_prompt", f"ошибка: {exc}")
    if cfg.server is not None and not args.offline:
        if cfg.owner is None:
            return _project_error(env, "owner_required", "ошибка конфигурации: профиль [server] требует раздел [owner] "
                                  "(no local fallback). Для локального теста явно укажите --offline")
        return _run_server(env, sink, prompt)

    unsafe_auto = bool(getattr(args, "unsafe_auto", False))
    try:
        phase, mode_approval = _approval_phase(args)
    except ModeFlagConflict as exc:
        return _project_error(env, "usage", f"ошибка: {exc}")
    except ValueError as exc:
        return _project_error(env, "invalid_mode", f"ошибка: {exc}")
    if mode_approval == "never" and not unsafe_auto:
        return _project_error(env, "invalid_permission_mode",
                              "ошибка: --approval never — тестовый режим, доступен только вместе с --unsafe-auto")
    goal_text = getattr(args, "goal", None)
    goal_spec: GoalSpec | None = None
    if goal_text is not None:
        if not str(goal_text).strip():
            return _project_error(env, "invalid_goal", "ошибка: --goal требует непустой objective")
        try:
            checks = parse_checks(getattr(args, "goal_check", []))
        except GoalError as exc:
            return _project_error(env, "invalid_goal", f"ошибка цели: {exc}")
        if not checks:
            return _project_error(env, "invalid_goal", "ошибка: --goal требует хотя бы одну --goal-check")
        goal_spec = GoalSpec(objective=str(goal_text).strip(), checks=checks, source="owner")
    if unsafe_auto:
        env.err("ПРЕДУПРЕЖДЕНИЕ: --unsafe-auto включает тестовый режим never (hard floor сохранён)")
        selected_mode = "never"
    else:
        selected_mode = mode_approval or (intake_mode if intake_mode in APPROVAL_MODES else "careful")
    autonomous_modes = [name for name, enabled in (
        ("goal", goal_spec is not None), ("auto", auto_mode or unsafe_auto)) if enabled]
    workspace_trusted: bool | None = None
    if autonomous_modes:
        from .trust import evaluate_workspace_trust

        interactive = not non_interactive and bool(getattr(env.stdin, "isatty", lambda: False)())
        decision = evaluate_workspace_trust(
            cfg.workspace.root, interactive=interactive,
            confirm=lambda question: is_approve(env.input_fn(question)),
        )
        if not decision.allowed:
            return _project_error(env, "permission_required", f"ошибка: {decision.reason}", code=EXIT_PARTIAL)
        workspace_trusted = decision.trusted
        if decision.newly_trusted:
            env.err(f"доверие рабочей папке записано (режимы: {', '.join(autonomous_modes)})")
    owns_model = env.deps is None
    try:
        if env.deps is None:
            env.deps = _local_deps_for_env(env)
    except ConfigError as exc:
        return _project_error(env, "invalid_config", f"ошибка конфигурации: {exc}")
    deps = dataclasses.replace(env.deps, approval_mode=selected_mode, unsafe_auto=unsafe_auto,
                               non_interactive=non_interactive, phase=phase or PHASE_BUILD,
                               goal=goal_spec, autonomous=bool(autonomous_modes),
                               workspace_trusted=workspace_trusted)
    wait_window = getattr(args, "wait_window", None)
    wait_window_s = cfg.model_wait_window_s if wait_window is None else max(0.0, wait_window)
    if wait_window_s is None:
        wait_window_s = 15.0
    wait_seq = 0
    orig_obs = deps.observer

    def _on_model_wait(attempt: int, delay_s: float, reason: str) -> None:
        nonlocal wait_seq
        wait_seq += 1
        label = f"попытка {attempt}, пауза {delay_s:.1f}с"
        detail = f"ожидание модели ({reason}, {label})"
        payload = format_progress(ProgressPhase.WAITING_MODEL, label=label, detail=detail, reason=reason)
        payload["attempt"] = attempt
        payload["delay_s"] = round(delay_s, 3)
        line = render_progress_line(payload)
        if json_mode:
            sink.event(payload)
        else:
            env.err(line)
        if orig_obs is not None:
            orig_obs(wait_seq, "waiting_model", line)

    if owns_model and wait_window_s > 0:
        deps = dataclasses.replace(deps, model=_local_model(cfg, wait_window_s=wait_window_s, on_wait=_on_model_wait))
    if deps.confirm is None and not unsafe_auto and not non_interactive:
        deps = dataclasses.replace(deps, confirm=_confirm_callback(env))
    if args.resume and not non_interactive and deps.resume_answer is None:
        def resume_answer(question: dict[str, Any]) -> str | None:
            if not getattr(env.stdin, "isatty", lambda: False)():
                return None
            env.err(redact(str(question["text"])))
            for option in question.get("options", []):
                env.err(redact(f"  {option['id']} — {option['label']}"))
            env.err("Введите ответ или идентификатор варианта.")
            try:
                return env.input_fn("").strip() or None
            except (EOFError, OSError):
                return None

        deps = dataclasses.replace(deps, resume_answer=resume_answer)
    if json_mode:
        deps = dataclasses.replace(deps, out=lambda line: env.err(line))
        base_obs = deps.observer

        def observe(seq: int, kind: str, text: str) -> None:
            for obj in map_event({"kind": kind, "summary": text, "cursor": seq, "task_id": None, "run_id": None}, ""):
                sink.event(obj)
            if kind in ("child_running", "child_started", "child_step") or (
                kind == "step_done" and ("spawn" in text or "delegate" in text)
            ):
                sink.event(format_progress(ProgressPhase.CHILD_RUNNING, step=seq, label=text))
            if base_obs is not None:
                base_obs(seq, kind, text)

        deps = dataclasses.replace(deps, observer=observe)
    sid = args.resume or (f"eph-{new_session_id()}" if ephemeral else new_session_id())
    session_dir = Path(cfg.session.dir) / sid
    if args.resume:
        if not SESSION_ID.fullmatch(sid):
            return _project_error(env, "invalid_session", "недопустимое имя сессии")
        try:
            session_dir = validate_session_path(Path(cfg.session.dir), args.resume)
        except SessionError as exc:
            return _project_error(env, "invalid_session", str(exc))
        if read_cancel_marker(session_dir) is not None:
            return _project_error(env, "session_cancelled", f"сессия {sid} отменена")
    prior_stop = deps.should_stop
    cancel_fn = lambda: read_cancel_marker(session_dir) is not None or (prior_stop is not None and prior_stop())
    wait_ready = getattr(deps.model, "wait_until_ready", None)
    if callable(wait_ready):
        try:
            model_ok = wait_ready(cancelled=cancel_fn)
        except TypeError:
            model_ok = wait_ready()
    else:
        model_ok = deps.model.check()
    if not model_ok:
        detail = getattr(deps.model, "check_error", None)
        env.err(f"модель недоступна: {detail}" if detail else "модель недоступна: задача не начата")
        if json_mode:
            _emit({"type": "error", "message": "model_unavailable", "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    catalog = getattr(deps.model, "catalog", None)
    if catalog is not None:
        state = "доступен" if catalog.reachable else "недоступен"
        env.err(f"Основной каталог модели {state}. {catalog.detail}")
    request = None if args.resume else direct_request(prompt)
    if request and request.read_only:
        deps = dataclasses.replace(deps, permission_mode="read_only")
    if intake_mode != "off":
        try:
            prompt = _cli_intake(env, prompt, intake_mode, sid)
        except (IntakeError, EOFError) as exc:
            env.err(f"intake прерван: {exc}")
            return EXIT_USAGE
    elif auto_mode and not args.resume:
        from .code_search import _iter_code_files
        from .intake import Question, assess_prompt_completeness
        from .project_intake import target_candidates

        root = Path(cfg.workspace.root).resolve()

        def source_names():
            for path in _iter_code_files(root, 128):
                yield path.relative_to(root).as_posix()

        candidates = target_candidates(prompt, source_names())
        explicit_project = bool(getattr(args, "workdir", None) or getattr(args, "config", None))
        if request and request.target:
            complete, questions = True, []
        else:
            complete, questions = assess_prompt_completeness(
                prompt, project=str(cfg.workspace.root), explicit_project=explicit_project,
            )
        if len(candidates) > 1:
            choices = "; ".join(f"{i}) {path}" for i, path in enumerate(candidates[:8], 1))
            if len(candidates) > 8:
                choices += "; … укажите точный путь"
            question = Question("target", f"Какой файл выбрать? {choices}. Например: {candidates[0]}",
                                "несколько подходящих целей", options=candidates)
            if non_interactive:
                return _project_error(env, "input_required", question.text)
            questions.insert(0, question)
            complete = False
        answers: dict[str, str] = {}
        defaults_used = False
        is_tty = bool(getattr(env.stdin, "isatty", lambda: False)()) if env.stdin is not None else False
        if not complete and non_interactive:
            answers = {q.id: q.default for q in questions}
            defaults_used = bool(answers)
            deps = dataclasses.replace(deps, assumptions=tuple(redact(f"{q.text} {q.default}") for q in questions))
        elif not complete:
            question_payload = format_progress(
                ProgressPhase.QUESTION,
                label="Уточните перед стартом:",
                detail="; ".join(q.text for q in questions),
                next_action="ответ через stdin",
            )
            ask_msg = f"{render_progress_line(question_payload)}\n" + "\n".join(f"- {q.text}" for q in questions)
            if json_mode:
                sink.event(question_payload)
                env.err(ask_msg)
            else:
                env.out(ask_msg)
            for q in questions:
                line = env.stdin.readline().strip() if env.stdin is not None else ""
                if q.id == "target":
                    if line in {str(i) for i in range(1, min(8, len(candidates)) + 1)}:
                        line = candidates[int(line) - 1]
                    if line not in candidates:
                        return _project_error(env, "input_required", "Нужен номер или путь из списка целей")
                if not line:
                    answers[q.id] = q.default
                    if not is_tty:
                        defaults_used = True
                else:
                    answers[q.id] = line
            if defaults_used:
                env.err("предупреждение: non-TTY stdin пуст/EOF, использованы значения по умолчанию для контракта задачи")
        acceptance = answers.get("acceptance") or (request.acceptance if request else "выполнить задачу и подтвердить проверками")
        constraints = answers.get("constraints") or "без лишних зависимостей, секретов и обхода проверок"
        contract = {
            **({"objective": request.objective, "target": request.target} if request else {}),
            "project": answers.get("project") or str(cfg.workspace.root),
            "prompt": prompt,
            "acceptance": acceptance,
            "dod": acceptance,
            "constraints": constraints,
            "questions_asked": 0 if non_interactive else len(questions),
            "defaults_used": defaults_used,
        }
        if candidates:
            contract["facts"] = list(candidates)
            contract["assumptions"] = [] if "target" in answers else [f"Возможная цель: {candidates[0]}"]
        if "target" in answers:
            contract["target"] = answers["target"]
            prompt += f"\n[Цель, выбранная владельцем: {answers['target']}]"
        if not ephemeral:
            session_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                session_dir / "task_contract.json",
                json.dumps(contract, ensure_ascii=False, indent=2) + "\n",
                mode=0o600,
                create_parents=True,
            )
        prompt = (
            f"{prompt}\n\n[Проект: {contract['project']}]\n"
            f"[Критерии приёмки: {contract['acceptance']}]\n"
            f"[Ограничения: {contract['constraints']}]\n"
            "[Порядок: план -> делегирование при необходимости -> проверка]"
        )
    if ephemeral:
        from .session import MemorySession
        deps = dataclasses.replace(deps, session_factory=MemorySession, ephemeral=True)
    deps = dataclasses.replace(deps, stop_after_model=True, should_stop=cancel_fn)

    def resume_command(*, approval: str | None = None, phase_override: str | None = None,
                       headless: bool = False) -> str:
        if ephemeral:
            return ""
        try:
            session = (deps.session_factory or Session)(Path(cfg.session.dir), sid)
            if session.read_checkpoint().get("finished") or read_cancel_marker(session_dir) is not None:
                return ""
        except SessionError:
            return ""
        command = ["sqwidix", "run", "--offline", "--resume", sid]
        for option in ("config", "workdir"):
            value = getattr(args, option, None)
            if value:
                command.extend((f"--{option}", str(value)))
        if headless:
            command.append("--non-interactive")
        # W045-04: подсказка называет раздельные флаги, а не устаревший --mode.
        approval_value = approval or (mode_approval if mode_approval != "never" else None)
        phase_value = phase_override or phase
        if approval_value:
            command.extend(("--approval", str(approval_value)))
        if phase_value:
            command.extend(("--phase", str(phase_value)))
        return shlex.join(command)

    if json_mode:
        sink.event({"type": "thread.started", "thread_id": sid})
        sink.event({"type": "turn.started"})
    try:
        chosen_role = getattr(args, "role", None)
        if args.resume:
            report = resume_task(cfg, deps, args.resume)
        elif chosen_role is not None:
            from .subagent_registry import RoleNotFoundError, default_registry
            try:
                default_registry().get(chosen_role)
            except RoleNotFoundError as exc:
                raise SessionError(str(exc)) from exc
            report = run_task(cfg, deps, prompt, sid, role=chosen_role)
        else:
            report = run_task(cfg, deps, prompt, sid)
    except SessionError as exc:
        if type(exc).__name__ == "HandoffBusy":
            detail = f"сессия {sid} уже выполняется другим запуском; дождитесь его завершения или отмены ({exc})"
            return _project_error(env, "session_busy", detail, EXIT_PARTIAL)
        env.err(f"ошибка сессии: {exc}")
        if json_mode:
            _emit({"type": "turn.failed", "error": {"message": str(exc)}, "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    except KeyboardInterrupt:
        ws_status = classify_workspace_status(
            has_checkpoint=(not ephemeral and (session_dir / "checkpoint.json").is_file()),
            workspace_exists=Path(cfg.workspace.root).is_dir(),
        )
        cancel_payload = format_progress(
            ProgressPhase.CANCELLED,
            label="выполнение прервано пользователем",
            reason="interrupted",
            session_id=sid,
            next_action=resume_command(),
        )
        cancel_payload["workspace_status"] = ws_status
        cancel_payload["effects_may_repeat"] = True
        env.err(render_progress_line(cancel_payload))
        if json_mode:
            sink.event(cancel_payload)
            _emit(
                build_interruption_payload(
                    workspace_status=ws_status,
                    effects_may_repeat=True,
                    reason="interrupted",
                    session_id=sid,
                    exit_code=EXIT_INTERRUPTED,
                ),
                env.stdout,
            )
        return EXIT_INTERRUPTED

    usage = {
        "input_tokens": int(getattr(report, "tokens_in", 0)),
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "output_tokens": int(getattr(report, "tokens_out", 0)),
        "reasoning_output_tokens": 0,
        "unknown_usage_calls": int(getattr(report, "unknown_usage_calls", 0)),
        "usage_known": bool(getattr(report, "usage_known", False)),
        "usd": round(report.usd, 6),
        "steps": report.steps,
        "empty_replies": int(getattr(report, "empty_replies", 0)),
    }
    diff = report.diff or {}
    if diff:
        usage["diff_status"] = diff.get("status", "")
        if diff.get("path"):
            usage["diff_artifact"] = diff["path"]
    if args.output_last_message:
        write_last_message(args.output_last_message, report.summary, sink)
    terminal_links: dict[str, str] = {} if ephemeral else {"session_dir": str(session_dir)}
    if args.output_last_message:
        terminal_links["output"] = str(args.output_last_message)
    if not ephemeral and (session_dir / "task_contract.json").exists():
        terminal_links["contract"] = str(session_dir / "task_contract.json")
    if diff.get("path") and not ephemeral:
        terminal_links["diff"] = str(session_dir / diff["path"])
    report_md = session_dir / "report.md"
    report_path_str = (
        str(report_md) if report_md.exists()
        else (str(args.output_last_message) if args.output_last_message else "")
    )
    is_cancelled = report.aborted or report.stop_reason in ("stopped", "cancelled", "user_cancel", "interrupted")
    permission_hint = (_permission_hint(report.stop_reason, report.summary)
                       if non_interactive and report.stop_reason in ("permission_required", "secret_required")
                       else None)
    resume = ""
    if report.partial or report.exit_code != 0:
        if report.stop_reason == "waiting_plan":
            resume = resume_command(phase_override=PHASE_BUILD)
        elif permission_hint is not None and permission_hint["approval"]:
            resume = resume_command(approval=permission_hint["approval"], headless=True)
        else:
            resume = resume_command()
    jev_warning = bool(getattr(report, "jev_off", False)) and env.notice_once("jev_off")
    terminal_payload = format_progress(
        ProgressPhase.CANCELLED if is_cancelled else ProgressPhase.COMPLETED,
        step=report.steps,
        label=report.summary,
        reason=report.pause_reason or (report.stop_reason if is_cancelled else ""),
        session_id=report.session,
        report_path=report_path_str,
        links=terminal_links,
        next_action=resume,
    )
    terminal_payload["session_phase"] = report.phase
    if report.pause_reason:
        terminal_payload["pause_reason"] = report.pause_reason
    if json_mode:
        requested_model_name = getattr(getattr(cfg, "model", None), "name", None)
        model_sub = _extract_report_model_substitution(report, requested_model=requested_model_name)
        sink.event(terminal_payload)
        item_payload: dict[str, Any] = {
            "id": "final", "type": "agent_message", "text": report.summary,
            "stop_reason": report.stop_reason, "partial": report.partial,
            "exit_code": report.exit_code, "simulated": bool(args.offline),
            "phase": report.phase,
        }
        item_payload.update(model_sub)
        if report.pause_reason:
            item_payload["pause_reason"] = report.pause_reason
        if jev_warning:
            item_payload["warnings"] = [
                "JEV выключен (решение владельца): опасные действия без второго мнения"
            ]
        if resume:
            item_payload["resume_command"] = resume
        if permission_hint is not None:
            item_payload["permission_hint"] = permission_hint
        if non_interactive or report.assumptions:
            item_payload["assumptions"] = list(report.assumptions)
        sink.event({"type": "item.completed", "item": item_payload})
        if report.exit_code == 0:
            completed_frame: dict[str, Any] = {
                "type": "turn.completed", "usage": usage, "session": report.session, "simulated": bool(args.offline),
            }
            completed_frame.update(model_sub)
            sink.event(completed_frame)
        else:
            failed_frame: dict[str, Any] = {
                "type": "turn.failed", "error": {"message": f"{report.stop_reason}: {report.summary}"},
                "usage": usage, "stop_reason": report.stop_reason, "exit_code": report.exit_code,
                "simulated": bool(args.offline),
            }
            failed_frame.update(model_sub)
            if is_cancelled:
                failed_frame["workspace_status"] = classify_workspace_status(
                    has_checkpoint=(not ephemeral and (session_dir / "checkpoint.json").is_file()),
                    workspace_exists=Path(cfg.workspace.root).is_dir(),
                )
                failed_frame["effects_may_repeat"] = bool(getattr(report, "effects_may_repeat", True))
            sink.event(failed_frame)
        return report.exit_code
    resume_hint = f"\nпродолжить: {resume}" if resume else ""
    assumption_summary = "\nдопущения:\n" + "\n".join(f"- {item}" for item in report.assumptions) if report.assumptions else ""
    jev_hint = "\nJEV выключен (решение владельца): опасные действия без второго мнения" if jev_warning else ""
    permission_line = f"\nподсказка: {permission_hint['text']}" if permission_hint and permission_hint["text"] else ""
    diff_hint = f"\n{diff['note']}" if diff.get("note") else ""
    env.out(
        f"\n{render_progress_line(terminal_payload)}\n"
        f"итог: {report.summary}\nпричина={report.stop_reason}  exit={report.exit_code}  "
        f"{'пауза=' + report.pause_reason + '  ' if report.pause_reason else ''}"
        f"сессия: {report.session}  шагов: {report.steps}  потрачено: {report.usd:.4f} USD  "
        f"токены: in={report.tokens_in} out={report.tokens_out}"
        f"{'  [partial]' if report.partial else ''}{diff_hint}{assumption_summary}{jev_hint}{permission_line}"
        f"{resume_hint}"
    )
    return report.exit_code


def _run_server(env: _Env, sink: Sink, prompt: str) -> int:
    args, cfg = env.args, env.cfg
    if args.resume and not _is_uuid(args.resume):
        return _project_error(env, "invalid_session", "ошибка: --resume серверной задачи принимает UUID задачи "
                              "(локальные сессии: --offline)")
    try:
        client = env.owner()
        kr, kh = env.ssh()
        opts = RunOptions(json_mode=args.json, output_last_message=args.output_last_message, command_id=args.command_id,
                          detach=args.detach, role=args.role or "coder", important=args.important,
                          poll=max(0.05, args.poll_interval))
        if args.resume:
            sink.event({"type": "thread.started", "thread_id": args.resume})
            sink.event({"type": "turn.started"})
            return watch_and_finish(cfg, client, args.resume, opts, sink, store=StateStore(cfg), key_resolver=kr,
                                    known_hosts_lines=kh, runner=env.runner)
        if kr is None or kh is None:
            return _project_error(env, "ssh_inputs_required", "ошибка: для загрузки и скачивания нужны --key-file и "
                                  "--known-hosts (или SQWIDIX_SSH_KEY_FILE/SQWIDIX_KNOWN_HOSTS)")
        return server_run(cfg, client, prompt, opts, sink, key_resolver=kr, known_hosts_lines=kh, runner=env.runner)
    except KeyboardInterrupt:
        env.err("прервано в клиенте; серверная задача НЕ отменена (отмена: harness sessions cancel <task-uuid>)")
        return EXIT_INTERRUPTED
    except RemotePluginUnavailableError as exc:
        return env.fail(exc, json_mode=args.json)
    except ConfigError as exc:
        return _project_error(env, "invalid_config", f"ошибка конфигурации: {exc}")
    except Exception as exc:
        if isinstance(exc, (ValueError, *_owner_error_types())):
            return env.fail(exc, json_mode=args.json)
        raise


def _cmd_chat(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    try:
        phase, mode_approval = _approval_phase(args)
    except ValueError as exc:
        env.err(f"ошибка: {exc}")
        return EXIT_USAGE
    if mode_approval == "never":
        env.err("ошибка: --approval never — тестовый режим только для run --unsafe-auto; в чате недоступен")
        return EXIT_USAGE
    approval = mode_approval or "careful"
    if cfg.server is not None and not args.offline:
        if phase is not None:
            env.err("ошибка: --phase требует локального чата (--offline): фаза сессии живёт на этой машине")
            return EXIT_USAGE
        if cfg.owner is None:
            env.err("ошибка конфигурации: профиль [server] требует раздел [owner] (no local fallback); локальный чат — только с --offline")
            return EXIT_USAGE
        try:
            client = env.owner()
            kr, kh = env.ssh()
        except RemotePluginUnavailableError as exc:
            return env.fail(exc)
        except ConfigError as exc:
            env.err(f"ошибка конфигурации: {exc}")
            return EXIT_USAGE
        except Exception as exc:
            if isinstance(exc, (ValueError, *_owner_error_types())):
                return env.fail(exc)
            raise
        if args.session and not _is_uuid(args.session):
            env.err("ошибка: --session серверной задачи принимает UUID задачи")
            return EXIT_USAGE
        return run_server_repl(cfg, client, input_fn=env.input_fn, out_fn=env.out, approval_mode=approval,
                               key_resolver=kr, known_hosts_lines=kh, runner=env.runner, attach_task=args.session)
    if args.session is not None:
        if not isinstance(args.session, str) or not SESSION_ID.fullmatch(args.session):
            env.err("ошибка: недопустимое имя сессии (invalid_session_id)")
            return EXIT_USAGE
        try:
            validate_session_path(Path(cfg.session.dir), args.session)
        except SessionError:
            env.err("ошибка: небезопасный путь сессии (unsafe_session_source)")
            return EXIT_USAGE
    try:
        if env.deps is None:
            env.deps = _local_deps_for_env(env)
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    queue_limit = getattr(args, "queue_limit", 8)
    if not 1 <= int(queue_limit) <= 8:
        env.err("ошибка: --queue-limit должен быть в диапазоне 1..8")
        return EXIT_USAGE
    if args.offline:
        env.err("локальный offline-режим (явно): сервер не используется, работает модель из конфигурации")
    extra: dict[str, Any] = {}
    # Стык с W045-02 (Z3): intake только по явному --intake, независимо от --approval/--mode.
    # Параметр `intake_mode` у run_chat_repl появляется после слияния Z3.
    if "intake_mode" in inspect.signature(run_chat_repl).parameters:
        extra["intake_mode"] = getattr(args, "intake", "off")
    return run_chat_repl(cfg, env.deps, client=env.client, input_fn=env.input_fn, out_fn=env.out,
                         approval_mode=approval, initial_session_id=args.session,
                         phase=phase,
                         blocking_turn=bool(getattr(args, "blocking_turn", False)),
                         queue_limit=int(queue_limit), **extra)


def _server_task_view(task: dict) -> dict:
    ctx = task.get("harness_v1") or {}
    return {"task_id": task.get("task_id"), "state": task.get("state"), "role": task.get("role"),
            "revision": task.get("revision"), "result_outcome": task.get("result_outcome"),
            "goal_preview": task.get("goal_preview"), "updated_at": task.get("updated_at"),
            "parent_task_id": task.get("parent_task_id"), "workspace_revision": ctx.get("workspace_revision")}


def _harness_tasks(client, *, limit: int = 100) -> list[dict]:
    items = client.list_tasks(limit=limit)["items"]
    return [t for t in items if t.get("harness_v1") and not t.get("parent_task_id")]


def _resolve_session(env: _Env, client) -> str | None:
    args = env.args
    if getattr(args, "last", False):
        tasks = _harness_tasks(client)
        return tasks[0]["task_id"] if tasks else None
    return getattr(args, "session_id", None)


def _unavailable(env: _Env, what: str, json_mode: bool = False) -> int:
    env.err(f"недоступно: {what}")
    if json_mode:
        _emit({"type": "error", "message": f"unavailable: {what}", "code": "unavailable", "exit_code": EXIT_UNAVAILABLE}, env.stdout)
    return EXIT_UNAVAILABLE


_SUMMARY_ERROR_TEXT: dict[str, str] = {
    "invalid_session_id": "недопустимый id сессии",
    "session_not_found": "сессия не найдена",
    "unsafe_session_source": "небезопасный или не приватный источник сессии",
    "unsafe_output_path": "небезопасный путь вывода",
    "summary_output_too_large": "сводка превышает допустимый размер",
    "source_changed_during_read": "источник сессии изменён во время чтения",
    "session_summary_failed": "ошибка сводки сессии",
    "journal_line_too_large": "строка журнала превышает внутренний предел",
}


def _summary_error(
    env: _Env, code: str, json_mode: bool, *, exit_code: int = EXIT_USAGE
) -> int:
    text = _SUMMARY_ERROR_TEXT.get(code, "ошибка сводки сессии")
    try:
        env.err(f"ошибка сводки: {text}")
    except (OSError, ValueError):
        pass
    if json_mode:
        try:
            _emit({"type": "error", "code": code, "message": text, "exit_code": exit_code}, env.stdout)
        except (OSError, ValueError):
            pass
    return exit_code


def _summary_unavailable(env: _Env, what: str, json_mode: bool = False) -> int:
    """Summary-only server-unavailable answer that survives closed stdout/stderr.

    Keeps the existing `_unavailable` message/JSON shape while treating closed
    stream ValueError/OSError as best-effort diagnostics, never swallowing other
    exceptions and never opening owner/credentials/source.
    """
    try:
        env.err(f"недоступно: {what}")
    except (OSError, ValueError):
        pass
    if json_mode:
        try:
            _emit(
                {"type": "error", "message": f"unavailable: {what}", "code": "unavailable", "exit_code": EXIT_UNAVAILABLE},
                env.stdout,
            )
        except (OSError, ValueError):
            pass
    return EXIT_UNAVAILABLE


def _target_task(env: _Env, client, session_id: str, agent: str) -> str:
    if not _is_uuid(session_id):
        raise ValueError("session_id: нужен UUID серверной задачи")
    if agent in ("root", ""):
        return session_id
    if _is_uuid(agent):
        return agent
    root = client.task_tree(session_id)["tree"]
    labels = {f"root.{n}": child["task_id"] for n, child in enumerate(root.get("children") or [], 1)}
    if agent not in labels:
        raise ValueError(f"агент {agent!r} не найден в дереве задачи; используйте root, root.N или Task UUID")
    return labels[agent]


def _cmd_sessions_server(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    cmd = args.sessions_cmd
    json_mode = args.json
    try:
        # Pure guards first: unsupported commands and syntactically invalid non-`--last`
        # ids must be answered before any owner client, credential, socket or source access.
        if cmd in ("archive", "unarchive"):
            return _unavailable(env, f"{cmd}: у серверного контракта нет такой операции (не имитируется)", json_mode)
        if cmd in ("rewind", "restore"):
            return _unavailable(env, "sessions rewind/restore работает с локальными чекпоинтами и write-journal; "
                                     "используйте --offline", json_mode)
        if cmd == "card":
            return _unavailable(env, "sessions card работает с локальными сессиями; используйте --offline", json_mode)
        if cmd != "list" and not getattr(args, "last", False):
            guarded_sid = getattr(args, "session_id", None)
            if guarded_sid is None:
                if cmd in ("resume", "fork"):
                    env.err("ошибка: нет серверных сессий (--last) или не указан id")
                else:
                    env.err("ошибка: нужен UUID серверной задачи")
                return EXIT_USAGE
            if not _is_uuid(guarded_sid):
                env.err("ошибка: серверная сессия — это UUID задачи (локальные: --offline)")
                return EXIT_USAGE
        if cmd == "fork" and not getattr(args, "prompt", None):
            env.err("ошибка: fork требует цель новой задачи (prompt)")
            return EXIT_USAGE
        client = env.owner()
        if cmd == "list":
            tasks = [_server_task_view(t) for t in _harness_tasks(client)]
            if json_mode:
                _emit({"type": "sessions.list", "items": tasks}, env.stdout)
            elif not tasks:
                env.out("сессий пока нет.")
            for t in ([] if json_mode else tasks):
                env.out(f"{t['task_id']}  состояние={t['state']}  исход={t['result_outcome']}  цель={t['goal_preview']}")
            return EXIT_OK
        sid = _resolve_session(env, client)
        if cmd in ("resume", "fork") and sid is None:
            env.err("ошибка: нет серверных сессий (--last) или не указан id")
            return EXIT_USAGE
        if sid is None:
            env.err("ошибка: нужен UUID серверной задачи")
            return EXIT_USAGE
        if not _is_uuid(sid):
            env.err("ошибка: серверная сессия — это UUID задачи (локальные: --offline)")
            return EXIT_USAGE
        if cmd in ("show", "status"):
            task = client.get_task(sid)
            control = client.task_control(sid)
            tree = client.task_tree(sid) if cmd == "show" else None
            view = {"type": "session.status", **_server_task_view(task), "logical": control["logical"],
                    "physical": control["physical"]}
            if tree is not None:
                view["tree"] = tree
            if json_mode:
                _emit(view, env.stdout)
            else:
                env.out(f"задача {sid}: логически={control['logical'].get('state')} "
                        f"физически={control['physical'].get('state')} исход={task.get('result_outcome')}")
                if tree is not None:
                    env.out(f"дерево: всего задач={tree.get('total')}, стоимость={tree.get('total_cost_usd')} USD")
                    for n, child in enumerate((tree["tree"].get("children") or []), 1):
                        env.out(f"  root.{n} -> {child['task_id']} [{child.get('role')}] {child.get('state')}")
            return EXIT_OK
        if cmd == "events":
            sink = Sink(bool(json_mode), env.stdout, env.stderr)
            store = StateStore(cfg)
            if args.from_start:
                client.reset_cursor(sid)
                store.update(sid, cursor=None)
            res = follow(client, sid, sink.event if json_mode else (lambda o: env.out(_human(o))), store,
                         until_terminal=args.follow)
            if res.logical:
                env.err(f"логически={res.logical} физически={res.physical}")
            return EXIT_OK
        if cmd == "export":
            from .client_session import human_line

            lines = [f"# Серверная задача `{sid}`", ""]
            client.reset_cursor(sid)
            try:
                follow(client, sid, lambda o: lines.append(f"- {human_line(o)}"), _EphemeralState(), until_terminal=False)
            finally:
                client.reset_cursor(sid)
            md = "\n".join(lines) + "\n"
            if args.output:
                try:
                    safe_write_export_text(args.output, md, create_parents=True)
                except SessionExportGuardError as exc:
                    env.err(f"ошибка экспорта: {exc}")
                    return EXIT_USAGE
                env.out(f"отчёт сохранён в {args.output}")
            else:
                env.stdout.write(md)
            return EXIT_OK
        if cmd == "steer":
            target = _target_task(env, client, sid, args.agent)
            override = args.override_id or str(uuid.uuid4())
            env.err(f"override_id={override} (для повтора того же запроса после неизвестного исхода: --override-id)")
            receipt = client.steer(target, args.text, override_id=override)
            if json_mode:
                _emit({"type": "session.steer", "task_id": target, **receipt}, env.stdout)
            else:
                env.out(f"указание принято: override={receipt['override_id']} pending={receipt['pending']} "
                        "(применение подтверждает событие steer_applied)")
            return EXIT_OK
        if cmd in ("pause", "unpause", "cancel"):
            task = client.get_task(sid)
            revision = str(task["revision"])
            if cmd == "pause":
                client.pause_task(sid, str(uuid.uuid4()), revision, args.reason)
            elif cmd == "cancel":
                client.cancel_task(sid, str(uuid.uuid4()), revision, subtree=args.tree)
            else:
                holds = [h for h in task.get("holds") or [] if h.get("kind") == "owner"]
                if not holds:
                    env.err("нет паузы владельца")
                    if json_mode:
                        _emit({"type": "error", "message": "нет паузы владельца", "code": "no_owner_pause",
                               "exit_code": EXIT_CONFLICT, "task_id": sid}, env.stdout)
                    return EXIT_CONFLICT
                client.resume_task(sid, str(uuid.uuid4()), revision, holds[0]["hold_id"])
            note = f"{cmd}: принято сервером; физическая остановка — отдельно (harness sessions status {sid})"
            if json_mode:
                _emit({"type": f"session.{cmd}", "task_id": sid, "accepted": True, "revision": revision}, env.stdout)
                env.err(note)
            else:
                env.out(note)
            return EXIT_OK
        if cmd == "resume":
            sink = Sink(json_mode, env.stdout, env.stderr)
            if args.prompt:
                override = str(uuid.uuid4())
                env.err(f"override_id={override}")
                client.steer(sid, args.prompt, override_id=override)
            kr, kh = env.ssh()
            sink.event({"type": "thread.started", "thread_id": sid})
            return watch_and_finish(cfg, client, sid, RunOptions(json_mode=json_mode, poll=max(0.05, args.poll_interval)), sink,
                                    store=StateStore(cfg), key_resolver=kr, known_hosts_lines=kh, runner=env.runner)
        if cmd == "fork":
            if not args.prompt:
                env.err("ошибка: fork требует цель новой задачи (prompt)")
                return EXIT_USAGE
            src = client.get_task(sid)
            ctx = src.get("harness_v1") or {}
            if not ctx:
                env.err("ошибка: задача не harness-задача")
                return EXIT_USAGE
            command_id = str(uuid.uuid4())
            env.err(f"command_id={command_id}")
            created = client.create_task(command_id, args.prompt, node_id=ctx["server_id"],
                                         chat_session_id=ctx["chat_session_id"], workspace_revision=ctx["workspace_revision"])
            StateStore(cfg).update(created["task_id"], command_id=command_id, workspace_revision=ctx["workspace_revision"],
                                   base_hashes=StateStore(cfg).load(sid).get("base_hashes") or {})
            env.err("fork: новая задача над той же неизменяемой ревизией входа; история диалога не копируется")
            if json_mode:
                _emit({"type": "thread.started", "thread_id": created["task_id"], "forked_from": sid,
                       "workspace_revision": ctx["workspace_revision"]}, env.stdout)
            else:
                env.out(created["task_id"])
            return EXIT_OK
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except RemotePluginUnavailableError as exc:
        return env.fail(exc, json_mode=json_mode)
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    except KeyError:
        env.err("ошибка: неожиданный ответ сервера")
        return EXIT_UNKNOWN
    except Exception as exc:
        if isinstance(exc, (ValueError, *_owner_error_types())):
            return env.fail(exc, json_mode=json_mode)
        raise
    return EXIT_USAGE


class _EphemeralState:
    def __init__(self) -> None:
        self._data: dict[str, dict] = {}

    def load(self, name: str) -> dict:
        return dict(self._data.get(name, {}))

    def update(self, name: str, **fields) -> dict:
        self._data.setdefault(name, {}).update(fields)
        return dict(self._data[name])


def _human(obj: dict) -> str:
    from .client_session import human_line

    return human_line(obj)


def _newest_local(base: Path) -> str | None:
    items = [item for item in list_sessions(base) if not item.get("archived", False)]
    return items[-1]["session_id"] if items else None


def _rewind_mode(args) -> str:
    if getattr(args, "both", False):
        return "both"
    if getattr(args, "task", False):
        return "task"
    return "files"


def _cmd_sessions_rewind(env: _Env, base: Path) -> int:
    from .port import ToolError
    from .rewind import SessionRewind

    args = env.args
    sid = getattr(args, "session_id", None) or (_newest_local(base) if getattr(args, "last", False) else None)
    if not sid:
        env.err("ошибка: укажите session_id или --last")
        return EXIT_USAGE
    if not SESSION_ID.fullmatch(str(sid)):
        env.err("ошибка: недопустимый id сессии (invalid_session_id)")
        return EXIT_USAGE
    try:
        session_dir = validate_session_path(base, str(sid))
    except SessionError:
        env.err("ошибка: небезопасный путь сессии (unsafe_session_source)")
        return EXIT_USAGE
    if not session_dir.is_dir():
        env.err("ошибка: сессия не найдена (session_not_found)")
        return EXIT_USAGE
    try:
        rewind = SessionRewind(session_dir, Path(env.cfg.workspace.root))
        points = rewind.points()
        if args.list or args.to is None:
            if getattr(args, "json", False):
                _emit({"type": "sessions.rewind.list", "session_id": str(sid), "points": points}, env.stdout)
                return EXIT_OK
            if not points:
                env.out("точек rewind нет: журнал записей пуст или отсутствует.")
                return EXIT_OK
            env.out(f"точки rewind сессии {sid} (write_seq — шаг — файл — разговор):")
            for point in points:
                ts = f"  время={point['ts']}" if point.get("ts") else ""
                affected = point.get("path") or "-"
                conv = f"да ({point['conversation_messages']})" if point["conversation"] else "нет"
                env.out(f"  seq={point['write_seq']}  шаг={point['step']}  файл={affected}{ts}  "
                        f"разговор={conv}  файлов_в_истории={point['tracked_files']}")
            return EXIT_OK

        seq, mode = int(args.to), _rewind_mode(args)
        by_seq = {int(point["write_seq"]): point for point in points}
        target = by_seq.get(seq)
        if target is None:
            env.err(f"ошибка: точки rewind seq={seq} нет (--list покажет доступные)")
            return EXIT_USAGE
        if mode in ("task", "both") and not target["conversation"]:
            env.err(f"ошибка: для seq={seq} нет снимка разговора; доступен только --files")
            return EXIT_UNAVAILABLE
        if mode in ("files", "both") and not target["files_available"]:
            env.err(f"ошибка: для seq={seq} нет проверенных версий файлов; доступен только --task")
            return EXIT_UNAVAILABLE
        if not args.dry_run and not args.yes:
            if not env.stdin.isatty() and env.input_fn is input:
                env.err("ошибка: подтверждение недоступно без TTY; повторите с --yes (или сначала --dry-run)")
                return EXIT_USAGE
            try:
                answer = env.input_fn(f"rewind к seq={seq} ({mode}): продолжить? [y/N] ").strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes", "д", "да"):
                env.out("отменено.")
                return EXIT_OK

        outcome = rewind.restore(seq, mode, dry_run=bool(args.dry_run))
        if getattr(args, "json", False):
            _emit({"type": "sessions.rewind.preview" if outcome.dry_run else "sessions.rewind",
                   "session_id": str(sid), "mode": outcome.mode, "to_write_seq": outcome.write_seq,
                   "dry_run": outcome.dry_run, "plan": list(outcome.plan),
                   "restored": list(outcome.restored), "deleted": list(outcome.deleted),
                   "kept": list(outcome.kept), "conflicts": list(outcome.conflicts),
                   "fork": outcome.fork, "event_seq": outcome.event_seq,
                   "conversation_messages": outcome.conversation_messages}, env.stdout)
            return EXIT_OK if outcome.dry_run or not outcome.conflicts else EXIT_CONFLICT

        if outcome.dry_run:
            env.out(f"rewind (dry-run) к seq={seq}, шаг={target['step']}, режим={mode}:")
            for item in outcome.plan:
                env.out(f"  файл {item['path']}: {item['status']} ({item['reason']})")
            if mode in ("task", "both"):
                env.out(f"  разговор: {outcome.conversation_messages} сообщений — будет создан fork")
            env.out("  файлы и история не изменены.")
            return EXIT_OK
        env.out(f"rewind выполнен: seq={seq}, шаг={target['step']}, режим={mode}")
        if mode in ("files", "both"):
            env.out(f"  файлы: восстановлено={len(outcome.restored)}, удалено={len(outcome.deleted)}, "
                    f"оставлено={len(outcome.kept)}, конфликтов={len(outcome.conflicts)}")
            if outcome.restored:
                env.out("  восстановлены: " + ", ".join(outcome.restored))
            if outcome.deleted:
                env.out("  удалены: " + ", ".join(outcome.deleted))
            if outcome.conflicts:
                env.err("  конфликты (внешние правки — не тронуты): " + ", ".join(outcome.conflicts))
        if outcome.fork:
            env.out(f"  fork разговора: {outcome.fork} (оригинал не изменён; добавлено событие restore #{outcome.event_seq})")
            env.out(f"  продолжить: harness sessions resume {outcome.fork}")
        else:
            env.out(f"  событие restore #{outcome.event_seq} добавлено в журнал сессии (история не удалена)")
        return EXIT_CONFLICT if outcome.conflicts else EXIT_OK
    except SessionExportGuardError as exc:
        env.err(f"ошибка rewind: {_session_error_message(exc)}")
        return EXIT_USAGE
    except ToolError as exc:
        env.err(f"ошибка rewind: {redact(str(exc))}")
        return EXIT_USAGE
    except SessionError as exc:
        env.err(f"ошибка rewind: {_session_error_message(exc)}")
        return EXIT_USAGE
    except OSError:
        env.err("ошибка rewind: локальная ошибка ввода-вывода")
        return EXIT_USAGE


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"unsupported JSON constant: {value}")


def _read_local_summary_card(base: Path, sid: str) -> tuple[dict[str, Any] | None, str | None]:
    if not base.is_dir():
        return None, "summary_card_missing"
    session_dir = base / sid
    card_path = session_dir / SUMMARY_CARD_FILENAME
    if (os.path.lexists(session_dir) and session_dir.is_symlink()) or (
        os.path.lexists(card_path) and card_path.is_symlink()
    ):
        return None, "summary_card_invalid_path"
    base_resolved = base.resolve()
    session_resolved = session_dir.resolve()
    card_resolved = card_path.resolve()
    if not session_resolved.is_relative_to(base_resolved) or not card_resolved.is_relative_to(base_resolved):
        return None, "summary_card_invalid_path"
    rel_card = str(Path(sid) / SUMMARY_CARD_FILENAME)
    rel_resolved = str(card_resolved.relative_to(base_resolved))
    if (
        is_secret_path(sid)
        or is_secret_path(rel_card)
        or is_secret_path(rel_resolved)
        or is_vcs_or_config_path(sid)
        or is_vcs_or_config_path(rel_card)
    ):
        return None, "summary_card_invalid_path"
    if not os.path.lexists(card_path):
        return None, "summary_card_missing"

    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    dir_fd = -1
    file_fd = -1
    try:
        dir_fd = os.open(session_dir, dir_flags)
        file_fd = os.open(SUMMARY_CARD_FILENAME, file_flags, dir_fd=dir_fd)
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "summary_card_invalid_path"
        if st.st_size > MAX_CARD_BYTES:
            return None, "summary_card_too_large"
        chunks = bytearray()
        while len(chunks) <= MAX_CARD_BYTES:
            chunk = os.read(file_fd, MAX_CARD_BYTES + 1 - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) > MAX_CARD_BYTES:
            return None, "summary_card_too_large"
        raw = bytes(chunks)
    except FileNotFoundError:
        return None, "summary_card_missing"
    except OSError:
        return None, "summary_card_invalid_path"
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        if dir_fd >= 0:
            os.close(dir_fd)

    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError):
        return None, "summary_card_invalid"
    if not isinstance(parsed, dict):
        return None, "summary_card_invalid"
    if type(parsed.get("version")) is not int or parsed["version"] != CARD_VERSION:
        return None, "summary_card_invalid"
    if "summary" in parsed and not isinstance(parsed["summary"], str):
        return None, "summary_card_invalid"
    return parsed, None


def _cmd_sessions_export_summary(env: _Env) -> int:
    args = env.args
    json_mode = bool(getattr(args, "json", False))
    sid = getattr(args, "session_id", None)
    if not isinstance(sid, str):
        return _summary_error(env, "invalid_session_id", json_mode)
    base = Path(env.cfg.session.dir)
    try:
        validate_session_id(sid)
        if getattr(args, "output", None) is not None:
            # Pure path policy/containment check; no source or environment access yet.
            _validate_output_path(args.output, (base, sid))
            check_export_output(args.output, create_parents=True)
    except SessionExportGuardError as exc:
        code = exc.code if isinstance(getattr(exc, "code", None), str) else "unsafe_output_path"
        return _summary_error(env, code, json_mode)

    if env.cfg.server is not None and not getattr(args, "offline", False):
        return _summary_unavailable(
            env,
            "sessions export --summary работает только с локальными сессиями; используйте --offline",
            json_mode,
        )

    try:
        snapshot = read_session_snapshot(base, sid)
        output = build_summary_output(snapshot, json_mode=json_mode)
    except SummaryOutputTooLarge:
        return _summary_error(env, "summary_output_too_large", json_mode)
    except SessionExportGuardError as exc:
        code = exc.code if isinstance(getattr(exc, "code", None), str) else "session_summary_failed"
        return _summary_error(env, code, json_mode)
    except (SessionError, OSError, ValueError):
        return _summary_error(env, "session_summary_failed", json_mode)

    if getattr(args, "output", None) is not None:
        protected_files = [
            (snapshot.journal.source_identity.st_dev, snapshot.journal.source_identity.st_ino)
        ]
        if snapshot.checkpoint.identity is not None:
            protected_files.append(
                (snapshot.checkpoint.identity.st_dev, snapshot.checkpoint.identity.st_ino)
            )
        if snapshot.changed_during_read:
            # A stale snapshot is explicitly marked and may be written outside the
            # protected source dir; do not abort publication only because a source
            # inode was replaced after the read.  Path/dir overlap and hardlink
            # checks still run in safe_write_export_text.
            protected_files = []
        try:
            safe_write_export_text(
                args.output,
                output.text,
                protected_session=(base, sid),
                protected_dir_identity=snapshot.session_dir_identity,
                protected_file_identities=protected_files,
                create_parents=True,
            )
        except SourceChangedDuringRead:
            return _summary_error(env, "source_changed_during_read", json_mode, exit_code=EXIT_CONFLICT)
        except SessionExportGuardError as exc:
            code = exc.code if isinstance(getattr(exc, "code", None), str) else "unsafe_output_path"
            return _summary_error(env, code, json_mode)
        except OSError:
            return _summary_error(env, "unsafe_output_path", json_mode)
        return output.exit_code

    try:
        env.stdout.write(output.text)
        env.stdout.flush()
    except BrokenPipeError:
        return EXIT_OK
    except (OSError, ValueError):
        return _summary_error(env, "session_summary_failed", json_mode)
    return output.exit_code


_CARD_ERROR_TEXT: dict[str, str] = {
    "invalid_session_id": "недопустимый идентификатор сессии",
    "summary_card_missing": "карточка итога не найдена",
    "summary_card_invalid_path": "небезопасный путь карточки итога",
    "summary_card_too_large": "карточка итога превышает допустимый размер",
    "summary_card_invalid": "карточка итога повреждена или несовместима",
}


def _cmd_sessions_card(env: _Env, base: Path) -> int:
    args = env.args
    json_mode = bool(getattr(args, "json", False))
    html_mode = bool(getattr(args, "html", False))

    def _card_err(code: str) -> int:
        text = _CARD_ERROR_TEXT.get(code, "ошибка карточки итога")
        env.err(f"ошибка: {text} ({code})")
        if json_mode:
            _emit({"type": "error", "code": code, "message": text, "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE

    if json_mode and html_mode:
        env.err("ошибка: --json и --html несовместимы")
        return EXIT_USAGE

    sid = getattr(args, "session_id", None)
    if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
        return _card_err("invalid_session_id")

    card, err_code = _read_local_summary_card(base, sid)
    if err_code is not None or card is None:
        code = err_code or "summary_card_missing"
        return _card_err(code)

    # H08-S06-05: re-derive action statuses strictly from host metadata (never untrusted text).
    if isinstance(card.get("actions"), list):
        card = dict(card)
        card["actions"] = summarize_action_receipts(card["actions"])

    if html_mode:
        html_doc = render_html(card)
        env.stdout.write(html_doc if html_doc.endswith("\n") else html_doc + "\n")
        env.stdout.flush()
        return EXIT_OK

    if json_mode:
        _emit(card, env.stdout)
    else:
        env.out(json.dumps(card, ensure_ascii=False, indent=2))
    return EXIT_OK


def _cmd_sessions_local(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    base = Path(cfg.session.dir)
    cmd = args.sessions_cmd
    try:
        if cmd in ("archive", "unarchive"):
            from .loop import _handoff_support

            directory = validate_session_path(base, args.session_id)
            if not directory.is_dir():
                raise SessionError("сессия не найдена")
            hm = _handoff_support()
            if getattr(hm, "RUN_LOCK_FILE", None) is None:
                return _unavailable(env, "локальный архив требует поддержки блокировки сессии", args.json)
            try:
                with hm.HandoffStore(directory).claim():
                    state = set_session_archived(directory, cmd == "archive")
            except hm.HandoffError as exc:
                env.err(f"ошибка сессии: {exc}")
                return EXIT_CONFLICT
            result = {"type": "sessions." + cmd, "session_id": args.session_id, "archived": state["archived"]}
            if args.json:
                _emit(result, env.stdout)
            else:
                env.out(f"{args.session_id}: " + ("в архиве" if state["archived"] else "архив снят"))
            return EXIT_OK
        if cmd in ("rewind", "restore"):
            return _cmd_sessions_rewind(env, base)
        if cmd == "card":
            return _cmd_sessions_card(env, base)
        if cmd == "list":
            # Стык с W045-03 (Z2): `harden_session_dir` сужает права старых сессий (0700/0600).
            harden = getattr(session_module, "harden_session_dir", None)
            if harden is not None and base.is_dir():
                for entry in sorted(base.iterdir()):
                    if SESSION_ID.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink():
                        harden(entry)
            items = list_sessions(base)
            if getattr(args, "json", False):
                _emit({"type": "sessions.list", "items": items}, env.stdout)
                return EXIT_OK
            if not items:
                env.out("сессий пока нет.")
                return EXIT_OK
            for item in items:
                env.out(
                    f"{item['session_id']}  " + ("[архив]  " if item.get("archived") else "") +
                    f"фаза={item['phase']}  шагов={item['steps']}  "
                    f"агентов={item['agents_count']}  usd={item['usd']:.4f}  цель={item['goal']}"
                )
            return EXIT_OK
        if cmd == "show":
            records = read_session_records(base, args.session_id)
            if args.agent:
                selected = agent_events(records, args.agent)
                if not selected:
                    env.out(f"событий для агента {args.agent} не найдено.")
                    return EXIT_PARTIAL
                for rec in selected:
                    env.out(format_step_line(rec))
            else:
                env.out(format_agent_tree(records))
                env.out("---")
                for rec in records:
                    env.out(format_step_line(rec))
            return EXIT_OK
        if cmd == "export":
            journal = read_session_journal(base, args.session_id)
            if journal.changed_during_read:
                raise SourceChangedDuringRead()
            md = render_session_markdown(args.session_id, journal.records, journal.skipped_lines)
            if args.output:
                safe_write_export_text(
                    args.output,
                    md,
                    protected_session=(base, args.session_id),
                    protected_dir_identity=(
                        journal.session_dir_identity.st_dev,
                        journal.session_dir_identity.st_ino,
                    ),
                    protected_file_identities=[
                        (journal.source_identity.st_dev, journal.source_identity.st_ino),
                    ],
                    create_parents=True,
                )
                env.out(f"отчёт сохранён в {args.output}")
            else:
                env.stdout.write(md)
            return EXIT_OK
        if cmd == "resume":
            sid = _newest_local(base) if args.last else args.session_id
            if not sid:
                env.err("ошибка: нет локальных сессий или не указан id")
                return EXIT_USAGE
            env.args = argparse.Namespace(**{**vars(args), "resume": sid, "task": None, "prompt": None, "json": args.json,
                                             "output_last_message": None, "offline": True, "detach": False, "poll_interval": 1.0,
                                             "command_id": None, "role": "coder", "important": False, "mode": "careful"})
            return _cmd_run(env)
        if cmd in ("fork", "status", "events", "steer", "pause", "unpause", "cancel"):
            return _unavailable(env, f"sessions {cmd} требует серверного режима ([server]+[owner]); локальная имитация не предоставляется",
                                getattr(args, "json", False))
    except SessionExportGuardError as exc:
        message = _session_error_message(exc)
        if cmd == "export":
            env.err(f"ошибка экспорта: {message}")
        else:
            env.err(f"ошибка сессии: {message}")
        return EXIT_USAGE
    except SessionError as exc:
        env.err(f"ошибка сессии: {_session_error_message(exc)}")
        return EXIT_USAGE
    return EXIT_USAGE


_SESSION_ERROR_TEXT: dict[str, str] = {
    "invalid_session_id": "недопустимый id сессии",
    "session_not_found": "сессия не найдена",
    "unsafe_session_source": "небезопасный или не приватный источник сессии",
    "source_changed_during_read": "источник сессии изменён во время чтения",
    "unsafe_output_path": "небезопасный путь вывода",
    "session_summary_failed": "ошибка сводки сессии",
    "summary_output_too_large": "сводка превышает допустимый размер",
    "journal_line_too_large": "строка журнала превышает внутренний предел",
}


def _session_error_message(exc: BaseException) -> str:
    """Static, contextual human text for a session-layer error without raw echoes."""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code):
        text = _SESSION_ERROR_TEXT.get(code, "ошибка сессии")
        return f"{text} ({code})"
    text = redact(str(exc)).strip()
    if text.startswith("недопустимое имя сессии"):
        return "недопустимое имя сессии"
    return text or "ошибка сессии"


def _normalize_last(env: _Env) -> int | None:
    args = env.args
    if args.sessions_cmd not in ("resume", "fork") or not getattr(args, "last", False):
        return None
    if args.session_id is not None:
        if args.prompt is not None:
            env.err("ошибка: с --last нельзя указывать id сессии вместе с указанием; задайте только PROMPT")
            return EXIT_USAGE
        args.prompt, args.session_id = args.session_id, None
    return None


def _cmd_sessions(env: _Env) -> int:
    if _normalize_last(env) is not None:
        return EXIT_USAGE
    if getattr(env.args, "sessions_cmd", None) == "export" and getattr(env.args, "summary", False):
        return _cmd_sessions_export_summary(env)
    if env.server_mode:
        return _cmd_sessions_server(env)
    return _cmd_sessions_local(env)


def _plan_session(env: _Env) -> tuple[str, Path] | None:
    base = Path(env.cfg.session.dir)
    sid = getattr(env.args, "session", None)
    if sid is not None:
        if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
            env.err(f"недопустимое имя сессии: {sid!r}")
            return None
        try:
            session_dir = validate_session_path(base, sid)
        except SessionError:
            env.err("небезопасный путь сессии")
            return None
        if not session_dir.is_dir():
            env.err(f"нет локальной сессии {sid}")
            return None
        return sid, session_dir
    newest = _newest_local(base)
    if newest is None:
        env.err("нет локальных сессий: создайте сессию или укажите --session")
        return None
    try:
        session_dir = validate_session_path(base, newest)
    except SessionError:
        env.err("небезопасный путь сессии")
        return None
    return newest, session_dir


def _latest_plan_file(session_dir: Path) -> Path | None:
    plan_dir = session_dir / "plan"
    try:
        files = [path for path in plan_dir.glob("plan-*.md")
                 if path.is_file() and path.stem.split("-", 1)[-1].isdigit()]
    except OSError:
        return None
    if not files:
        return None
    return max(files, key=lambda path: int(path.stem.split("-", 1)[1]))


def _cmd_plan_ingest(env: _Env) -> int:
    args = env.args
    roots = list(args.root) if args.root else list(plan_ingest.default_plan_roots())
    if not roots:
        env.err("ошибка: план-доки не найдены; укажите --root DIR")
        return EXIT_USAGE
    try:
        policy = plan_ingest.IngestPolicy(large_title_chars=args.large_title_chars,
                                          gate_all=args.gate_all, gate_none=args.gate_none)
        report = plan_ingest.ingest(roots, policy=policy)
        if args.out:
            plan_ingest.write_backlog_if_changed(args.out, report)
    except (ValueError, OSError) as exc:
        env.err(f"ошибка plan ingest: {exc}")
        return EXIT_USAGE
    payload = report.to_dict()
    if args.json:
        _emit(payload, env.stdout)
    else:
        s = payload["summary"]
        env.out(f"backlog: источников={s['sources']}, задач={s['items']} "
                f"(этапов={s['stages']}, заданий={s['tasks']}), дублей={s['duplicates']}, "
                f"owner-gate={s['owner_gate']}, auto={s['auto']}, digest={payload['digest'][:16]}")
    return EXIT_OK


def _cmd_plan_split(env: _Env) -> int:
    from .modes import ZoneIntegrationError, split_plan_zones

    resolved = _plan_session(env)
    if resolved is None:
        return EXIT_USAGE
    _sid, session_dir = resolved
    args = env.args
    plan_path = Path(args.plan).expanduser() if args.plan else _latest_plan_file(session_dir)
    if plan_path is None:
        env.err("нет плана: укажите --plan FILE или запишите план в сессии (plan_write)")
        return EXIT_USAGE
    try:
        plan_text = plan_path.read_text(encoding="utf-8")
        zone_map_text = Path(args.zone_map).expanduser().read_text(encoding="utf-8") if args.zone_map else None
        report = split_plan_zones(
            plan_text, session_dir=session_dir, workspace=Path(env.cfg.workspace.root),
            config=env.cfg.plan_split, allowlist=env.cfg.verification.allowlist,
            zone_map_text=zone_map_text, run_id=args.run_id,
        )
    except (ZoneIntegrationError, ValueError, OSError) as exc:
        env.err(f"ошибка plan split: {exc}")
        return EXIT_USAGE
    if args.json:
        _emit({"type": "plan.split.ready", **report}, env.stdout)
    else:
        env.out(f"plan split: run={report['run_id']}, зон={len(report['zones'])}, "
                f"волн={len(report['waves'])}, base={report['base_sha'][:12]}, "
                f"каталог={session_dir / 'zones' / report['run_id']}")
    return EXIT_OK


def _cmd_plan_run(env: _Env) -> int:
    from .children import ChildManager
    from .loop import _build
    from .modes import ZoneIntegrationError, run_split_zones
    from .subagent_registry import default_registry

    resolved = _plan_session(env)
    if resolved is None:
        return EXIT_USAGE
    _sid, session_dir = resolved
    cfg = env.cfg
    workspace = Path(cfg.workspace.root)
    deps = env.deps or _local_deps_for_env(env)
    try:
        session = Session(Path(cfg.session.dir), _sid).create()
        loop = _build(cfg, deps, session, role="lead")
        rights = default_registry(workspace).allowed_tools("lead", is_root=True)
        manager = ChildManager(
            loop._run_child, cfg.limits, depth=0, parent_rights=rights,
            owner="root", workspace=workspace,
            max_parallel=cfg.subagents.max_parallel,
            max_spawns_per_call=cfg.subagents.max_spawns_per_call,
            max_live=cfg.subagents.max_live,
        )

        def observer(name: str, payload: dict[str, Any]) -> None:
            session.append_step({"agent": "root", "kind": name, **payload})

        result = run_split_zones(
            manager, session_dir=session_dir, workspace=workspace, config=cfg.plan_split,
            allowlist=cfg.verification.allowlist, run_id=env.args.run_id, observer=observer,
        )
    except (ZoneIntegrationError, ValueError, OSError, SessionError) as exc:
        env.err(f"ошибка plan run: {exc}")
        return EXIT_USAGE
    payload = result.to_dict()
    if env.args.json:
        _emit({"type": "plan.run.finished", **payload}, env.stdout)
    else:
        totals = payload.get("totals", {})
        env.out(f"plan run {result.run_id}: статус={result.status}, merged={totals.get('merged', 0)}, "
                f"failed={totals.get('failed', 0)}, rejected={totals.get('rejected', 0)}, "
                f"skipped={totals.get('skipped', 0)}, отчёт={result.zones_json}")
    return EXIT_OK if result.status == "completed" else EXIT_PARTIAL


def _cmd_plan(env: _Env) -> int:
    sub = getattr(env.args, "plan_cmd", None)
    if sub == "split":
        return _cmd_plan_split(env)
    if sub == "run":
        return _cmd_plan_run(env)
    return _cmd_plan_ingest(env)


def _cmd_doctor(env: _Env) -> int:
    args, cfg, deps = env.args, env.cfg, env.deps
    kr = env.key_resolver
    if kr is None and args.key_file:
        kr = lambda _ref: args.key_file
    kh = env.known_hosts_lines
    if kh is None and args.known_hosts and Path(args.known_hosts).is_file():
        kh = Path(args.known_hosts).read_text(encoding="utf-8").splitlines()
    model = deps.model if deps is not None else None
    jev_check = None
    local_model_error: ConfigError | None = None
    if deps is not None and hasattr(deps.bridge, "reachable"):
        if cfg.jev.mode != "off":
            jev_check = lambda: bool(deps.bridge.reachable())  # type: ignore[union-attr]
    elif deps is None and not env.server_mode:
        try:
            model = _local_model(cfg)
        except ConfigError as exc:
            local_model_error = exc
        if cfg.jev.mode != "off":
            jev_check = HttpJevBridge(cfg.jev.url, timeout=cfg.jev.timeout).reachable
    owner_client = None
    auth_error: BaseException | None = None
    if env.server_mode:
        try:
            owner_client = env.owner()
        except Exception as exc:
            if isinstance(exc, (RemotePluginUnavailableError, ConfigError, ValueError, *_owner_error_types())):
                auth_error = exc
            else:
                raise
    diagnose_catalog = getattr(model, "diagnose_catalog", None)
    probe_generation = getattr(model, "probe_generation", None)
    model_check = model.check if model is not None and diagnose_catalog is None else None
    doc = run_doctor(cfg, model_check=model_check, jev_check=jev_check, key_resolver=kr, known_hosts_lines=kh,
                     owner_client=owner_client)
    if cfg.jev.mode == "off" and not (env.server_mode and deps is None):
        doc.checks.append(DoctorCheck("jev", True,
                                      "JEV выключен (решение владельца 2026-12-11): опасные действия без второго мнения",
                                      status="warn"))
    # Стык с W045-05 (Z2): поле `Limits.denied_in_row` появляется после слияния Z2.
    denied_in_row = getattr(getattr(cfg, "limits", None), "denied_in_row", None)
    if denied_in_row is not None:
        doc.checks.append(DoctorCheck(
            "limits.denied_in_row", True,
            f"{denied_in_row}: столько отказов пола подряд в --non-interactive до stop permission_required"))

    if diagnose_catalog is not None:
        catalog = diagnose_catalog()
        state = "маршрут /models доступен" if catalog.reachable else catalog.detail
        doc.checks.append(DoctorCheck("model", catalog.reachable, state))
        found = catalog.state == "model_listed"
        doc.checks.append(DoctorCheck("model.id", found, f"{catalog.state} — {catalog.detail}",
                                      status=None if catalog.reachable else "warn"))
    if args.test_generation:
        if probe_generation is None:
            doc.checks.append(DoctorCheck("model.generation", False, "проверка доступна для локального профиля"))
        else:
            probe = probe_generation()
            doc.checks.append(DoctorCheck("model.generation", probe.ok, probe.detail))
    elif diagnose_catalog is not None:
        doc.checks.append(DoctorCheck("model.generation", True, "явная проверка: --test-generation", status="warn"))

    if local_model_error is not None:
        doc.checks.append(DoctorCheck("model", False, f"локальная модель не настроена: {local_model_error}"))
    if env.server_mode and deps is None:
        doc.checks.append(DoctorCheck("model", True, "локальная модель не используется в серверном режиме (не проверено)",
                                      status="warn"))
        doc.checks.append(DoctorCheck("jev", True, "локальный JEV не используется в серверном режиме (не проверено)",
                                      status="warn"))
    if auth_error is not None:
        detail = describe(auth_error) if (_is_owner_client_error(auth_error) or isinstance(auth_error, RemotePluginUnavailableError)) else str(auth_error)
        code = classify(auth_error)[0] if (_is_owner_client_error(auth_error) or isinstance(auth_error, RemotePluginUnavailableError)) else EXIT_USAGE
        doc.checks.append(DoctorCheck("server.auth", False, detail, exit_code=code))
    notify_receipt = None
    if getattr(args, "notify_test", False):
        from .breakage_report import BreakageReporter

        pub = getattr(deps, "notify", None) if deps is not None else None
        if pub is None:
            pub = lambda _text: True  # noqa: E731
        reporter = BreakageReporter(publish=pub, journal=None, retries=2)
        notify_receipt = reporter.notify_delivery("harness doctor --notify-test")
        doc.checks.append(DoctorCheck("notify_delivery", bool(notify_receipt["delivered"]),
                                      f"outcome={notify_receipt['outcome']} attempts={notify_receipt['attempts']}"))
    from .diagnostics import build_doctor_endpoints_section
    from .keymap_conflicts import diagnose_keymap_conflicts

    keymap = diagnose_keymap_conflicts()
    from urllib.parse import urlsplit

    raw_url = urlsplit(cfg.model.base_url)
    safe_host = raw_url.hostname or ""
    if ":" in safe_host:
        safe_host = f"[{safe_host}]"
    try:
        port = f":{raw_url.port}" if raw_url.port else ""
    except ValueError:
        port = ""
    endpoints = build_doctor_endpoints_section(
        {"model": f"{raw_url.scheme}://{safe_host}{port}"}, timeout=1.0, probe_models=False,
    )
    sandbox = None
    if getattr(args, "verify_sandbox", False):
        from .execution import verify_sandbox_boundaries
        from .linux_sandbox import ExecSandboxRunner, SandboxUnavailable
        from subprocess import CompletedProcess

        runner = ExecSandboxRunner(cfg.workspace.root)
        def isolated(argv):
            try:
                command = ["/usr/bin/python3", *argv[1:]] if sys.platform.startswith("linux") else argv
                return runner.run(command, timeout=5)
            except (SandboxUnavailable, OSError):
                return CompletedProcess(argv, 126, "", "")
        sandbox = verify_sandbox_boundaries(cfg.workspace.root, backend="exec_sandbox", command_runner=isolated)
        doc.checks.append(DoctorCheck("sandbox", sandbox.ok, str(sandbox.completeness)))
    resources = None
    if not env.server_mode:
        from .resource_passport import measure_resources

        resources = measure_resources(cfg.workspace.root).to_dict(now=time.time())
        blocker = resources["launch_blocker"]
        doc.checks.append(DoctorCheck("resources", blocker is None,
                                      str(blocker or "свежий снимок ресурсов; пробная запись во временную область выполнена")))
    choice = getattr(args, "config_choice", None)
    if args.json:
        payload = doc.to_dict()
        payload.update(keymap_conflicts=keymap, endpoints=endpoints)
        if resources is not None:
            payload["resources"] = resources
        if choice is not None:
            payload["config_source"] = choice.to_dict()
        if sandbox is not None:
            payload["sandbox"] = sandbox.as_dict()
        if notify_receipt is not None:
            payload["notify_delivery"] = notify_receipt
        _emit(payload, env.stdout)
    elif args.summary:
        env.out(doc.summary())
    else:
        # W045-13: «итог» — последняя строка, после keymap и эндпоинтов;
        # W045-01: сразу под заголовком — какой конфиг выбран и почему.
        lines = doc.format().splitlines()
        verdict = lines.pop() if lines and lines[-1].startswith("итог:") else None
        if choice is not None:
            lines.insert(1 if lines else 0, choice.describe())
        env.out("\n".join(lines))
        env.out(keymap["summary"])
        reachability = "доступны" if endpoints["ok"] else "не подтверждены"
        env.out(f"Эндпоинты (справочно): {reachability}; DNS/TCP/HTTP, без генерации.")
        if verdict is not None:
            env.out(verdict)
    if doc.ok:
        return EXIT_OK
    for c in doc.checks:
        if c.name == "server.auth" and c.state == "fail" and c.exit_code is not None:
            return c.exit_code
    return EXIT_PARTIAL


def _resolve_cli_config(args: argparse.Namespace) -> Config:
    """W045-01: один порядок для всех команд, кроме `init`/`plugins`/`recipe` без run.

    `--config` > `--workdir` > `harness.toml`/`.harness/config.toml` от cwd вверх до корня
    git (или `/`) > встроенные значения. Выбор и причина — в `args.config_choice` (doctor).
    """
    cmd = getattr(args, "cmd", None)
    if cmd in {"init", "plugins"} or (cmd == "recipe" and getattr(args, "recipe_cmd", None) != "run"):
        # Осознанно: init создаёт конфиг, plugins и recipe validate/render работают без профиля.
        return Config()
    cfg, choice = choose_config(getattr(args, "workdir", None), getattr(args, "config", None), loader=load)
    args.config_choice = choice
    return cfg


def _project_workdir(args: argparse.Namespace) -> Path:
    value = getattr(args, "workdir", None)
    return Path(value).expanduser() if value else Path.cwd()


def _project_error(env: _Env, message: str, detail: str, code: int = EXIT_USAGE) -> int:
    env.err(detail)
    if env.args.json:
        _emit({"type": "error", "message": message, "exit_code": code}, env.stdout)
    return code


def _session_state_line(view: dict) -> str:
    if view.get("cancelled"):
        state = "cancelled"
    elif view.get("finished"):
        state = "finished"
    else:
        state = "active"
    reason = f"  причина={view['cancel_reason']}" if view.get("cancel_reason") else ""
    return (f"{view['session_id']}  {state}  фаза={view.get('phase', 'unknown')}  шагов={view.get('steps', 0)}  "
            f"агентов={view.get('agents_count', 0)}  usd={float(view.get('usd') or 0.0):.4f}  "
            f"цель={view.get('goal', '')}{reason}")


def _init_offline(env: _Env) -> int:
    args = env.args
    workdir = _project_workdir(args)
    workspace = args.workspace or str(workdir / "work")
    sessions_dir = args.sessions
    if sessions_dir is None:
        ws_abs = os.path.abspath(workspace)
        ws_tag = hashlib.sha256(ws_abs.encode("utf-8")).hexdigest()[:12]
        sessions_dir = str(Path.home() / ".sqwidix" / "local-sessions" / ws_tag)
    if args.model_key_file:
        return _project_error(env, "invalid_config", "--model-key-file применяется без --offline")
    try:
        res = init_local(
            config_path=args.config or str(workdir / DEFAULT_CONFIG_NAME), workspace=workspace, sessions=sessions_dir,
            model=args.model, model_url=args.model_url, jev_url=args.jev_url, force=args.force,
        )
    except LocalModeError as exc:
        env.err(f"ошибка локального режима: {exc}")
        return EXIT_USAGE
    if args.json:
        _emit(res.to_dict(), env.stdout)
    else:
        env.out(f"локальный профиль: {res.status} | config={res.config_path} | workspace={res.workspace} | sessions={res.sessions}")
    return EXIT_CONFLICT if res.status == "conflict" else EXIT_OK


def _cmd_init(env: _Env) -> int:
    args = env.args
    workdir = _project_workdir(args)
    if args.offline:
        return _init_offline(env)
    try:
        result = init_project(workdir, force=args.force, model=ModelConfig(
            base_url=args.model_url, model=args.model, key_file=args.model_key_file,
        ))
    except OSError as exc:
        env.err(f"ошибка инициализации: {exc}")
        if args.json:
            _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    if args.json:
        _emit(result.to_dict(), env.stdout)
        return EXIT_OK
    env.out(("создан конфиг: " if result.config_created else "конфиг уже есть: ") + str(result.config_path))
    env.out(f"рабочая папка: {result.workspace_root}")
    env.out(f"сессии: {result.sessions_dir}")
    env.out("проект уже инициализирован." if result.already_initialized else "проект инициализирован.")
    return EXIT_OK


def _cmd_status(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    base = Path(cfg.session.dir)
    try:
        if args.session_id:
            views = [session_state(base, args.session_id)]
        else:
            views = session_views(base)
    except SessionError as exc:
        env.err(f"ошибка сессии: {exc}")
        if args.json:
            _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    active = [v for v in views if v["active"]]
    shown = views if (args.all or args.session_id) else active
    if args.json:
        _emit({"type": "status", "session_dir": str(base), "total": len(views),
               "active_count": len(active), "active": [v["session_id"] for v in active],
               "sessions": shown}, env.stdout)
        return EXIT_OK
    if not shown:
        env.out(f"активных сессий нет (всего {len(views)}) в {base}")
        return EXIT_OK
    for view in shown:
        env.out(_session_state_line(view))
    if not args.all and not args.session_id:
        env.out(f"активных: {len(active)} из {len(views)}; завершённые и отменённые — с --all")
    return EXIT_OK


def _cmd_cancel(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    base = Path(cfg.session.dir)
    if args.last:
        if args.session_id is not None:
            return _project_error(env, "conflicting_target", "ошибка: с --last нельзя указывать id сессии")
        active = [v for v in session_views(base) if v["active"]]
        if not active:
            return _project_error(env, "no_active_sessions", "ошибка: нет активных сессий для отмены")
        args.session_id = active[-1]["session_id"]
    if not args.session_id:
        return _project_error(env, "missing_target", "ошибка: укажите сессию или --last")
    try:
        outcome = cancel_session(base, args.session_id, args.reason)
    except SessionError as exc:
        env.err(f"ошибка сессии: {exc}")
        if args.json:
            _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    payload = {"type": "cancel", **outcome.to_dict()}
    if args.json:
        _emit(payload, env.stdout)
        return EXIT_OK
    if outcome.cancelled:
        env.out(f"сессия {outcome.session_id} отменена (причина: {outcome.reason})")
    elif outcome.already_cancelled:
        env.out(f"сессия {outcome.session_id} уже была отменена")
    elif outcome.finished:
        env.out(f"сессия {outcome.session_id} уже завершена штатно: отменять нечего")
    return EXIT_OK


def _cmd_surfaces(args: argparse.Namespace, stdout) -> int:
    manifest = surface_manifest()
    if args.json:
        _emit(manifest, stdout)
    else:
        print(format_manifest(manifest), file=stdout)
    return EXIT_OK


def _rewrite_chat_phase(argv: list[str]) -> list[str]:
    """`chat --mode plan|build` -> `--phase` (совместимость; `main` больше не переписывает argv).

    С W045-04 `chat --mode` разбирается тем же `resolve_cli_flags`, что и `run`, и печатает
    предупреждение об устаревании; функция оставлена для внешних вызовов.
    """
    if not argv or argv[0] != "chat":
        return argv
    out: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--mode" and index + 1 < len(argv) and argv[index + 1].lower() in MODE_PHASE_ALIASES:
            out.extend(("--phase", MODE_PHASE_ALIASES[argv[index + 1].lower()]))
            index += 2
            continue
        if token.startswith("--mode=") and token.split("=", 1)[1].lower() in MODE_PHASE_ALIASES:
            out.extend(("--phase", MODE_PHASE_ALIASES[token.split("=", 1)[1].lower()]))
            index += 1
            continue
        out.append(token)
        index += 1
    return out


_PROJECT_COMMANDS: frozenset[str] = frozenset({"init", "status", "review", "cancel"})
_CORE_HANDLERS: dict[str, Callable[[_Env], int]] = {
    "run": _cmd_run,
    "chat": _cmd_chat,
    "sessions": _cmd_sessions,
    "plan": _cmd_plan,
    "doctor": _cmd_doctor,
    "init": _cmd_init,
    "status": _cmd_status,
    "cancel": _cmd_cancel,
}


def main(
    argv: Sequence[str] | None = None,
    deps: Deps | None = None,
    *,
    client: SwarmdeckClient | None = None,
    runner: Callable[..., Any] = subprocess.run,
    key_resolver: Callable[[str], Any] | None = None,
    known_hosts_lines: Sequence[str] | None = None,
    input_fn: Callable[[str], str] = input,
    stdin=None,
    stdout=None,
    stderr=None,
    environ: dict[str, str] | None = None,
    owner_factory: Callable[[Config], object] | None = None,
) -> int:
    if argv is None and Path(sys.argv[0]).stem == "harness":
        warnings.warn("The 'harness' command is deprecated; use 'sqwidix' instead", DeprecationWarning)
    parser = _build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)

    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr

    if "--dump-default-config" in argv:
        from . import config_dump
        rest = [item for item in argv if item != "--dump-default-config"]
        fmt = "toml"
        if "--json" in rest:
            fmt = "json"
        if "--format" in rest:
            index = rest.index("--format")
            fmt = rest[index + 1] if index + 1 < len(rest) else ""
        if fmt not in ("toml", "json"):
            print("ошибка: --dump-default-config принимает --format toml|json", file=stderr)
            return EXIT_USAGE
        stdout.write(config_dump.dump_json(Config()) if fmt == "json" else config_dump.dump_toml(Config()))
        stdout.flush()
        return EXIT_OK

    plugins = getattr(parser, "_cli_plugins", {})
    if argv and argv[0] in REMOTE_COMMANDS and argv[0] not in plugins:
        msg = (
            f"ошибка: команда {argv[0]!r} требует пакета sqwidix-remote. "
            "Установите: pip install 'sqwidix[remote]' (или sqwidix-remote)."
        )
        print(msg, file=stderr)
        if "--json" in argv:
            _emit({"type": "error", "code": "remote_plugin_unavailable", "message": msg, "exit_code": EXIT_UNAVAILABLE}, stdout)
        return EXIT_UNAVAILABLE

    if argv and (plugin := plugins.get(argv[0])) is not None:
        if plugin.raw_dispatch is not None:
            raw_rc = plugin.raw_dispatch(argv, stdin=stdin, stdout=stdout)
            if raw_rc is not None:
                return raw_rc
        if plugin.preprocess_argv is not None:
            argv = plugin.preprocess_argv(argv)

    args = parser.parse_args(argv)
    if (args.cmd in ("run", "chat") and getattr(args, "mode", None) is not None
            and getattr(args, "approval", None) is None and getattr(args, "phase", None) is None):
        # W045-04: --mode остаётся алиасом; одно предупреждение на запуск (конфликт — ошибка в обработчике).
        print(MODE_DEPRECATION_WARNING, file=stderr)

    if args.cmd == "surfaces":
        try:
            return _cmd_surfaces(args, stdout)
        except KeyboardInterrupt:
            print("прервано", file=stderr)
            return EXIT_INTERRUPTED
        except BrokenPipeError:
            return EXIT_OK

    if owner_factory is None:
        def owner_factory(config: Config):
            return open_owner_client(config, environ=environ)

    def make_env(cfg: Config) -> _Env:
        return _Env(cfg, args, deps, client, runner, key_resolver, known_hosts_lines,
                    input_fn, stdin, stdout, stderr, environ, owner_factory, parser)

    plugin = plugins.get(args.cmd)
    if plugin is not None:
        cfg = None
        if plugin.needs_config:
            try:
                cfg = _resolve_cli_config(args)
            except (ConfigError, OSError) as exc:
                print(f"ошибка конфигурации: {exc}", file=stderr)
                if plugin.json_config_error and getattr(args, "json", False):
                    _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, stdout)
                return EXIT_USAGE
            if getattr(args, "cycle_profile", None):
                cfg = dataclasses.replace(cfg, cycle=dataclasses.replace(cfg.cycle, profile=args.cycle_profile))
        ctx = CliContext(
            args=args, cfg=cfg, deps=deps, client=client, runner=runner,
            key_resolver=key_resolver, known_hosts_lines=known_hosts_lines,
            input_fn=input_fn, stdin=stdin, stdout=stdout, stderr=stderr,
            environ=environ, owner_factory=owner_factory, parser=parser,
            emit=_emit, make_env=make_env, resolve_config=_resolve_cli_config,
            project_workdir=_project_workdir, default_deps=_default_deps,
            trusted_command_hashes=_trusted_command_hashes, cmd_run=_cmd_run,
            is_uuid=_is_uuid, owner_error_types=_owner_error_types, newest_local=_newest_local,
        )
        try:
            if args.cmd == "acp":
                with take_over_stdout(protocol_stream=stdout, redirect_to=stderr) as proto_out:
                    ctx = dataclasses.replace(ctx, stdout=proto_out)
                    return plugin.handler(args, ctx)
            return plugin.handler(args, ctx)
        except KeyboardInterrupt:
            print("прервано", file=stderr)
            return EXIT_INTERRUPTED
        except BrokenPipeError:
            return EXIT_OK
        except (OSError, SessionError, ValueError) as exc:
            if args.cmd in _PROJECT_COMMANDS:
                return _project_error(make_env(cfg if cfg is not None else Config()), str(exc), f"ошибка: {exc}", classify(exc)[0])
            raise

    try:
        cfg = _resolve_cli_config(args)
    except (ConfigError, OSError) as exc:
        if args.cmd == "init":
            cfg = Config()
        else:
            print(f"ошибка конфигурации: {exc}", file=stderr)
            if args.cmd in {"run", *_PROJECT_COMMANDS} and args.json:
                _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, stdout)
            if args.cmd == "run" and getattr(args, "output_format", None) == "json":
                _emit({"session_id": "", "response": "",
                       "stats": {"steps": 0, "usd": 0.0, "tokens_in": 0, "tokens_out": 0, "duration_s": 0.0},
                       "error": {"type": "invalid_config", "message": str(exc), "code": EXIT_USAGE},
                       "warnings": []}, stdout)
            return EXIT_USAGE

    if getattr(args, "cycle_profile", None):
        cfg = dataclasses.replace(cfg, cycle=dataclasses.replace(cfg.cycle, profile=args.cycle_profile))

    env = make_env(cfg)
    handler = _CORE_HANDLERS.get(args.cmd)
    if handler is None:
        return EXIT_USAGE
    handler = globals().get(handler.__name__, handler)
    try:
        return handler(env)
    except KeyboardInterrupt:
        env.err("прервано")
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        return EXIT_OK
    except (OSError, SessionError, ValueError) as exc:
        if args.cmd in _PROJECT_COMMANDS:
            return _project_error(env, str(exc), f"ошибка: {exc}", classify(exc)[0])
        raise


if __name__ == "__main__":
    raise SystemExit(main())
