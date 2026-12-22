"""Plugin contract and discovery for optional Sqwidix CLI command groups."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from .terminal_sanitize import (
    sanitize_terminal_command,
    sanitize_terminal_path,
    sanitize_terminal_text,
)


@dataclass(frozen=True)
class CliContext:
    """Runtime dependencies and helpers passed from `cli.main` to CLI plugins."""

    args: argparse.Namespace
    cfg: Any
    deps: Any
    client: Any
    runner: Any
    key_resolver: Any
    known_hosts_lines: Sequence[str] | None
    input_fn: Callable[[str], str]
    stdin: Any
    stdout: Any
    stderr: Any
    environ: Mapping[str, str] | None
    owner_factory: Callable[[Any], object]
    parser: argparse.ArgumentParser
    emit: Callable[[object, Any], None]
    make_env: Callable[[Any], Any]
    resolve_config: Callable[[argparse.Namespace], Any]
    project_workdir: Callable[[argparse.Namespace], Path]
    default_deps: Callable[..., Any]
    trusted_command_hashes: Callable[[Sequence[str]], dict[str, str]]
    cmd_run: Callable[[Any], int]
    is_uuid: Callable[[str | None], bool]
    owner_error_types: Callable[[], tuple[type[BaseException], ...]]
    newest_local: Callable[[Path], str | None]


@dataclass(frozen=True)
class CliPlugin:
    """Declarative CLI subcommand plugin registered via `sqwidix.cli_plugins`."""

    name: str
    register: Callable[[argparse._SubParsersAction], Any]
    handler: Callable[[argparse.Namespace, CliContext], int]
    internal: bool = False
    help_text: str = ""
    needs_config: bool = True
    json_config_error: bool = False
    preprocess_argv: Callable[[list[str]], list[str]] | None = None
    raw_dispatch: Callable[..., int | None] | None = None


def _add_plugin(by_name: dict[str, CliPlugin], plugin: CliPlugin) -> None:
    if plugin.name not in by_name:
        by_name[plugin.name] = plugin


def discover_plugins() -> tuple[CliPlugin, ...]:
    """Discover installed `sqwidix.cli_plugins` entry points plus local/uninstalled fallbacks."""
    by_name: dict[str, CliPlugin] = {}
    for ep in metadata.entry_points(group="sqwidix.cli_plugins"):
        loaded = ep.load()
        if isinstance(loaded, CliPlugin):
            _add_plugin(by_name, loaded)

    from . import cli_extras

    for plugin in cli_extras.PLUGINS:
        _add_plugin(by_name, plugin)

    from . import cli_subagents  # 0.1.4.6 Z2: `sqwidix subagents` (contract 3)

    for plugin in cli_subagents.PLUGINS:
        _add_plugin(by_name, plugin)

    # Do not make top-level fast paths depend on this experimental subsystem.
    # `sqwidix nextgen --help` still discovers its own subcommands.
    fast = bool(sys.argv[1:]) and sys.argv[1] in {"--help", "-h", "--version"}
    if not fast and find_spec(".nextgen_supervisor", __package__) is not None:
        from .nextgen_supervisor import PLUGINS as NEXTGEN_PLUGINS

        for plugin in NEXTGEN_PLUGINS:
            _add_plugin(by_name, plugin)

    if find_spec("harness_remote") is not None and find_spec("harness_remote.cli_plugins") is not None:
        from harness_remote import cli_plugins as remote_cli_plugins

        for plugin in remote_cli_plugins.PLUGINS:
            _add_plugin(by_name, plugin)

    return tuple(by_name.values())


def add_deep_inspect_flag(parser: argparse.ArgumentParser) -> None:
    """H08-S03-07: register the opt-in `--deep` AST inspection flag on `plugins inspect`."""
    parser.add_argument(
        "--deep",
        action="store_true",
        default=False,
        help="Выполнить статический AST-анализ Python-скриптов расширения (динамические импорты и getattr/__dict__)",
    )


def sanitize_plugin_display(details: Mapping[str, Any]) -> dict[str, Any]:
    """H08-S05-02: Sanitize plugin paths, commands, hooks, and MCP entries before terminal display."""
    clean = dict(details)
    if isinstance(clean.get("id"), str):
        clean["id"] = sanitize_terminal_text(clean["id"])
    if isinstance(clean.get("name"), str):
        clean["name"] = sanitize_terminal_text(clean["name"])
    if isinstance(clean.get("path"), (str, Path)):
        clean["path"] = sanitize_terminal_path(clean["path"])
    if isinstance(clean.get("command"), str):
        clean["command"] = sanitize_terminal_command(clean["command"])
    elif isinstance(clean.get("command"), Sequence):
        clean["command"] = sanitize_terminal_command(clean["command"])
    if isinstance(clean.get("commands"), Sequence) and not isinstance(clean["commands"], (str, bytes)):
        sanitized_cmds: list[Any] = []
        for item in clean["commands"]:
            if isinstance(item, (str, Path)):
                sanitized_cmds.append(sanitize_terminal_command(str(item)))
            elif isinstance(item, Mapping):
                entry = dict(item)
                if isinstance(entry.get("path"), (str, Path)):
                    entry["path"] = sanitize_terminal_path(entry["path"])
                if isinstance(entry.get("command"), (str, Sequence)) and not isinstance(entry.get("command"), bytes):
                    entry["command"] = sanitize_terminal_command(entry["command"])
                sanitized_cmds.append(entry)
            else:
                sanitized_cmds.append(item)
        clean["commands"] = sanitized_cmds
    return clean


def format_plugin_summary(details: Mapping[str, Any]) -> str:
    """H08-S05-02: Format plugin identity, local path, and commands safely for terminal output."""
    safe = sanitize_plugin_display(details)
    parts: list[str] = []
    plugin_id = safe.get("id") or safe.get("name") or "<unknown>"
    parts.append(f"plugin={plugin_id}")
    if safe.get("path"):
        parts.append(f"path={safe['path']}")
    if safe.get("command"):
        parts.append(f"command={safe['command']}")
    if safe.get("commands"):
        rendered = []
        for item in safe["commands"]:
            if isinstance(item, Mapping):
                rendered.append(str(item.get("command") or item.get("path") or ""))
            else:
                rendered.append(str(item))
        rendered = [r for r in rendered if r]
        if rendered:
            parts.append(f"commands={', '.join(rendered)}")
    return " ".join(parts)


def inspect_plugin_with_options(
    details: Mapping[str, Any],
    *,
    deep: bool = False,
    plugin_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Attach opt-in static AST diagnostic hints when `--deep` is enabled."""
    target_dir: Path | None = None
    if plugin_dir is not None:
        target_dir = Path(plugin_dir)
    elif isinstance(details.get("path"), str) and details["path"]:
        candidate = Path(details["path"])
        target_dir = candidate if candidate.is_dir() else candidate.parent
    result = sanitize_plugin_display(details)
    if not deep:
        return result
    from .plugin_scanner import inspect_plugin_deep

    result["deep_inspection"] = (
        inspect_plugin_deep(target_dir)
        if target_dir is not None
        else {"deep": True, "python_files_scanned": [], "hints": [], "hint_count": 0}
    )
    return result
