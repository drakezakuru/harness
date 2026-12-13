"""CLI: `harness` with subcommands:
- `harness init [--workdir DIR] [--force] [--json]` — создать структуру harness-проекта
- `harness run [PROMPT|-] [--workdir DIR] [--resume SESSION] [--json] [-o FILE] [--offline] [--intake careful|ultra] [--detach] [--command-id UUID]`
- `harness status [SESSION] [--workdir DIR] [--all] [--json]` — активные сессии проекта
- `harness review [SESSION] [--workdir DIR] [-o FILE] [--json]` — открыть отчёт сессии (Markdown)
- `harness cancel [SESSION] [--workdir DIR] [--reason TEXT] [--last] [--json]` — отменить локальную сессию
- `sqwidix recipe validate|render|run|deeplink FILE` — локальные декларативные рецепты
- `sqwidix plugins list|inspect|enable|disable` — локальные данные и правила проекта; hooks только для просмотра
- `sqwidix plugins search|install` — явный запрос к индексу или установка локального архива по SHA-256
- `harness chat` (REPL; server REPL when `[owner]`+`[server]` are configured, local offline REPL otherwise)
- `harness sync preview|upload|download|diff|apply|rollback`
- `harness sessions list|show|export|card|resume|fork|rewind|restore|archive|unarchive|status|events|steer|pause|unpause|cancel`
- `harness server status|worker|check|clean`
- `harness handoff SESSION [--config FILE] [--json]`
- `harness plan ingest [--root DIR]... [--out FILE] [--json]` (plan docs -> deduplicated backlog tasks)
- `harness parity list|run ACTION` (typed owner actions: chat, tasks, approvals, servers, models, keys, finance)
- `harness doctor [--json] [--summary] [--test-generation]`
- `harness surfaces [--json]` (harness-first: CLI/TUI primary, thin optional web, private panel outside OSS)

Modes. With `[server]` and `[owner]` every command talks to the real owner API (cookie+CSRF, the password only from
`SQWIDIX_OWNER_PASSWORD`, legacy `HARNESS_OWNER_PASSWORD`, or a 0600 file). `--offline` (or no `[server]`) is the separate local test mode. A `[server]` profile
without `[owner]` never falls back to a local model.

stdout carries only the final message or, with `--json`, JSONL events (codex-compatible: thread.started, turn.started,
item.started/updated/completed, turn.completed, turn.failed, error); diagnostics go to stderr.

Exit codes (see `harness.client_session.EXIT_CODES`): 0 success, 1 partial/failed task or check, 2 usage/configuration,
3 conflict (stale revision, local diff conflicts, expired cursor), 4 unavailable (network, server dependency, unsupported
by the server), 5 auth (401/403), 6 unknown (effect of a mutation not established), 130 interrupted (Ctrl-C).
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
import json
import os
import re
import shlex
import stat
import subprocess
import uuid
import warnings
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import plan_ingest
from ._env import getenv
from .observability import ProgressPhase, format_progress, render_progress_line
from .client_session import (
    EXIT_CONFLICT,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_UNAVAILABLE,
    EXIT_UNKNOWN,
    EXIT_USAGE,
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
from .intake import IntakeError, IntakeMode, conduct, is_approve
from .jev import HttpJevBridge
from .local_mode import (
    DEFAULT_CONFIG_NAME,
    LocalModeError,
    init_local,
)
from .loop import Deps, resume_task, run_task
from .model import FallbackModel, HttpModel
from .modes import MODE_PHASE_ALIASES, PHASE_BUILD, PHASE_PLAN, split_cli_mode
from .notify import TelegramNotifier
from .observability import agent_events
from .handoff import HandoffBusy, HandoffError, load_handoff
from .owner_client import OwnerClientError, UnsupportedOwnerOperation
from .atomic_write import atomic_write_text
from .profile import ProfileError
from .project import cancel_session, init_project, read_cancel_marker, resolve_config, session_state, session_views
from .safety import APPROVAL_MODES, SELECTABLE_CHAT_MODES, redact
from .saved_approvals import CONFIRM_PROMPT, owner_answer
from .secret_paths import is_secret_path, is_vcs_or_config_path
from .self_install import (
    MODE_SELF_INSTALL,
    InstallTarget,
    SelfInstaller,
    SelfInstallError,
    default_manifest,
)
from .session import SESSION_ID, Session, SessionError, new_session_id
from .summary_cards import CARD_VERSION, MAX_CARD_BYTES, SUMMARY_CARD_FILENAME, render_html
from .surfaces import format_manifest, surface_manifest
from .sync_preview import PreviewError, offline_upload_preview
from .sync_transport import (
    KeyResolver,
    Runner,
    TransportError,
    apply_local_diff,
    compute_local_diff,
    download_run_result,
    download_staging,
    dry_run_preview,
    rollback_local_diff,
    upload_staging,
)
from .tools import workspace_capabilities
from .tui import (
    DoctorCheck,
    LocalOfflineSwarmdeckClient,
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
from ._cycle_entry import run_artifact_command
from .cli_parser import _build_parser as _build_parser


def _local_model(
    cfg: Config,
    *,
    wait_window_s: float = 0.0,
    retry_delay_s: float = 1.0,
    on_wait: Callable[[int, float, str], None] | None = None,
) -> HttpModel | FallbackModel:
    kw: dict[str, Any] = {"retry_max": cfg.model.retry_max, "retry_base_s": cfg.model.retry_base_s}
    if wait_window_s > 0.0 or on_wait is not None or retry_delay_s != 1.0:
        kw.update({"wait_window_s": wait_window_s, "retry_delay_s": retry_delay_s, "on_wait": on_wait})
    if cfg.fallback_model is not None:
        return FallbackModel(cfg.model, cfg.fallback_model, **kw)
    return HttpModel(cfg.model, **kw)


def _default_deps(cfg: Config, *, network_mode: str = "denied", ask_network=None,
                  trusted_commands: dict[str, str] | None = None, mcp_file: str | None = None) -> Deps:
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

    # S135-07: plan -> architect, act -> editor; absent route falls back to main.
    route_factory = None
    if cfg.architect_model is not None or cfg.editor_model is not None:
        def route_factory(route_cfg: ModelConfig) -> tuple[HttpModel, ModelConfig]:
            return HttpModel(route_cfg, retry_max=route_cfg.retry_max, retry_base_s=route_cfg.retry_base_s), route_cfg

    # S134-04: the agent may switch its session route to a saved profile; the
    # switch probes the backend and is applied only after a successful probe.
    from .llm_profiles import switch_profile

    def llm_switch(name: str):
        return switch_profile(cfg, name)

    return Deps(
        model=_local_model(cfg),
        bridge=HttpJevBridge(cfg.jev.url, timeout=cfg.jev.timeout),
        notifier=TelegramNotifier(cfg.notify.key_file) if cfg.notify else None,
        web=capabilities.web,
        project_memory=capabilities.project_memory,
        skills_index=capabilities.skills_index,
        project_commands=capabilities.project_commands,
        mcp_call=mcp_call,
        mini_model=HttpModel(cfg.mini_model) if cfg.mini_model is not None else None,
        route_model_factory=route_factory,
        llm_switch=llm_switch,
        approval_mode="careful",
    )


def _resolve_ssh_inputs(
    args: argparse.Namespace,
    *,
    key_resolver: KeyResolver | None,
    known_hosts_lines: Sequence[str] | None,
    environ: Mapping[str, str] | None = None,
) -> tuple[KeyResolver, Sequence[str]]:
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


def _emit(obj: object, stdout=None) -> None:
    out = stdout or sys.stdout
    out.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    out.flush()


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
        except TransportError:
            return None, None

    def fail(self, exc: BaseException, *, json_mode: bool = False) -> int:
        code, name = classify(exc)
        self.err(f"ошибка: {describe(exc)}")
        if json_mode:
            frame = {"type": "error", "message": describe(exc), "code": name, "exit_code": code}
            if isinstance(exc, OwnerClientError):
                frame.update(status=exc.status, code=exc.code, outcome_unknown=exc.outcome_unknown,
                             login_required=exc.login_required)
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

    return _default_deps(env.cfg, network_mode=getattr(env.args, "network", "denied"), ask_network=ask_network,
                         trusted_commands=_trusted_command_hashes(getattr(env.args, "trusted_command", ())),
                         mcp_file=getattr(env.args, "trusted_mcp_file", None))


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
    """S133-03/A1-Z2: `once`/`always`/`reject` для владельца.

    `o`/`y` — один раз (прежний bool-confirm), `a` — сохранить always для
    конкретного ресурса действия, `r` — отклонить все ожидающие подтверждения
    сессии, `n`/пусто — отказ только текущему действию. Без TTY не спрашивает.
    """
    def confirm(action: str, reason: str) -> bool | str:
        if not getattr(env.stdin, "isatty", lambda: False)():
            return False
        env.err(redact(f"Подтвердите действие: {action} ({reason})"))
        try:
            return owner_answer(env.input_fn(CONFIRM_PROMPT))
        except (EOFError, OSError):
            return False

    return confirm


def _check_plugin_destination(root: Path, scope: str, kind: str, name: str) -> None:
    from .plugin_discovery import discover_plugins
    from .plugins import PLUGIN_ID_RE, PluginError
    from .safety import contains_secret
    from .skills_marketplace import default_cache_root

    if not PLUGIN_ID_RE.fullmatch(name) or contains_secret(name) or is_secret_path(name):
        raise PluginError("extension_name_invalid", "extension_name_invalid")
    if name.startswith("builtin."):
        raise PluginError("plugin_protected", "plugin_protected")
    skill = kind == "skill"
    if scope == "project":
        base = root / ".harness" / ("skills" if skill else "plugins")
    else:
        base = default_cache_root() if skill else Path.home() / ".config/sqwidix/plugins"
    target = base / name
    index = base / ("skills-index.json" if skill else "plugins-index.json")
    for path in (target, index, root / ".harness/plugin-consents.json"):
        if (not path.is_absolute() or path.resolve() != path or is_secret_path(str(path))
                or not str(path).isprintable() or contains_secret(str(path))):
            raise PluginError("plugin_path_invalid", "plugin_path_invalid")
    for entry in discover_plugins(root).entries:
        if entry.manifest.id == name and (entry.source != scope or Path(entry.path).parent != target):
            raise PluginError("plugin_duplicate_id", "plugin_duplicate_id")


def _plugin_market(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    """P3/P4 own parsing, consent, integrity checks and transactional publishing."""
    from . import extension_index
    from .atomic_write import safe_open_read_bytes
    from .plugin_capabilities import parse_consent
    from .plugin_package import (
        MAX_PACKAGE_BYTES,
        install_plugin_package,
        parse_plugin_package,
    )
    from .plugins import PLUGIN_ID_RE, PluginError
    from .plugins_store import workspace_root
    from .safety import contains_secret
    from .skills_marketplace import DEFAULT_REGISTRY_URL, require_sha256

    def index():
        # Only this explicit command can contact the registry. Never derive it from project files.
        url = args.registry if args.registry is not None else DEFAULT_REGISTRY_URL
        if (not url.startswith("https://") or "?" in url or "#" in url or contains_secret(url)):
            raise PluginError("index_url_invalid", "index_url_invalid")
        return extension_index.fetch_extension_index(url)

    if args.plugins_cmd == "search":
        if not 1 <= args.limit <= 100:
            raise PluginError("index_limit_invalid", "index_limit_invalid")
        matches = index().search(args.query, kind=args.kind, limit=args.limit)
        # Description/tags are searchable but not copied from the wire to terminal diagnostics.
        return {"plugins": [
            {"name": item.name, "kind": item.kind, "version": item.version, "engines": item.engines,
             "sha256": require_sha256(item) if item.sha256 is not None else None}
            for item in matches if PLUGIN_ID_RE.fullmatch(item.name) and not contains_secret(item.name)
            and item.engines.isprintable() and not item.name.startswith("builtin.")
        ]}
    root = workspace_root(root, trusted=True)
    consent = parse_consent(args.consent)
    local = args.name.lower().endswith(extension_index.PACKAGE_SUFFIXES) or "/" in args.name
    if local:
        path = root / args.name
        if (args.registry is not None or args.kind not in (None, "plugin") or not path.is_relative_to(root)
                or ".." in path.parts or "\\" in args.name or is_secret_path(str(path))
                or is_vcs_or_config_path(str(path.relative_to(root))) or path.resolve() != path):
            raise PluginError("plugin_path_invalid", "plugin_path_invalid")
        if not args.sha256:
            raise PluginError("plugin_sha256_required", "plugin_sha256_required")
        data = safe_open_read_bytes(root, path.relative_to(root), max_bytes=MAX_PACKAGE_BYTES)[0]
        package = parse_plugin_package(data, expected_sha256=args.sha256)
        _check_plugin_destination(root, args.scope, "plugin", package.id)
        installed = install_plugin_package(data, expected_sha256=args.sha256, workspace=root,
                                           scope=args.scope, consent=consent)
        return {"name": installed.id, "kind": "plugin", "scope": installed.scope, "version": installed.version,
                "sha256": installed.sha256, "path": str(installed.plugin_dir),
                "capabilities": list(installed.capabilities)}

    if not PLUGIN_ID_RE.fullmatch(args.name) or contains_secret(args.name):
        raise PluginError("extension_name_invalid", "extension_name_invalid")
    catalog = index()
    entry = catalog.select(args.name, kind=args.kind)
    require_sha256(entry)  # An explicit pin may tighten, never replace, required index integrity.
    _check_plugin_destination(root, args.scope, entry.kind, entry.name)
    result = extension_index.install_extension_entry(
        entry, registry_url=catalog.registry_url, workspace=root, scope=args.scope, consent=consent,
        expected_sha256=args.sha256,
    )
    return {"name": result.name, "kind": result.kind, "scope": result.scope, "version": result.version,
            "sha256": result.sha256, "path": str(result.path),
            "capabilities": list(result.package.capabilities) if result.package else []}


def _cmd_plugins(env: _Env) -> int:
    """S138-02: local metadata and state do not require a provider or project config."""
    from .extension_index import ExtensionIndexError
    from .plugin_capabilities import CAPABILITIES, CapabilityError
    from .plugin_discovery import discover_plugins
    from .plugins import PluginError
    from .plugins_store import set_enabled
    from .skills_marketplace import MarketplaceError

    args = env.args
    cmd = args.plugins_cmd
    try:
        root = _project_workdir(args)
        if cmd in {"search", "install"}:
            result = _plugin_market(args, root)
            if args.json:
                _emit(result, env.stdout)
            elif cmd == "search":
                for match in result["plugins"]:
                    env.out(f"{match['name']}\t{match['kind']}\t{match['version'] or '-'}\t{match['engines'] or '*'}")
            else:
                env.out(f"Установлено: {result['name']} ({result['kind']}, {result['scope']}) → {result['path']}")
            return EXIT_OK
        if cmd in {"enable", "disable"}:
            on = cmd == "enable"
            set_enabled(root, args.name, enable=on)
            if args.json:
                _emit({"ok": True, "pattern": args.name, "enabled": on}, env.stdout)
            else:
                env.out(("Включено: " if on else "Отключено: ") + args.name)
            return EXIT_OK
        profile = Path(args.trusted_mcp_file) if args.trusted_mcp_file else None
        catalog = discover_plugins(root, trusted_mcp_file=profile)
        if cmd == "inspect":
            item = catalog.inspect(args.name)
            if args.json:
                _emit(item, env.stdout)
            else:
                env.out(json.dumps(item, ensure_ascii=False, indent=2))
        else:
            items = [item.view(catalog.patterns) for item in catalog.entries]
            if args.json:
                _emit({"plugins": items}, env.stdout)
            else:
                env.out("id\ttype\tenabled\tversion\tengines\tsha256\tpath\tsource")
                for item in items:
                    env.out("\t".join(str(value) for value in item.values()))
        return EXIT_OK
    except BrokenPipeError:
        raise
    except Exception as exc:  # noqa: BLE001 - transport exceptions have no common safe public base
        # Transport errors may include private headers, URLs or arbitrary payloads.
        # Only local machine codes and the four known capability names are public.
        code = "extension_error" if cmd in {"search", "install"} else "plugin_discovery_error"
        if (isinstance(exc, (PluginError, ExtensionIndexError, MarketplaceError))
                and isinstance(exc.code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", exc.code)):
            code = exc.code
        cause = exc if isinstance(exc, CapabilityError) else exc.__cause__
        missing = [c for c in CAPABILITIES if isinstance(cause, CapabilityError) and c in cause.missing]
        if args.json:
            _emit({"ok": False, "error": code, **({"missing": missing} if missing else {})}, env.stdout)
        else:
            env.err(f"Ошибка расширений: {code}" + (": " + ", ".join(missing) if missing else ""))
        return EXIT_USAGE


def _cmd_recipe(env: _Env) -> int:
    """S134-09: data-only subcommands are independent of config and provider setup."""
    from copy import copy

    from . import recipes
    from .plugin_discovery import discover_plugins
    from .plugins import PluginError, PluginRegistry
    from .recipe_yaml import RecipeYamlError
    from .trust import TrustStore

    args = env.args
    cmd = args.recipe_cmd
    root = _project_workdir(args).absolute()
    try:
        params = recipes.parse_params(getattr(args, "param", ()))
        if cmd == "deeplink":
            env.out(recipes.make_deeplink(root, args.file, params))
            return EXIT_OK
        if cmd in ("validate", "render") and not args.workdir and Path(args.file).is_absolute():
            # An explicit standalone file may be inspected, not run or shared.
            if is_secret_path(args.file) or is_vcs_or_config_path(args.file):
                raise recipes.RecipeError("recipe_path_rejected")
            root = Path(args.file).parent
        recipe = recipes.load_recipe(root, args.file)
        if cmd == "validate":
            if args.json:
                _emit({"ok": True, "version": recipe.version, "parameters": len(recipe.parameters),
                       "extensions": len(recipe.extensions), "deeplink": recipe.deeplink}, env.stdout)
            else:
                env.out("Рецепт корректен")
            return EXIT_OK
        if cmd == "render":
            text = recipes.render(recipe, params)
            env.stdout.write(text if text.endswith("\n") else text + "\n")
            env.stdout.flush()
            return EXIT_OK

        if not TrustStore().is_trusted((root / args.file).parent):
            raise recipes.RecipeError("recipe_permission_required")
        # An editable project file must not authorize its own executable check.
        if recipe.retry.success_check and (
            not args.config or Path(args.config).is_symlink()
            or Path(args.config).resolve().is_relative_to(Path(env.cfg.workspace.root).resolve())
            or Path(args.config).resolve().is_relative_to(root.resolve())
        ):
            raise recipes.RecipeError("recipe_check_rejected")

        def extensions() -> tuple[PluginRegistry, tuple[str, ...]]:
            registered = getattr(env.deps, "plugins", None)
            workspace = Path(env.cfg.workspace.root)
            if not recipe.extensions or not workspace.is_dir():
                return registered or PluginRegistry.builtin(), ()
            if not TrustStore().is_trusted(workspace):
                raise recipes.RecipeError("recipe_permission_required")
            try:
                return discover_plugins(workspace).recipe_registry(registered)
            except PluginError as exc:
                raise recipes.RecipeError(exc.code) from None

        def attempt(prompt: str, cfg: Config) -> int:
            if prompt == "-":  # 'run -' is special: never read stdin on behalf of a file.
                raise recipes.RecipeError("recipe_parameter_invalid")
            # Rules may have changed since a previous attempt. Recheck before the runner.
            if recipe.extensions:
                recipes.validate_extensions(recipe, *extensions())
            child = copy(env)
            child.cfg = cfg
            child.args = env.parser.parse_args(["run", "--offline", "--ephemeral"])
            # The rendered text is never reparsed as CLI switches.
            child.args.prompt = prompt
            child.args.mode = recipe.settings.permission_mode
            return _cmd_run(child)

        registry, patterns = extensions()
        return recipes.run_recipe(
            recipe, params, env.cfg, registry=registry, patterns=patterns, runner=attempt,
            emit=lambda event: _emit(event, env.stderr),
            max_steps=args.max_steps, max_seconds=args.max_seconds,
        )
    except (recipes.RecipeError, RecipeYamlError) as exc:
        if args.json:
            error = {"ok": False, "error": exc.code}
            if isinstance(exc, RecipeYamlError):
                error["line"] = exc.line
            _emit(error, env.stdout)
        else:
            env.err(f"Ошибка рецепта: {exc}")
        return EXIT_USAGE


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
    return _cmd_run_impl(env)


def _cmd_run_single_json(env: _Env) -> int:
    """Run once, collect the internal JSONL stream, print one final object to stdout.

    Diagnostics stay on stderr. The exit code is the real run code, so scripts
    can use both the object and the process status.
    """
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

    # The inner run keeps its codex-compatible JSONL machinery, but its events
    # land in the buffer instead of the caller's stdout.
    args.json = True
    args.output_format = "jsonl"
    env.stdout = buffer
    env.stderr = _TeeStderr()
    started = time.monotonic()
    try:
        code = _cmd_run_impl(env)
    finally:
        env.stdout = real_stdout
        env.stderr = real_stderr
        args.json = False
        args.output_format = "json"
    elapsed = round(max(0.0, time.monotonic() - started), 3)
    stderr_tail = next((line.strip() for line in reversed(stderr_lines) if line.strip()), "")

    def _human(message: str) -> str:
        # Machine codes carry no spaces; prefer the last diagnostic line.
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
    warnings: list[str] = []
    stats: dict[str, Any] = {"steps": 0, "usd": 0.0, "tokens_in": 0, "tokens_out": 0, "duration_s": elapsed}
    error: dict[str, Any] | None = None
    for frame in frames:
        kind = frame.get("type")
        if kind == "thread.started":
            session_id = str(frame.get("thread_id") or session_id)
        elif kind == "item.completed":
            item = frame.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text") is not None:
                response = str(item.get("text") or "")
            warnings.extend(str(value) for value in item.get("assumptions") or [] if str(value))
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
            message = str((frame.get("error") or {}).get("message") or "")
            error = {"type": str(frame.get("stop_reason") or "turn_failed"), "message": _human(message),
                     "code": int(frame.get("exit_code") if frame.get("exit_code") is not None else code)}
        elif kind == "error":
            error = {"type": str(frame.get("code") or frame.get("message") or "error"),
                     "message": _human(str(frame.get("message") or "")),
                     "code": int(frame.get("exit_code") if frame.get("exit_code") is not None else code)}
    if error is None and code != 0:
        error = {"type": _error_type_for_exit(code), "message": stderr_tail, "code": code}

    payload = {
        "session_id": session_id,
        "response": response,
        "stats": stats,
        "error": error,
        "warnings": warnings,
    }
    _emit(payload, real_stdout)
    return code


def _error_type_for_exit(code: int) -> str:
    return {EXIT_USAGE: "usage", EXIT_PARTIAL: "partial", EXIT_CONFLICT: "conflict",
            EXIT_UNAVAILABLE: "unavailable", EXIT_UNKNOWN: "unknown", EXIT_INTERRUPTED: "interrupted"}.get(
                code, "error")


def _stats_diff(usage: dict[str, Any], stats: dict[str, Any]) -> None:
    """S136-04: дифф рабочей папки из usage-кадра — в итоговый объект `--output-format json`."""
    if usage.get("diff_status"):
        stats["diff_status"] = str(usage["diff_status"])
        if usage.get("diff_artifact"):
            stats["diff_artifact"] = str(usage["diff_artifact"])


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
    # explicit offline/local mode
    unsafe_auto = bool(getattr(args, "unsafe_auto", False))
    explicit_mode = getattr(args, "mode", None)
    try:
        phase, mode_approval = split_cli_mode(explicit_mode, approval_modes=APPROVAL_MODES)
    except ValueError as exc:
        return _project_error(env, "invalid_mode", f"ошибка: {exc}")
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
    # S137-31: автономные режимы (goal/auto/spawn) допускаются только в доверенной папке.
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
        payload = format_progress(
            ProgressPhase.WAITING_MODEL,
            label=label,
            detail=detail,
            reason=reason,
        )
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
            return _project_error(env, "invalid_session", f"недопустимое имя сессии: {sid!r}")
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
    if intake_mode != "off":
        try:
            prompt = _cli_intake(env, prompt, intake_mode, sid)
        except (IntakeError, EOFError) as exc:
            env.err(f"intake прерван: {exc}")
            return EXIT_USAGE
    elif auto_mode and not args.resume:
        from .atomic_write import atomic_write_text
        from .intake import assess_prompt_completeness

        explicit_project = bool(getattr(args, "workdir", None) or getattr(args, "config", None))
        complete, questions = assess_prompt_completeness(
            prompt, project=str(cfg.workspace.root), explicit_project=explicit_project,
        )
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
                if not line:
                    answers[q.id] = q.default
                    if not is_tty:
                        defaults_used = True
                else:
                    answers[q.id] = line
            if defaults_used:
                env.err("предупреждение: non-TTY stdin пуст/EOF, использованы значения по умолчанию для контракта задачи")
        acceptance = answers.get("acceptance") or "выполнить задачу и подтвердить проверками"
        constraints = answers.get("constraints") or "без лишних зависимостей, секретов и обхода проверок"
        contract = {
            "project": answers.get("project") or str(cfg.workspace.root),
            "prompt": prompt,
            "acceptance": acceptance,
            "dod": acceptance,
            "constraints": constraints,
            "questions_asked": 0 if non_interactive else len(questions),
            "defaults_used": defaults_used,
        }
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

    def resume_command(mode_override: str | None = None) -> str:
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
        # S135-06: a plan pause continues explicitly in build, not in the same phase.
        mode_value = mode_override or getattr(args, "mode", None)
        if mode_value:
            command.extend(("--mode", str(mode_value)))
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
    except HandoffBusy as exc:
        detail = f"сессия {sid} уже выполняется другим запуском; дождитесь его завершения или отмены ({exc})"
        return _project_error(env, "session_busy", detail, EXIT_PARTIAL)
    except SessionError as exc:
        env.err(f"ошибка сессии: {exc}")
        if json_mode:
            _emit({"type": "turn.failed", "error": {"message": str(exc)}, "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    except KeyboardInterrupt:
        cancel_payload = format_progress(
            ProgressPhase.CANCELLED,
            label="выполнение прервано пользователем",
            reason="interrupted",
            session_id=sid,
            next_action=resume_command(),
        )
        env.err(render_progress_line(cancel_payload))
        if json_mode:
            sink.event(cancel_payload)
            _emit({"type": "turn.failed", "error": {"message": "interrupted"}, "exit_code": EXIT_INTERRUPTED}, env.stdout)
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
    # S136-04: дифф рабочей папки (если собран при остановке) — в машинный итог запуска.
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
    resume = (resume_command("build" if report.stop_reason == "waiting_plan" else None)
              if report.partial or report.exit_code != 0 else "")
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
    # `phase` is reserved by ProgressPhase; the session mode uses its own key.
    terminal_payload["session_phase"] = report.phase
    if report.pause_reason:
        terminal_payload["pause_reason"] = report.pause_reason
    if json_mode:
        sink.event(terminal_payload)
        item_payload: dict[str, Any] = {
            "id": "final", "type": "agent_message", "text": report.summary,
            "stop_reason": report.stop_reason, "partial": report.partial,
            "exit_code": report.exit_code, "simulated": bool(args.offline),
            "phase": report.phase,
        }
        if report.pause_reason:
            item_payload["pause_reason"] = report.pause_reason
        # S133-15: JEV off is an owner decision; the final item states it explicitly.
        if getattr(report, "jev_off", False):
            item_payload["warnings"] = [
                "JEV выключен (решение владельца): опасные действия без второго мнения"
            ]
        if resume:
            item_payload["resume_command"] = resume
        if non_interactive or report.assumptions:
            item_payload["assumptions"] = list(report.assumptions)
        sink.event({"type": "item.completed", "item": item_payload})
        if report.exit_code == 0:
            sink.event({"type": "turn.completed", "usage": usage, "session": report.session, "simulated": bool(args.offline)})
        else:
            sink.event({"type": "turn.failed", "error": {"message": f"{report.stop_reason}: {report.summary}"},
                        "usage": usage, "stop_reason": report.stop_reason, "exit_code": report.exit_code,
                        "simulated": bool(args.offline)})
        return report.exit_code
    resume_hint = f"\nпродолжить: {resume}" if resume else ""
    assumption_summary = "\nдопущения:\n" + "\n".join(f"- {item}" for item in report.assumptions) if report.assumptions else ""
    jev_hint = ("\nJEV выключен (решение владельца): опасные действия без второго мнения"
                if getattr(report, "jev_off", False) else "")
    diff_hint = f"\n{diff['note']}" if diff.get("note") else ""
    env.out(
        f"\n{render_progress_line(terminal_payload)}\n"
        f"итог: {report.summary}\nпричина={report.stop_reason}  exit={report.exit_code}  "
        f"{'пауза=' + report.pause_reason + '  ' if report.pause_reason else ''}"
        f"сессия: {report.session}  шагов: {report.steps}  потрачено: {report.usd:.4f} USD  "
        f"токены: in={report.tokens_in} out={report.tokens_out}"
        f"{'  [partial]' if report.partial else ''}{diff_hint}{assumption_summary}{jev_hint}{resume_hint}"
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
    except ConfigError as exc:
        return _project_error(env, "invalid_config", f"ошибка конфигурации: {exc}")
    except (OwnerClientError, UnsupportedOwnerOperation, ValueError) as exc:
        return env.fail(exc, json_mode=args.json)


def _cmd_chat(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    try:
        phase, mode_approval = split_cli_mode(args.mode, approval_modes=SELECTABLE_CHAT_MODES)
    except ValueError as exc:
        env.err(f"ошибка: {exc}")
        return EXIT_USAGE
    if getattr(args, "phase", None) in (PHASE_PLAN, PHASE_BUILD):
        phase = args.phase
    approval = mode_approval or "careful"
    if cfg.server is not None and not args.offline:
        if phase is not None:
            env.err("ошибка: --mode plan требует локального чата (--offline): фаза сессии живёт на этой машине")
            return EXIT_USAGE
        if cfg.owner is None:
            env.err("ошибка конфигурации: профиль [server] требует раздел [owner] (no local fallback); локальный чат — только с --offline")
            return EXIT_USAGE
        try:
            client = env.owner()
        except ConfigError as exc:
            env.err(f"ошибка конфигурации: {exc}")
            return EXIT_USAGE
        except (OwnerClientError, ValueError) as exc:
            return env.fail(exc)
        kr, kh = env.ssh()
        if args.session and not _is_uuid(args.session):
            env.err("ошибка: --session серверной задачи принимает UUID задачи")
            return EXIT_USAGE
        return run_server_repl(cfg, client, input_fn=env.input_fn, out_fn=env.out, approval_mode=approval,
                               key_resolver=kr, known_hosts_lines=kh, runner=env.runner, attach_task=args.session)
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
    return run_chat_repl(cfg, env.deps, client=env.client, input_fn=env.input_fn, out_fn=env.out,
                         approval_mode=approval, initial_session_id=args.session,
                         phase=phase,
                         blocking_turn=bool(getattr(args, "blocking_turn", False)),
                         queue_limit=int(queue_limit))


def _cmd_acp(env: _Env) -> int:
    """S134-07/S134-25: ACP over stdio; client secrets come from the environment, memory only."""
    from .acp import AcpServer
    from .acp_secrets import ClientSecretStore

    try:
        deps = _default_deps(env.cfg, network_mode=getattr(env.args, "network", "denied"),
                             ask_network=lambda *_: "deny",
                             trusted_commands=_trusted_command_hashes(getattr(env.args, "trusted_command", ())),
                             mcp_file=getattr(env.args, "trusted_mcp_file", None))
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    server = AcpServer(env.cfg, deps=deps, stdin=env.stdin, stdout=env.stdout,
                       secrets=ClientSecretStore.from_environ(env.environ),
                       approval_mode=getattr(env.args, "mode", "careful"))
    return server.serve()


def _apply_exit(applied, env: _Env, json_mode: bool, fail_on_conflict: bool) -> int:
    if json_mode:
        _emit({"type": "sync.apply", "staging_id": applied.staging_id, "status": applied.status, "applied": list(applied.applied),
               "conflict_copies": list(applied.conflict_copies), "skipped": list(applied.skipped),
               "conflicts": list(applied.conflicts), "rollback_id": applied.rollback_id, "errors": list(applied.errors)}, env.stdout)
    else:
        env.out(
            f"apply ({applied.staging_id}): применено={len(applied.applied)}, "
            f"сохранено конфликтных копий={len(applied.conflict_copies)}, "
            f"пропущено={len(applied.skipped)}"
        )
        for c in applied.conflict_copies:
            env.out(f"  конфликт сохранён рядом: {c}")
    if applied.status != "complete" or applied.errors:
        env.err(f"apply status={applied.status}; rollback_id={applied.rollback_id}")
        for error in applied.errors:
            env.err(error)
        return EXIT_PARTIAL
    if fail_on_conflict and (applied.conflicts or applied.conflict_copies):
        return EXIT_CONFLICT
    return EXIT_OK


def _cmd_sync(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    if cfg.server is None:
        env.err("ошибка синхронизации: в конфигурации отсутствует раздел [server]")
        return EXIT_USAGE
    owner_id = args.owner_id or cfg.server.owner_id
    staging_id = args.staging_id
    json_mode = getattr(args, "json", False)
    try:
        if args.sync_cmd == "preview":
            if args.live:
                kr, kh = env.require_ssh()
                res = dry_run_preview(cfg, owner_id=owner_id, staging_id=staging_id, key_resolver=kr,
                                      known_hosts_lines=kh, runner=env.runner)
                env.out(
                    f"live preview ({staging_id}): кандидатов={len(res.preview.files)}, "
                    f"добавлено={len(res.added)}, обновлено={len(res.updated)}, "
                    f"исключено={res.preview.excluded_count}\nназначение: {res.preview.destination}"
                )
                return EXIT_OK
            prev = offline_upload_preview(cfg, owner_id=owner_id, staging_id=staging_id)
            if json_mode:
                _emit({"type": "sync.preview", "staging_id": staging_id, "files": list(prev.files),
                       "excluded": prev.excluded_count, "destination": prev.destination}, env.stdout)
                return EXIT_OK
            env.out(f"offline preview ({staging_id}): файлов={len(prev.files)}, "
                    f"исключено={prev.excluded_count}\nназначение: {prev.destination}")
            for f in prev.files:
                env.out(f"  + {f}")
            return EXIT_OK

        if args.sync_cmd == "upload":
            kr, kh = env.require_ssh()
            if env.server_mode:
                from .upload_client import UploadError, run_upload

                try:
                    out = run_upload(cfg, env.owner(), owner_id=owner_id, staging_label=staging_id, key_resolver=kr,
                                     known_hosts_lines=kh, runner=env.runner)
                except UploadError as exc:
                    env.err(f"ошибка загрузки: {exc}")
                    return EXIT_USAGE
                if json_mode:
                    _emit({"type": "sync.upload", "state": out.state, "upload_id": out.upload_id,
                           "workspace_revision": out.workspace_revision, "manifest_sha256": out.manifest_sha256,
                           "verified_manifest_sha256": out.verified_manifest_sha256, "error_code": out.error_code,
                           "unknown_effect": out.unknown_effect, "source_changed": out.source_changed}, env.stdout)
                else:
                    env.out(f"upload: state={out.state} ревизия={out.workspace_revision} "
                            f"sha256={out.manifest_sha256[:16]} upload_id={out.upload_id}")
                if out.active:
                    return EXIT_OK
                if out.source_changed:
                    return EXIT_CONFLICT
                return EXIT_UNKNOWN if out.state == "unknown" else EXIT_PARTIAL
            rev = upload_staging(cfg, owner_id=owner_id, staging_id=staging_id, key_resolver=kr,
                                 known_hosts_lines=kh, runner=env.runner)
            env.out(f"upload готов: ревизия={rev.revision}  файлов={rev.files_count}  "
                    f"байт={rev.total_bytes}  sha256={rev.manifest_sha256[:16]}")
            return EXIT_OK

        if args.sync_cmd == "download":
            kr, kh = env.require_ssh()
            if env.server_mode:
                if not args.run:
                    env.err("ошибка: в серверном режиме скачивается результат прогона: harness sync download --run <run-uuid>")
                    return EXIT_USAGE
                if not _is_uuid(args.run):
                    env.err("ошибка: --run должен быть UUID прогона")
                    return EXIT_USAGE
                result = env.owner().run_result(args.run)
                dl = download_run_result(cfg, owner_id=owner_id, result=result, staging_id=staging_id,
                                         key_resolver=kr, known_hosts_lines=kh, runner=env.runner, reuse_existing=True)
                if json_mode:
                    _emit({"type": "sync.download", "staging_id": staging_id, "run_id": result.run_id,
                           "files": list(dl.download.files), "deleted": list(dl.deleted),
                           "result_digest": dl.result_digest}, env.stdout)
                else:
                    env.out(f"download готов ({staging_id}): файлов={len(dl.download.files)} удалений={len(dl.deleted)} "
                            f"в {dl.download.local_staging_dir}")
                return EXIT_OK
            dres = download_staging(cfg, owner_id=owner_id, staging_id=staging_id, key_resolver=kr,
                                    known_hosts_lines=kh, runner=env.runner)
            env.out(f"download готов ({dres.staging_id}): скачано файлов={len(dres.files)} в {dres.local_staging_dir}")
            return EXIT_OK

        if args.sync_cmd == "diff":
            diff = compute_local_diff(cfg, owner_id=owner_id, staging_id=staging_id)
            if json_mode:
                _emit({"type": "sync.diff", **diff.to_dict()}, env.stdout)
            else:
                env.out(f"diff ({staging_id}): новых={len(diff.added)}, изменено={len(diff.modified)}, "
                        f"конфликтов={len(diff.conflicts)}, без изменений={len(diff.unchanged)}")
                for entry in diff.entries:
                    if entry.status in {"added", "modified", "conflict"}:
                        env.out(f"[{entry.status.upper()}] {entry.path}")
                        if entry.unified_diff:
                            env.out(entry.unified_diff.rstrip())
            return EXIT_CONFLICT if args.fail_on_conflict and diff.conflicts else EXIT_OK

        if args.sync_cmd == "apply":
            applied = apply_local_diff(cfg, owner_id=owner_id, staging_id=staging_id,
                                       selected_files=args.files if args.files else None)
            return _apply_exit(applied, env, json_mode, args.fail_on_conflict)

        if args.sync_cmd == "rollback":
            rolled = rollback_local_diff(cfg, owner_id=owner_id, staging_id=staging_id, rollback_id=args.rollback_id)
            if json_mode:
                _emit({"type": "sync.rollback", "staging_id": staging_id, "status": rolled.status,
                       "applied": list(rolled.applied), "errors": list(rolled.errors)}, env.stdout)
            else:
                env.out(f"rollback ({staging_id}): статус={rolled.status}, восстановлено={len(rolled.applied)}")
            for error in rolled.errors:
                env.err(error)
            return EXIT_OK if rolled.status == "rolled_back" and not rolled.errors else EXIT_PARTIAL
    except (PreviewError, TransportError) as exc:
        env.err(f"ошибка синхронизации: {exc}")
        return EXIT_USAGE
    except (OwnerClientError, UnsupportedOwnerOperation) as exc:
        return env.fail(exc, json_mode=json_mode)
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    return EXIT_USAGE


def _server_task_view(task: dict) -> dict:
    ctx = task.get("harness_v1") or {}
    return {"task_id": task.get("task_id"), "state": task.get("state"), "role": task.get("role"),
            "revision": task.get("revision"), "result_outcome": task.get("result_outcome"),
            "goal_preview": task.get("goal_preview"), "updated_at": task.get("updated_at"),
            "parent_task_id": task.get("parent_task_id"), "workspace_revision": ctx.get("workspace_revision")}


def _harness_tasks(client, *, limit: int = 100) -> list[dict]:
    """Newest-first root harness tasks of the owner (the CLI's server-side 'sessions')."""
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
        if cmd in ("archive", "unarchive"):
            return _unavailable(env, f"{cmd}: у серверного контракта нет такой операции (не имитируется)", json_mode)
        if cmd in ("rewind", "restore"):
            return _unavailable(env, "sessions rewind/restore работает с локальными чекпоинтами и write-journal; "
                                     "используйте --offline", json_mode)
        if cmd == "card":
            return _unavailable(env, "sessions card работает с локальными сессиями; используйте --offline", json_mode)
        sid = _resolve_session(env, client)
        if cmd in ("resume", "fork"):
            if sid is None:
                env.err("ошибка: нет серверных сессий (--last) или не указан id")
                return EXIT_USAGE
        if sid is None:
            env.err("ошибка: нужен UUID серверной задачи")
            return EXIT_USAGE
        if not _is_uuid(sid):
            env.err("ошибка: серверная сессия — это UUID задачи (локальные: --offline)")
            return EXIT_USAGE
        if cmd == "show" or cmd == "status":
            task = client.get_task(sid)
            control = client.task_control(sid)
            tree = client.task_tree(sid) if cmd == "show" else None
            view = {"type": "session.status", **_server_task_view(task), "logical": control["logical"],
                    "physical": control["physical"]}
            if tree is not None:
                view["tree"] = tree  # the machine form carries the same child labels (root.N -> Task UUID) as the tree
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
            sink = Sink(True if json_mode else False, env.stdout, env.stderr)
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
            # Export reads the whole journal from the start WITHOUT touching the persisted/shared event cursor, so it is
            # repeatable and never makes `events` / `run --resume` skip events.
            client.reset_cursor(sid)
            try:
                follow(client, sid, lambda o: lines.append(f"- {human_line(o)}"), _EphemeralState(), until_terminal=False)
            finally:
                client.reset_cursor(sid)
            md = "\n".join(lines) + "\n"
            if args.output:
                Path(args.output).write_text(md, encoding="utf-8")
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
            return watch_and_finish(cfg, client, sid, RunOptions(json_mode=json_mode, poll=max(0.05, args.poll_interval)), sink, store=StateStore(cfg),
                                    key_resolver=kr, known_hosts_lines=kh, runner=env.runner)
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
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    except (OwnerClientError, UnsupportedOwnerOperation, ValueError, KeyError) as exc:
        if isinstance(exc, KeyError):
            env.err("ошибка: неожиданный ответ сервера")
            return EXIT_UNKNOWN
        return env.fail(exc, json_mode=json_mode)
    return EXIT_USAGE


class _EphemeralState:
    """In-memory stand-in for StateStore: `follow` keeps its cursor here and nothing is persisted."""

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
    items = list_sessions(base)
    return items[-1]["session_id"] if items else None


def _rewind_mode(args) -> str:
    if getattr(args, "both", False):
        return "both"
    if getattr(args, "task", False):
        return "task"
    return "files"


def _cmd_sessions_rewind(env: _Env, base: Path) -> int:
    """`sessions rewind --list|--to SEQ [--files|--task|--both] [--dry-run]` (F: S132-12/S135-08/S135-09)."""
    from .port import ToolError
    from .rewind import SessionRewind

    args = env.args
    sid = getattr(args, "session_id", None) or (_newest_local(base) if getattr(args, "last", False) else None)
    if not sid:
        env.err("ошибка: укажите session_id или --last")
        return EXIT_USAGE
    if not SESSION_ID.fullmatch(str(sid)):
        env.err(f"ошибка: недопустимый id сессии: {str(sid)!r}")
        return EXIT_USAGE
    session_dir = base / str(sid)
    if not session_dir.is_dir():
        env.err(f"ошибка: сессия {sid} не найдена")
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
            # An injected input_fn is an explicit confirmation channel (tests/automation); the
            # real process also needs a TTY so a pipe cannot silently accept a destructive rewind.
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
    except (ToolError, SessionError, OSError) as exc:
        env.err(f"ошибка rewind: {exc}")
        return EXIT_USAGE


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"unsupported JSON constant: {value}")


def _read_local_summary_card(base: Path, sid: str) -> tuple[dict[str, Any] | None, str | None]:
    """Safely open and validate `<base>/<sid>/summary-card.json` without following symlinks."""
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


def _cmd_sessions_card(env: _Env, base: Path) -> int:
    """`sessions card <session_id> [--json|--html]` (S133-11 / I1-CARD-CLI)."""
    args = env.args
    json_mode = bool(getattr(args, "json", False))
    html_mode = bool(getattr(args, "html", False))

    def _card_err(code: str, message: str) -> int:
        env.err(f"ошибка: {message}")
        if json_mode:
            _emit({"type": "error", "code": code, "message": code, "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE

    if json_mode and html_mode:
        env.err("ошибка: --json и --html несовместимы")
        return EXIT_USAGE

    sid = getattr(args, "session_id", None)
    if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
        return _card_err("invalid_session_id", f"недопустимый id сессии: {str(sid)!r}")

    card, err_code = _read_local_summary_card(base, sid)
    if err_code is not None or card is None:
        code = err_code or "summary_card_missing"
        return _card_err(code, code)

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
        if cmd in ("rewind", "restore"):
            return _cmd_sessions_rewind(env, base)
        if cmd == "card":
            return _cmd_sessions_card(env, base)
        if cmd == "list":
            items = list_sessions(base)
            if getattr(args, "json", False):
                _emit({"type": "sessions.list", "items": items}, env.stdout)
                return EXIT_OK
            if not items:
                env.out("сессий пока нет.")
                return EXIT_OK
            for item in items:
                env.out(
                    f"{item['session_id']}  фаза={item['phase']}  шагов={item['steps']}  "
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
            md = export_session_markdown(base, args.session_id)
            if args.output:
                out_path = Path(args.output)
                if is_secret_path(str(out_path)) or is_vcs_or_config_path(str(out_path)):
                    env.err(f"ошибка: экспорт в защищённый путь запрещён ({args.output})")
                    return EXIT_USAGE
                if os.path.lexists(out_path) and out_path.is_symlink():
                    env.err(f"ошибка: экспорт через symlink запрещён ({args.output})")
                    return EXIT_USAGE
                atomic_write_text(out_path, md, mode=0o600, create_parents=True)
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
        if cmd in ("fork", "archive", "unarchive", "status", "events", "steer", "pause", "unpause", "cancel"):
            return _unavailable(env, f"sessions {cmd} требует серверного режима ([server]+[owner]); локальная имитация не предоставляется",
                                getattr(args, "json", False))
    except SessionError as exc:
        env.err(f"ошибка сессии: {exc}")
        return EXIT_USAGE
    return EXIT_USAGE


def _normalize_last(env: _Env) -> int | None:
    """`resume|fork --last [PROMPT]` (codex style): argparse fills the first positional into session_id, so with --last
    that value is the prompt. Both a session id/prompt pair and --last is ambiguous -> usage error."""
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
    if env.server_mode:
        return _cmd_sessions_server(env)
    return _cmd_sessions_local(env)


def _cmd_server(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    try:
        if env.server_mode:
            api = env.owner() if env.client is None else env.client
            srv_id = getattr(args, "server_id", None) or cfg.server.require_node_id()
        else:
            if (env.client is None and cfg.server is not None and not getattr(args, "offline", False)):
                env.err("ошибка конфигурации: профиль [server] требует раздел [owner] (no local fallback); "
                        "локальный адаптер — только --offline")
                return EXIT_USAGE
            api = env.client or LocalOfflineSwarmdeckClient(cfg)
            srv_id = getattr(args, "server_id", None) or (cfg.server.server_id if cfg.server else "local")
            if env.client is None:
                env.err("локальный offline-адаптер (явный --offline или конфигурация без [server])")
    except (OwnerClientError, UnsupportedOwnerOperation) as exc:
        return env.fail(exc, json_mode=getattr(args, "json", False))
    except (ConfigError, ProfileError) as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    try:
        if args.server_cmd == "status":
            st = api.server_status(srv_id)
            if getattr(args, "json", False):
                _emit({"type": "server.status", "node": st}, env.stdout)
                return EXIT_OK
            if env.server_mode:
                env.out(f"сервер: {st.get('node_id', srv_id)} ({st.get('host', 'unknown')}) | enabled={st.get('enabled')} | "
                        f"approval={st.get('approval_state')} | last_seen={st.get('last_seen_at')} | метрики: {st.get('metrics')}")
                env.err("это профиль и последние метрики узла, а не готовность модели или JEV")
            else:
                env.out(
                    f"сервер: {st.get('server_id', srv_id)} ({st.get('host', 'unknown')}) | "
                    f"воркер: {st.get('worker', 'unknown')} | CPU: {st.get('cpu_load', 0)} | "
                    f"RAM: {st.get('ram_used_mb', 0)}/{st.get('ram_total_mb', 0)} MB | "
                    f"диск свободно: {st.get('disk_free_gb', 0)} GB"
                )
            return EXIT_OK
        if env.server_mode:
            return _server_operation(env, api, srv_id)
        if args.server_cmd == "worker":
            res = api.worker_control(srv_id, args.action)
            env.out(f"воркер на {srv_id}: действие={res['action']} -> статус={res['worker']}")
            return EXIT_OK
        if args.server_cmd == "check":
            res = api.run_check_preset(srv_id, args.preset)
            env.out(f"пресет проверки {res['preset']} на {srv_id}: {res['status']}")
            return EXIT_OK
        if args.server_cmd == "clean":
            res = api.clean_staging(srv_id, keep=args.keep)
            env.out(f"очистка staging на {srv_id}: оставлено={res['keep']}, удалено={res['removed']}")
            return EXIT_OK
    except (OwnerClientError, UnsupportedOwnerOperation) as exc:
        return env.fail(exc)
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001
        env.err(f"ошибка сервера: {exc}")
        return EXIT_USAGE
    return EXIT_USAGE


_OPEN_OPERATION = ("queued", "running")


def _operation_exit(view: dict) -> int:
    """completed -> 0; failed (exit!=0, unavailable, deadline) -> 1; unknown or still open after the wait -> 6."""
    state = view.get("state")
    if state == "completed":
        return EXIT_OK
    if state == "failed":
        return EXIT_PARTIAL
    return EXIT_UNKNOWN


def _evidence_line(view: dict) -> str:
    parts = [f"операция={view.get('operation_id')}", f"состояние={view.get('state')}"]
    if view.get("workspace_revision"):
        parts.append(f"ревизия={view['workspace_revision']}")
    if view.get("cwd_ref"):
        parts.append(f"рабочая_копия={view['cwd_ref']}")
    if view.get("exit_status") is not None:
        parts.append(f"exit={view['exit_status']}")
    if view.get("error_code"):
        parts.append(f"причина={view['error_code']}")
    if view.get("stdout_ref"):
        parts.append(f"stdout={view['stdout_ref']}")
    if view.get("stderr_ref"):
        parts.append(f"stderr={view['stderr_ref']}")
    return " | ".join(parts)


def _cmd_parity(env: _Env) -> int:
    """`harness parity list|run`: typed catalog actions over the owner API (no raw HTTP passthrough, see harness.parity_client)."""
    from . import parity_client as pc

    args = env.args
    if args.parity_cmd == "list":
        frame = pc.catalog_frame()
        rows = [a for a in frame["actions"] if not args.area or a["area"] == args.area]
        if args.json:
            _emit({**frame, "actions": rows}, env.stdout)
        else:
            for a in rows:
                env.out(f"{a['id']:<26} {a['kind']:<8} {a['method']:<6} {a['path']}  # {a['title']}")
        return EXIT_OK
    json_mode = args.json
    try:
        params = _parity_params(args)
        action = pc.BY_ID.get(args.action)
        if action is None:
            raise pc.ParityError("неизвестное действие (harness parity list)")
        if env.cfg.owner is None:
            env.err("ошибка конфигурации: parity работает только с [owner] (серверный режим, без локального запасного пути)")
            return EXIT_USAGE
        if action.mutation:  # validate and show the command id BEFORE anything is sent
            built = pc.build_request(args.action, params, revision=args.revision, command_id=args.command_id, confirmed=args.yes)
            if built.command_id:
                env.err(f"command_id={built.command_id}")
            args.command_id = built.command_id or args.command_id
        if action.style != "composite" and not action.mutation:
            pc.build_request(args.action, params, revision=args.revision)  # validate before any login or request
        client = env.owner()
        frame = pc.run_action(client, args.action, params, revision=args.revision, command_id=args.command_id, confirmed=args.yes)
    except pc.ParityError as exc:
        env.err(f"ошибка: {exc}")
        if json_mode:
            _emit({"type": "error", "message": str(exc), "code": "invalid_argument", "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    except (OwnerClientError, UnsupportedOwnerOperation) as exc:
        return env.fail(exc, json_mode=json_mode)
    except (ConfigError, ProfileError) as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    _emit(frame, env.stdout) if json_mode else env.out(json.dumps(frame.get("data", frame), ensure_ascii=False, indent=2))
    return EXIT_OK


def _parity_params(args: argparse.Namespace) -> dict:
    from .parity_client import ParityError

    params: dict = {}
    if args.params_json:
        try:
            loaded = json.loads(args.params_json)
        except ValueError:
            raise ParityError("--params-json: нужен JSON-объект") from None
        if not isinstance(loaded, dict):
            raise ParityError("--params-json: нужен JSON-объект")
        params.update(loaded)
    for item in args.param:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise ParityError(f"--param {item!r}: нужен вид ИМЯ=ЗНАЧЕНИЕ")
        if name in params:
            raise ParityError(f"--param {name}: параметр указан дважды")
        params[name] = value
    return params


def _server_operation(env: _Env, api, srv_id: str) -> int:
    """worker/check/clean against the owner API. Accepted is not completed: the exit code follows the operation's evidence."""
    args = env.args
    json_mode = getattr(args, "json", False)
    wait = not getattr(args, "no_wait", False)
    if args.server_cmd == "worker":
        res = api.worker_control(srv_id, args.action, wait=wait)
        view = res["operation"]
        if json_mode:
            _emit({"type": "server.worker", "operation": view}, env.stdout)
        else:
            after = (view.get("observation") or {}).get("after") or {}
            env.out(f"воркер на {srv_id}: действие={args.action} -> {_evidence_line(view)}"
                    + (f" | наблюдаемо: {after.get('state')} (pid={after.get('pid')}, {after.get('observed_at')})" if after else ""))
            if view.get("state") in _OPEN_OPERATION:
                env.err("команда принята сервером, но не завершена: итог — harness server worker с тем же --server-id позже")
            if view.get("state") == "unknown":
                env.err("исход не установлен: служба не подтвердила цель; проверьте `harness server status`/doctor")
        return _operation_exit(view)
    if args.server_cmd == "check":
        res = api.run_check_preset(srv_id, args.preset, workspace_revision=args.revision, run_id=args.run_id,
                                   deadline_s=args.deadline, wait=wait)
        view = res["operation"]
        if json_mode:
            _emit({"type": "server.check", "operation": view}, env.stdout)
        else:
            env.out(f"пресет {args.preset} на {srv_id}: {_evidence_line(view)}")
            for artifact in view.get("artifacts") or []:
                env.out(f"  артефакт: {artifact.get('path')} ({artifact.get('size')} байт) -> {artifact.get('ref')}")
            if view.get("state") in _OPEN_OPERATION:
                env.err("команда принята сервером, но не завершена; сверьте итог по operation_id — harness server check с тем же --server-id позже")
            if view.get("state") == "unknown":
                env.err("исход не установлен: результат проверки не подтверждён; проверьте операцию по operation_id")
        return _operation_exit(view)
    preview = api.cleanup_preview(srv_id, args.keep)
    items = preview["observation"]["items"]
    if json_mode:
        _emit({"type": "server.clean.preview", "operation": preview}, env.stdout)
    else:
        env.out(f"очистка на {srv_id}: кандидатов={len(items)} digest={preview['observation']['digest']} preview={preview['operation_id']}")
        for item in items:
            env.out(f"  {item['kind']}: {item['path']} ({item['fingerprint']['files']} файлов, {item['fingerprint']['bytes']} байт)")
    if not args.execute:
        if not json_mode:
            env.err("это только preview: ничего не удалено; --execute исполняет ровно этот набор")
        return EXIT_OK
    done = api.cleanup_execute(preview, wait=wait)
    if json_mode:
        _emit({"type": "server.clean.execute", "operation": done}, env.stdout)
    else:
        counts = (done.get("observation") or {}).get("counts")
        env.out(f"исполнение: {_evidence_line(done)}" + (f" | выполнено={counts['completed']} конфликтов={counts['conflict']} неизвестно={counts['unknown']}"
                                                          if isinstance(counts, dict) else ""))
        for item in (done.get("observation") or {}).get("items") or []:
            if item.get("status") != "completed":
                env.err(f"  {item['status']}: {item['path']} ({item.get('reason')})")
        if done.get("state") in _OPEN_OPERATION:
            env.err("очистка принята сервером, но не завершена; ничего не считать удалённым; итог — harness server clean позже")
        if done.get("state") == "unknown":
            env.err("исход не установлен: что именно удалено — неизвестно; сверьте операцию по operation_id до повтора")
    return _operation_exit(done) if done.get("state") != "completed" else (
        EXIT_PARTIAL if any(i.get("status") != "completed" for i in (done.get("observation") or {}).get("items") or []) else EXIT_OK)


def _cmd_owner_settings(env: _Env) -> int:
    args = env.args
    try:
        body = None
        desktop = args.cmd == "desktop-resources"
        if args.settings_cmd == "set":
            from . import desktop_resources, execution_policy
            if desktop:
                body = desktop_resources.update(args.expected_revision, args.command_id, {
                    "tasks_max": args.tasks_max, "memory_max_mib": args.memory_max_mib,
                    "cpu_quota_percent": args.cpu_quota_percent,
                })
            else:
                body = execution_policy.update(args.expected_revision, args.command_id,
                                               execution_policy.settings_json(args.settings_json))
        api = env.owner()
        if desktop:
            value = api.set_desktop_resources(**body) if body else api.desktop_resources()
            kind = "desktop.resources"
        elif args.settings_cmd == "models":
            value, kind = api.execution_models(), "execution.models"
        else:
            value = api.set_execution_policy(**body) if body else api.execution_policy()
            kind = "execution.policy"
        if args.json:
            _emit({"type": kind, **value, **({"command_id": body["command_id"]} if body else {})}, env.stdout)
        else:
            env.out(json.dumps(value, ensure_ascii=False, indent=2))
            if args.settings_cmd != "models":
                env.err("Изменения применяются только к новой работе; текущая работа не прерывается.")
            if not desktop:
                env.err("context_tokens — локальный порог сжатия, не lifetime-расход или гарантия ёмкости upstream. "
                        "Резервные попытки — всего, не на каждую модель; declared не подтверждает работоспособность, available=null — неизвестно.")
        return EXIT_OK
    except (OwnerClientError, ConfigError, ValueError, UnsupportedOwnerOperation) as exc:
        if isinstance(exc, OwnerClientError) and exc.outcome_unknown:
            env.err("Исход неизвестен: сохраните тело и UUID; явный replay — только та же команда. show не является квитанцией команды.")
        if isinstance(exc, ConfigError):
            return env.fail(ValueError("owner configuration required"), json_mode=args.json)
        if isinstance(exc, OwnerClientError):
            # Error metadata is supplied by the remote peer. Never print its arbitrary
            # code or correlation id, including when a TLS peer echoes a credential.
            safe_codes = {"operation_unknown", "stale_revision", "idempotency_conflict", "unauthenticated",
                          "forbidden", "validation_error", "network_error", "dependency_unavailable",
                          "invalid_response", "unsupported_feature"}
            safe = OwnerClientError(status=exc.status, code=("operation_unknown" if exc.outcome_unknown else
                                    exc.code if exc.code in safe_codes else "remote_error"),
                                    outcome_unknown=exc.outcome_unknown, login_required=exc.login_required)
            return env.fail(safe, json_mode=args.json)
        return env.fail(exc, json_mode=args.json)


def _cmd_config(env: _Env) -> int:
    """`config dump`: effective profile, secrets redacted, no network (S138-11)."""
    from . import config_dump

    args = env.args
    if getattr(args, "config_cmd", None) != "dump":
        env.err("ошибка: неизвестная подкоманда config")
        return EXIT_USAGE
    if args.json and args.format == "toml":
        env.err("ошибка: --json несовместим с --format toml")
        return EXIT_USAGE
    fmt = args.format or ("json" if args.json else "toml")
    cfg = Config() if getattr(args, "default_config", False) else env.cfg
    text = config_dump.dump_json(cfg) if fmt == "json" else config_dump.dump_toml(cfg)
    env.stdout.write(text)
    env.stdout.flush()
    return EXIT_OK


def _cmd_handoff(env: _Env) -> int:
    """Печатает долговечный терминальный статус сессии: точка чтения для следующего агента/роя."""
    args = env.args
    sid = args.session_id
    if not SESSION_ID.fullmatch(sid):
        env.err(f"недопустимое имя сессии: {sid!r}")
        return EXIT_USAGE
    if sid.startswith("eph-"):
        # S132-10: an ephemeral run never wrote a session or a receipt.
        env.err(f"сессия {sid} эфемерная: терминального статуса на диске нет")
        return EXIT_USAGE
    session_dir = Path(env.cfg.session.dir) / sid
    try:
        receipt = load_handoff(session_dir)
    except HandoffBusy as exc:
        env.err(str(exc))
        return EXIT_PARTIAL
    except HandoffError as exc:
        env.err(f"терминальный статус не подтверждён: {exc}")
        return EXIT_PARTIAL
    if receipt is None:
        env.err(f"у сессии {sid} ещё нет терминального статуса")
        return EXIT_PARTIAL
    if args.json:
        _emit({"type": "handoff.terminal", **receipt.to_dict()}, env.stdout)
    else:
        env.out(f"сессия {sid}: статус={receipt.status}, исход={receipt.outcome}, причина={receipt.stop_reason}")
        env.out(f"продолжение: {receipt.continuation.get('resume_command', 'нет')}")
    return EXIT_OK
def _plan_session(env: _Env) -> tuple[str, Path] | None:
    """Session for `plan split`/`plan run`: explicit --session or the newest local one."""
    base = Path(env.cfg.session.dir)
    sid = getattr(env.args, "session", None)
    if sid is not None:
        if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
            env.err(f"недопустимое имя сессии: {sid!r}")
            return None
        if not (base / sid).is_dir():
            env.err(f"нет локальной сессии {sid}")
            return None
        return sid, base / sid
    newest = _newest_local(base)
    if newest is None:
        env.err("нет локальных сессий: создайте сессию или укажите --session")
        return None
    return newest, base / newest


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
    """F-01: plan -> zones under <session>/zones/ + self-contained briefs."""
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
    """F-01: run waves 2–3 and the sequential merge for a split plan."""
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
        manager = ChildManager(loop._run_child, cfg.limits, depth=0, parent_rights=rights,
                               owner="root", workspace=workspace)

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
        # The real CLI has no injected deps: doctor still checks the LOCAL model (the server profile is separate).
        try:
            model = _local_model(cfg)
        except ConfigError as exc:
            local_model_error = exc
        if cfg.jev.mode != "off":
            jev_check = HttpJevBridge(cfg.jev.url, timeout=cfg.jev.timeout).reachable
        # JEV off (owner decision 2026-12-11): no bridge probe — a warn row is appended below.
    owner_client = None
    auth_error: BaseException | None = None
    if env.server_mode:
        try:
            owner_client = env.owner()
        except (OwnerClientError, ConfigError, ValueError) as exc:
            auth_error = exc
    diagnose_catalog = getattr(model, "diagnose_catalog", None)
    probe_generation = getattr(model, "probe_generation", None)
    model_check = model.check if model is not None and diagnose_catalog is None else None
    doc = run_doctor(cfg, model_check=model_check, jev_check=jev_check, key_resolver=kr, known_hosts_lines=kh,
                     owner_client=owner_client)
    if cfg.jev.mode == "off" and not (env.server_mode and deps is None):
        doc.checks.append(DoctorCheck("jev", True,
                                      "JEV выключен (решение владельца 2026-12-11): опасные действия без второго мнения",
                                      status="warn"))

    if diagnose_catalog is not None:
        catalog = diagnose_catalog()
        state = "маршрут /models доступен" if catalog.reachable else catalog.detail
        # Retain the legacy model check ID for clients of the v1 report.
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
        # Keep the sources apart: local model/JEV are not used against the server and were not checked here.
        doc.checks.append(DoctorCheck("model", True, "локальная модель не используется в серверном режиме (не проверено)",
                                      status="warn"))
        doc.checks.append(DoctorCheck("jev", True, "локальный JEV не используется в серверном режиме (не проверено)",
                                      status="warn"))
    if auth_error is not None:
        detail = describe(auth_error) if isinstance(auth_error, OwnerClientError) else str(auth_error)
        code = classify(auth_error)[0] if isinstance(auth_error, OwnerClientError) else EXIT_USAGE
        doc.checks.append(DoctorCheck("server.auth", False, detail, exit_code=code))
    notify_receipt = None
    if getattr(args, "notify_test", False):
        from .breakage_report import BreakageReporter

        pub = getattr(deps, "notify", None) if deps is not None else None
        if pub is None:
            pub = lambda _text: True  # noqa: E731 — explicit --notify-test stub probe when no publisher injected
        reporter = BreakageReporter(publish=pub, journal=None, retries=2)
        notify_receipt = reporter.notify_delivery("harness doctor --notify-test")
        doc.checks.append(DoctorCheck("notify_delivery", bool(notify_receipt["delivered"]),
                                      f"outcome={notify_receipt['outcome']} attempts={notify_receipt['attempts']}"))
    if args.json:
        payload = doc.to_dict()
        if notify_receipt is not None:
            payload["notify_delivery"] = notify_receipt
        _emit(payload, env.stdout)
    elif args.summary:
        env.out(doc.summary())
    else:
        env.out(doc.format())
    if doc.ok:
        return EXIT_OK
    # a failed owner login/session keeps its own class (401/403 -> 5, network -> 4, config -> 2); other failures -> 1
    for c in doc.checks:
        if c.name == "server.auth" and c.state == "fail" and c.exit_code is not None:
            return c.exit_code
    return EXIT_PARTIAL


def _resolve_cli_config(args: argparse.Namespace) -> Config:
    """Явный конфиг, выбранная/инициализированная папка или прежние defaults."""
    if getattr(args, "cmd", None) in {"init", "plugins"} or (args.cmd == "recipe" and args.recipe_cmd != "run"):
        return Config()
    workdir = getattr(args, "workdir", None)
    if (workdir is None and args.cmd in {"run", "status", "review", "cancel", "recipe"}
            and args.config is None and (Path.cwd() / ".harness" / "project.json").is_file()):
        workdir = str(Path.cwd())
    if workdir is not None:
        return resolve_config(workdir, getattr(args, "config", None))
    return load(getattr(args, "config", None))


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


def _newest_session_view(base: Path) -> dict | None:
    views = session_views(base)
    return views[-1] if views else None


def _cmd_compare_pick(args: argparse.Namespace, stdout, stderr) -> int:
    """S137-05: ручной выбор победителя; конфиг проекта для этого не нужен."""
    from .compare import CompareError, pick_winner, resolve_out_dir

    try:
        receipt = pick_winner(resolve_out_dir(args.out), args.run_id)
    except (CompareError, OSError, ValueError) as exc:
        if args.json:
            _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, stdout)
        else:
            print(f"ошибка compare: {exc}", file=stderr)
        return EXIT_USAGE
    if args.json:
        _emit(receipt, stdout)
    else:
        print(f"победитель: {receipt['winner']}", file=stdout)
        print(f"отчёт: {receipt['compare_md']}", file=stdout)
    return EXIT_OK


def _cmd_compare(env: _Env) -> int:
    """S137-05/S137-06: прогоны по сохранённым профилям, diff и метрики, без автовыбора."""
    from . import compare as compare_impl

    args = env.args
    try:
        report = compare_impl.run_compare(
            env.cfg,
            args.task_file or "",
            list(args.profile or []),
            runs=args.runs,
            out=args.out,
            keep=args.keep,
            allow_copy=args.allow_copy,
        )
        out_dir = compare_impl.resolve_out_dir(args.out)
    except compare_impl.CompareError as exc:
        if args.json:
            _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
        else:
            env.err(f"ошибка compare: {exc}")
        return EXIT_USAGE
    if args.json:
        _emit(report, env.stdout)
    else:
        env.out(compare_impl.format_summary(report, out_dir))
    return EXIT_OK


def _cmd_review(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    base = Path(cfg.session.dir)
    try:
        sid = args.session_id
        if sid is None:
            newest = _newest_session_view(base)
            if newest is None:
                env.err(f"нет сессий для отчёта в {base}; сначала `harness run`")
                if args.json:
                    _emit({"type": "error", "message": "no_sessions", "exit_code": EXIT_USAGE}, env.stdout)
                return EXIT_USAGE
            sid = newest["session_id"]
        state = session_state(base, sid)
        markdown = export_session_markdown(base, sid)
    except SessionError as exc:
        env.err(f"ошибка сессии: {exc}")
        if args.json:
            _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    if args.output:
        Path(args.output).write_text(markdown, encoding="utf-8")
    if args.json:
        payload = {"type": "review", "session_id": sid, "state": state, "report": markdown}
        if args.output:
            payload["output"] = str(args.output)
        _emit(payload, env.stdout)
        return EXIT_OK
    if args.output:
        env.out(f"отчёт сохранён в {args.output}")
    else:
        env.stdout.write(markdown if markdown.endswith("\n") else markdown + "\n")
        env.stdout.flush()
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


_PROJECT_HANDLERS: dict[str, Callable[[_Env], int]] = {
    "init": _cmd_init, "status": _cmd_status, "review": _cmd_review, "cancel": _cmd_cancel,
    "compare": _cmd_compare,
}


def _cmd_surfaces(args: argparse.Namespace, stdout) -> int:
    manifest = surface_manifest()
    if args.json:
        _emit(manifest, stdout)
    else:
        print(format_manifest(manifest), file=stdout)
    return EXIT_OK


def _cmd_trust(args: argparse.Namespace, stdout, stderr) -> int:
    """S137-31: явная пометка доверия рабочей папке (0600-хранилище вне git)."""
    from .trust import TrustStore, TrustStoreError, canonical_workspace

    store = TrustStore()
    if args.trust_cmd == "list":
        entries = [str(path) for path in store.workspaces()]
        if args.json:
            _emit({"store": str(store.path), "trusted": entries}, stdout)
        elif entries:
            for entry in entries:
                print(entry, file=stdout)
        else:
            print(f"доверенных папок нет (хранилище: {store.path})", file=stdout)
        return EXIT_OK
    target = canonical_workspace(args.path)
    try:
        if args.trust_cmd == "allow":
            store.trust(target)
            result = "allowed"
        else:
            result = "removed" if store.untrust(target) else "absent"
    except TrustStoreError as exc:
        print(f"ошибка: {exc}", file=stderr)
        return EXIT_USAGE
    payload = {"store": str(store.path), "workspace": str(target), "result": result}
    if args.json:
        _emit(payload, stdout)
    elif result == "allowed":
        print(f"доверенная папка: {target} (хранилище: {store.path})", file=stdout)
    elif result == "removed":
        print(f"отметка доверия снята: {target}", file=stdout)
    else:
        print(f"папка не была помечена: {target}", file=stdout)
    return EXIT_OK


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


def _installer_from_env(env: _Env) -> SelfInstaller:
    args = env.args
    key_file = getattr(args, "key_file", None) or getenv("SSH_KEY_FILE", env.environ)
    if not key_file:
        raise SelfInstallError("нужен --key-file (или SQWIDIX_SSH_KEY_FILE)")
    known_hosts = getattr(args, "known_hosts", None) or getenv("KNOWN_HOSTS", env.environ)
    if not known_hosts or not Path(known_hosts).is_file():
        raise SelfInstallError("нужен --known-hosts (или SQWIDIX_KNOWN_HOSTS)")
    target = InstallTarget(
        host=args.host, user=args.user, workspace=args.workspace,
        fingerprint=args.fingerprint, port=args.port,
    )
    return SelfInstaller(target, runner=env.runner, key_file=key_file, known_hosts_file=known_hosts)


def _cmd_self_install(env: _Env) -> int:
    args = env.args
    try:
        installer = _installer_from_env(env)
    except (SelfInstallError, ProfileError, TransportError) as exc:
        env.err(f"ошибка self-install: {exc}")
        return EXIT_USAGE
    try:
        if args.self_cmd == "doctor":
            result = {"mode": MODE_SELF_INSTALL, "preflight": installer.preflight(), "ssh": {
                "host": installer.target.host, "user": installer.target.user, "workspace": installer.target.workspace,
            }}
        elif args.self_cmd in {"plan", "apply"}:
            skills: dict[str, str] = {}
            skills_dir = getattr(args, "skills_dir", None)
            if skills_dir:
                base = Path(skills_dir)
                if not base.is_dir():
                    raise SelfInstallError(f"каталог skills не найден: {skills_dir}")
                for path in sorted(base.rglob("*.md")):
                    if path.is_symlink() or not path.is_file():
                        raise SelfInstallError("skills должны быть обычными Markdown-файлами без симлинков")
                    skills["skills/" + str(path.relative_to(base)).replace(os.sep, "/")] = path.read_text(encoding="utf-8")
            manifest = default_manifest(installer.target, skills=skills, model=args.model,
                                        model_url=args.model_url, jev_url=args.jev_url)
            result = installer.apply(manifest, execute=args.self_cmd == "apply")
        elif args.self_cmd == "verify":
            result = installer.verify(args.install_id)
        elif args.self_cmd == "rollback":
            result = installer.rollback(args.install_id, execute=True)
        else:
            return EXIT_USAGE
    except (SelfInstallError, OSError, UnicodeError) as exc:
        env.err(f"self-install: {exc}")
        return EXIT_UNAVAILABLE
    if args.json:
        _emit(result, env.stdout)
    else:
        env.out(f"self-install: {args.self_cmd} | " + json.dumps(result, ensure_ascii=False, sort_keys=True))
    if args.self_cmd == "verify" and not result.get("in_sync", True):
        return EXIT_PARTIAL
    return EXIT_OK


def _rewrite_chat_phase(argv: list[str]) -> list[str]:
    """`chat --mode plan|build` -> hidden `--phase` (keeps approval-mode choices stable)."""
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


def main(
    argv: Sequence[str] | None = None,
    deps: Deps | None = None,
    *,
    client: SwarmdeckClient | None = None,
    runner: Runner = subprocess.run,
    key_resolver: KeyResolver | None = None,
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
    argv = _rewrite_chat_phase(argv)
    if "--dump-default-config" in argv:
        from . import config_dump
        rest = [item for item in argv if item != "--dump-default-config"]
        fmt = "toml"
        if "--json" in rest:
            fmt = "json"
        if "--format" in rest:
            index = rest.index("--format")
            fmt = rest[index + 1] if index + 1 < len(rest) else ""
        stdout = sys.stdout if stdout is None else stdout
        if fmt not in ("toml", "json"):
            print("ошибка: --dump-default-config принимает --format toml|json", file=sys.stderr)
            return EXIT_USAGE
        stdout.write(config_dump.dump_json(Config()) if fmt == "json" else config_dump.dump_toml(Config()))
        stdout.flush()
        return EXIT_OK
    if argv and argv[0] == "desktop-workspace":
        from .desktop_workspace import main as desktop_workspace_main

        return desktop_workspace_main(argv[1:], stdin=stdin, stdout=stdout)
    if (argv and argv[0] == "review"
            and (len(argv) == 1 or argv[1] not in {"start", "feedback", "integrate", "show", "session"})
            and (len(argv) == 1 or argv[1] not in {"-h", "--help"})):
        argv.insert(1, "session")
    args = parser.parse_args(argv)
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr

    if args.cmd in {"cycle", "diagnostics"}:
        return run_artifact_command(args, stdout, stderr)

    if args.cmd == "trust":
        try:
            return _cmd_trust(args, stdout, stderr)
        except KeyboardInterrupt:
            print("прервано", file=stderr)
            return EXIT_INTERRUPTED
        except BrokenPipeError:
            return EXIT_OK

    config_free_handlers = {"surfaces": _cmd_surfaces}
    if local_handler := config_free_handlers.get(args.cmd):
        try:
            return local_handler(args, stdout)
        except KeyboardInterrupt:
            print("прервано", file=stderr)
            return EXIT_INTERRUPTED
        except BrokenPipeError:
            return EXIT_OK

    if args.cmd == "compare" and getattr(args, "compare_cmd", None) == "pick":
        try:
            return _cmd_compare_pick(args, stdout, stderr)
        except KeyboardInterrupt:
            print("прервано", file=stderr)
            return EXIT_INTERRUPTED
        except BrokenPipeError:
            return EXIT_OK

    if args.cmd == "review" and getattr(args, "review_cmd", None) != "session":
        from .review_cli import run_review

        try:
            return run_review(args, stdout, stderr)
        except KeyboardInterrupt:
            print("прервано", file=stderr)
            return EXIT_INTERRUPTED
        except BrokenPipeError:
            return EXIT_OK

    if args.cmd == "code-search":
        from .code_search import sniper_search

        hits = sniper_search(Path(args.workdir), args.query, limit=args.limit)
        payload = [
            {
                "path": h.path,
                "line": h.line,
                "score": h.score,
                "symbol": h.symbol.name if h.symbol else None,
                "kind": h.symbol.kind if h.symbol else None,
                "snippet": h.snippet,
            }
            for h in hits
        ]
        if args.json:
            _emit({"hits": payload}, stdout)
        else:
            for item in payload:
                sym = f" [{item['kind']} {item['symbol']}]" if item["symbol"] else ""
                print(f"{item['path']}:{item['line']}{sym} (score={item['score']})", file=stdout)
        return EXIT_OK

    if args.cmd == "skills":
        from .skills_marketplace import (
            MarketplaceError,
            install_marketplace_skill,
            list_installed_skills,
            plan_marketplace_install,
            search_marketplace,
        )
        from .skills_sources import (
            SkillsSourcesError,
            add_source,
            load_sources,
            remove_source,
            search_sources,
        )

        def _skills_workspace(args: argparse.Namespace) -> Path:
            """S137-13: корень рабочей папки проекта для scope=project — из эффективного конфига."""
            workdir = getattr(args, "workdir", None) or str(Path.cwd())
            cfg = resolve_config(workdir, getattr(args, "config", None))
            return Path(cfg.workspace.root)

        def _destinations_payload(plan) -> list[dict[str, str]]:
            return [
                {
                    "target": d.target,
                    "skill_dir": str(d.skill_dir),
                    "index_file": str(d.index_file),
                }
                for d in plan.destinations
            ]

        try:
            if args.skills_cmd == "sources":
                if args.sources_cmd == "add":
                    source = add_source(args.url, name=args.name, format=args.format)
                    payload = {
                        "source": source.public_dict(),
                        "sources": [item.public_dict() for item in load_sources()],
                    }
                    if args.json:
                        _emit(payload, stdout)
                    else:
                        print(
                            f"добавлен источник {source.name}: {source.public_dict()['url']} "
                            f"(format={source.format})",
                            file=stdout,
                        )
                    return EXIT_OK
                if args.sources_cmd == "list":
                    items = load_sources()
                    if args.json:
                        _emit({"sources": [item.public_dict() for item in items]}, stdout)
                    elif not items:
                        print("источники реестра не заданы", file=stdout)
                    else:
                        for item in items:
                            state = "enabled" if item.enabled else "disabled"
                            print(
                                f"{item.name}\t{item.format}\t{state}\t{item.public_dict()['url']}",
                                file=stdout,
                            )
                    return EXIT_OK
                if args.sources_cmd == "remove":
                    removed = remove_source(args.name)
                    remaining = [item.public_dict() for item in load_sources()]
                    if args.json:
                        _emit({"removed": removed.name, "sources": remaining}, stdout)
                    else:
                        print(f"удалён источник {removed.name}", file=stdout)
                    return EXIT_OK
            if args.skills_cmd == "search":
                if args.registry:
                    found = search_marketplace(args.query, registry_url=args.registry, limit=args.limit)
                    payload = {"skills": [skill.to_dict() for skill in found]}
                else:
                    configured = load_sources()
                    if configured:
                        # S137-11: источники в порядке name; дубликаты и ошибки — в отчёт.
                        payload = search_sources(
                            args.query, sources=configured, limit=args.limit
                        ).to_dict()
                    else:
                        found = search_marketplace(args.query, registry_url=None, limit=args.limit)
                        payload = {"skills": [skill.to_dict() for skill in found]}
                if args.json:
                    _emit(payload, stdout)
                else:
                    for item in payload["skills"]:
                        origin = item.get("source")
                        suffix = f" [{origin}:{item.get('format')}]" if origin else ""
                        print(f"{item['name']}: {item.get('description', '')}{suffix}", file=stdout)
                    for conflict in payload.get("conflicts", []):
                        print(
                            f"конфликт: {conflict['name']} — выбран {conflict['winner']}, "
                            f"пропущен {conflict['ignored']}",
                            file=stdout,
                        )
                    for error in payload.get("errors", []):
                        print(f"источник {error['source']}: {error['error']}", file=stderr)
                return EXIT_OK
            if args.skills_cmd == "install":
                scope = getattr(args, "scope", "global")
                workspace = _skills_workspace(args) if scope == "project" else None
                plan = plan_marketplace_install(
                    args.slug,
                    target_root=Path(args.root) if args.root else None,
                    target=getattr(args, "target", "harness"),
                    scope=scope,
                    workspace=workspace,
                )
                # S137-13: назначение печатается ДО сети и ДО записи — владелец видит, куда пишем.
                if not args.json:
                    for line in plan.lines():
                        print(line, file=stdout)
                if getattr(args, "dry_run", False):
                    if args.json:
                        _emit(
                            {
                                "dry_run": True,
                                "name": plan.name,
                                "scope": plan.scope,
                                "destinations": _destinations_payload(plan),
                            },
                            stdout,
                        )
                    return EXIT_OK
                res = install_marketplace_skill(
                    args.slug,
                    registry_url=args.registry,
                    target_root=Path(args.root) if args.root else None,
                    target=getattr(args, "target", "harness"),
                    scope=scope,
                    workspace=workspace,
                )
                if args.json:
                    _emit(
                        {
                            "name": res.name,
                            "skill_file": str(res.skill_file),
                            "index_file": str(res.index_file),
                            "sha256": res.sha256,
                            "targets": list(res.targets),
                            "installed_paths": [str(p) for p in res.installed_paths],
                            "scope": res.scope,
                            "destinations": _destinations_payload(plan),
                        },
                        stdout,
                    )
                else:
                    print(f"установлен {res.name} -> {res.skill_dir}", file=stdout)
                return EXIT_OK
            if args.skills_cmd == "list":
                scope = getattr(args, "scope", "global")
                root = Path(args.root) if args.root else None
                workspace = _skills_workspace(args) if scope == "project" and root is None else None
                items = list_installed_skills(target_root=root, scope=scope, workspace=workspace)
                if args.json:
                    _emit({"skills": items, "scope": scope}, stdout)
                else:
                    for item in items:
                        print(f"{item.get('name')}: {item.get('description', '')}", file=stdout)
                return EXIT_OK
        except SkillsSourcesError as exc:
            if args.json:
                _emit({"type": "error", "message": str(exc)}, stdout)
            else:
                print(f"ошибка источников: {exc}", file=stderr)
            return EXIT_USAGE
        except MarketplaceError as exc:
            if args.json:
                _emit({"type": "error", "message": str(exc)}, stdout)
            else:
                print(f"ошибка маркетплейса: {exc}", file=stderr)
            return EXIT_USAGE
        except (ConfigError, OSError) as exc:
            if getattr(args, "json", False):
                _emit({"type": "error", "message": f"ошибка конфигурации: {exc}"}, stdout)
            else:
                print(f"ошибка конфигурации: {exc}", file=stderr)
            return EXIT_USAGE

    default_config_only = (args.cmd == "config" and getattr(args, "config_cmd", None) == "dump"
                           and bool(getattr(args, "default_config", False)))
    try:
        cfg = Config() if default_config_only else _resolve_cli_config(args)
    except (ConfigError, OSError) as exc:
        if args.cmd == "init":
            cfg = Config()
        else:
            print(f"ошибка конфигурации: {exc}", file=stderr)
            if args.cmd in {"run", *_PROJECT_HANDLERS} and args.json:
                _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, stdout)
            if args.cmd == "run" and getattr(args, "output_format", None) == "json":
                _emit({"session_id": "", "response": "",
                       "stats": {"steps": 0, "usd": 0.0, "tokens_in": 0, "tokens_out": 0, "duration_s": 0.0},
                       "error": {"type": "invalid_config", "message": str(exc), "code": EXIT_USAGE},
                       "warnings": []}, stdout)
            return EXIT_USAGE

    # S133-13: `--cycle-profile` overrides `[cycle] profile` for this run only.
    if getattr(args, "cycle_profile", None):
        cfg = dataclasses.replace(cfg, cycle=dataclasses.replace(cfg.cycle, profile=args.cycle_profile))

    if owner_factory is None:
        def owner_factory(config: Config):
            return open_owner_client(config, environ=environ)

    env = _Env(cfg, args, deps, client, runner, key_resolver, known_hosts_lines, input_fn, stdin, stdout, stderr,
               environ, owner_factory, parser)
    handlers = {"run": _cmd_run, "chat": _cmd_chat, "sync": _cmd_sync, "sessions": _cmd_sessions,
                "server": _cmd_server, "parity": _cmd_parity, "plan": _cmd_plan, "doctor": _cmd_doctor,
                "handoff": _cmd_handoff, "config": _cmd_config,
                "desktop-resources": _cmd_owner_settings, "execution-policy": _cmd_owner_settings}
    handlers["self-install"] = _cmd_self_install
    handlers["recipe"] = _cmd_recipe
    handlers["plugins"] = _cmd_plugins

    def _cmd_sidecar(e: _Env) -> int:
        from .sidecar import SidecarServer

        deps_fn = None
        if e.deps is not None:
            fixed = e.deps
            deps_fn = lambda _cfg, _cmd: fixed
        return SidecarServer(
            e.cfg,
            trusted_project_commands=_trusted_command_hashes(e.args.trusted_command),
            trusted_mcp_file=Path(e.args.trusted_mcp_file) if e.args.trusted_mcp_file else None,
            stdin=e.stdin if e.stdin is not None else sys.stdin,
            stdout=e.stdout if e.stdout is not None else sys.stdout,
            stderr=e.stderr if e.stderr is not None else sys.stderr,
            deps_factory=deps_fn,
        ).serve()

    handlers["sidecar"] = _cmd_sidecar
    handlers["acp"] = _cmd_acp
    handler = handlers.get(args.cmd)
    if handler is None:
        # Project commands live in a separate map so this block stays merge-clean with branches
        # that add a command to `handlers` on the lines above (e.g. `plan`/`surfaces`).
        handler = _PROJECT_HANDLERS.get(args.cmd)
        if handler is None:
            return EXIT_USAGE
    try:
        return handler(env)
    except KeyboardInterrupt:
        env.err("прервано")
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        return EXIT_OK
    except (OSError, SessionError, ValueError) as exc:
        if args.cmd in _PROJECT_HANDLERS:
            return _project_error(env, str(exc), f"ошибка: {exc}", classify(exc)[0])
        raise


if __name__ == "__main__":
    raise SystemExit(main())
