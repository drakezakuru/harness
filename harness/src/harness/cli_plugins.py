"""Plugin contract and discovery for optional Sqwidix CLI command groups."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path
from typing import Any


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


def inspect_plugin_with_options(
    details: Mapping[str, Any],
    *,
    deep: bool = False,
    plugin_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Attach opt-in static AST diagnostic hints when `--deep` is enabled."""
    result = dict(details)
    if not deep:
        return result
    from .plugin_scanner import inspect_plugin_deep

    target_dir: Path | None = None
    if plugin_dir is not None:
        target_dir = Path(plugin_dir)
    elif isinstance(details.get("path"), str) and details["path"]:
        candidate = Path(details["path"])
        target_dir = candidate if candidate.is_dir() else candidate.parent
    result["deep_inspection"] = (
        inspect_plugin_deep(target_dir)
        if target_dir is not None
        else {"deep": True, "python_files_scanned": [], "hints": [], "hint_count": 0}
    )
    return result
