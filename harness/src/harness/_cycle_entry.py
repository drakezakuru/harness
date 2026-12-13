"""Argument definitions and the lightweight module entry for local cycle artifacts."""

from __future__ import annotations

import argparse
import sys

from .exit_codes import EXIT_INTERRUPTED, EXIT_OK


def _location_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", "--workdir", metavar="DIR")
    parser.add_argument("--state-dir", metavar="DIR")
    parser.add_argument("--config")
    parser.add_argument("--json", action="store_true", help="одна JSON-квитанция в stdout")


def add_cycle_parser(sub) -> None:
    cycle = sub.add_parser("cycle", help="Артефакты и управление локальными циклами")
    commands = cycle.add_subparsers(dest="cycle_cmd", required=True)
    for name in ("snapshot", "diff", "rollback", "rewind-points", "ls", "stop-all", "export"):
        command = commands.add_parser(name)
        _location_options(command)
        if name in {"snapshot", "diff", "rollback", "rewind-points", "export"}:
            command.add_argument("--cycle", required=True, metavar="ID")
        if name == "snapshot":
            command.add_argument("--read-only", action="store_true")
        elif name == "rollback":
            command.add_argument("--apply", action="store_true", help="без флага — только предварительный просмотр")
            command.add_argument("--resolutions-json", metavar="OBJECT")
            command.add_argument("--expected-current-json", metavar="OBJECT")
            command.add_argument("--path", action="append", metavar="REL_PATH")
            command.add_argument("--target-write-seq", metavar="SEQ")
            command.add_argument("--preview-token", metavar="TOKEN")
        elif name == "stop-all":
            command.add_argument("--reason", default="global_stop")
        elif name == "export":
            command.add_argument("--format", choices=("markdown", "json"), default="markdown")
            command.add_argument("--output", "-o", metavar="FILE")


def add_diagnostics_parser(sub) -> None:
    diagnostics = sub.add_parser("diagnostics", help="Сохранить очищенные локальные диагностические данные")
    _location_options(diagnostics)
    diagnostics.add_argument("--cycle", metavar="ID")
    diagnostics.add_argument("--output", "-o", metavar="FILE")


def add_cycle_parsers(sub) -> None:
    add_cycle_parser(sub)
    add_diagnostics_parser(sub)


def run_artifact_command(args: argparse.Namespace, stdout, stderr) -> int:
    from .cycle_cli import run_cycle_command

    try:
        return run_cycle_command(args, stdout, stderr)
    except KeyboardInterrupt:
        print("прервано", file=stderr)
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        return EXIT_OK


class _UseFullParser(Exception):
    pass


class _CycleParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _UseFullParser

    def print_help(self, file=None) -> None:
        raise _UseFullParser


def try_cycle_entry(argv: list[str]) -> int | None:
    """Use the full parser for help or invalid argv, before invoking any handler."""
    parser = _CycleParser(prog="sqwidix")
    add_cycle_parsers(parser.add_subparsers(dest="cmd", required=True))
    try:
        args = parser.parse_args(argv)
    except _UseFullParser:
        return None
    return run_artifact_command(args, sys.stdout, sys.stderr)
