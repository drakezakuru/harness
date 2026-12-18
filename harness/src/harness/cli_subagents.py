"""`sqwidix subagents list|show|save|delete` — subagent templates for Desktop (0.1.4.6 contract 3).

User templates live in ``~/.sqwidix/subagents/<slug>.md`` (``0700``/``0600``); built-in
roles are read-only. ``save`` reads one JSON object from stdin. Desktop calls this
command through IPC (``subagents.list|get|save|delete``), never with secrets.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .cli_plugins import CliContext, CliPlugin
from .exit_codes import EXIT_OK, EXIT_USAGE
from .subagent_registry import (
    SUBAGENT_COLORS,
    TemplateError,
    delete_template,
    get_template,
    known_tools,
    list_templates,
    save_template,
    tool_risk,
    user_subagents_dir,
)
from .terminal_sanitize import sanitize_terminal_text

MAX_STDIN_BYTES = 128 * 1024


def _register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("subagents", help="Шаблоны субагентов: свои (~/.sqwidix/subagents) и встроенные")
    commands = parser.add_subparsers(dest="subagents_cmd", required=True)
    list_p = commands.add_parser("list", help="свои и встроенные шаблоны")
    show_p = commands.add_parser("show", help="один шаблон с системным промптом")
    show_p.add_argument("slug")
    save_p = commands.add_parser("save", help="сохранить свой шаблон (JSON-объект из stdin)")
    delete_p = commands.add_parser("delete", help="удалить свой шаблон (встроенные не удаляются)")
    delete_p.add_argument("slug")
    for command in (list_p, show_p, save_p, delete_p):
        command.add_argument("--json", action="store_true", help="один JSON-объект в stdout")


def _user_dir(ctx: CliContext) -> Path:
    return user_subagents_dir(dict(ctx.environ) if ctx.environ is not None else None)


def _catalog() -> dict[str, Any]:
    return {
        "colors": list(SUBAGENT_COLORS),
        "tools": [{"name": name, "risk": tool_risk(name)}
                  for name in sorted(known_tools() - {"finish", "jev_ask", "spawn", "wait_children"})],
    }


def _line(item: dict[str, Any]) -> str:
    tools = ",".join(t["name"] for t in item["tools"])
    return sanitize_terminal_text(
        f"{item['slug']:<24} {item['source']:<9} {item['color']:<7} model={item['model']} tools={tools}"
    )


def _read_stdin(ctx: CliContext) -> Any:
    raw = ctx.stdin.read(MAX_STDIN_BYTES + 1)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if len(raw.encode("utf-8")) > MAX_STDIN_BYTES:
        raise TemplateError("template JSON is too large")
    try:
        return json.loads(raw)
    except ValueError:
        raise TemplateError("stdin must hold one JSON object") from None


def _handle(args: argparse.Namespace, ctx: CliContext) -> int:
    cmd = args.subagents_cmd
    user_dir = _user_dir(ctx)
    try:
        if cmd == "list":
            items = list_templates(user_dir=user_dir)
            if args.json:
                ctx.emit({"subagents": items, **_catalog()}, ctx.stdout)
            else:
                for item in items:
                    print(_line(item), file=ctx.stdout)
            return EXIT_OK
        if cmd == "show":
            item = get_template(args.slug, user_dir=user_dir)
            if args.json:
                ctx.emit({"subagent": item, **_catalog()}, ctx.stdout)
            else:
                print(_line(item), file=ctx.stdout)
                print(sanitize_terminal_text(item.get("description") or "", allow_newlines=True), file=ctx.stdout)
                print(sanitize_terminal_text(item.get("prompt") or "", allow_newlines=True), file=ctx.stdout)
            return EXIT_OK
        if cmd == "save":
            item = save_template(_read_stdin(ctx), user_dir=user_dir)
            if args.json:
                ctx.emit({"subagent": item, "result": "saved"}, ctx.stdout)
            else:
                print(f"сохранено: {item['slug']}", file=ctx.stdout)
            return EXIT_OK
        removed = delete_template(args.slug, user_dir=user_dir)
        if args.json:
            payload: dict[str, Any] = {"slug": args.slug, "result": "removed" if removed else "absent"}
            if not removed:
                payload.update(error="subagent_template", code="subagent_not_found",
                               message=f"no user template {args.slug!r}")
            ctx.emit(payload, ctx.stdout)
        else:
            print(f"удалено: {args.slug}" if removed else f"шаблона нет: {args.slug}", file=ctx.stdout)
        return EXIT_OK if removed else EXIT_USAGE
    except (TemplateError, OSError) as exc:
        message = str(exc) if isinstance(exc, TemplateError) else f"ошибка записи: {type(exc).__name__}"
        if args.json:
            code = getattr(exc, "code", None) if isinstance(exc, TemplateError) else "core_cli_failed"
            ctx.emit({"error": "subagent_template", "code": code or "subagent_invalid", "message": message}, ctx.stdout)
        print(f"ошибка: {sanitize_terminal_text(message)}", file=ctx.stderr)
        return EXIT_USAGE


subagents_plugin = CliPlugin(name="subagents", register=_register, handler=_handle, needs_config=False)

PLUGINS: tuple[CliPlugin, ...] = (subagents_plugin,)
