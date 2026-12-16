"""W046-02: `sqwidix presets save|list|show|apply|export|import|delete` — пресеты сессий.

Команда не входит в 9 core-команд; регистрируется плагином в `cli_extras.PLUGINS`.
Хранение — только локально (Q2), формат — контракт 1 (`session_presets.py`).
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
from typing import Any

from .cli_plugins import CliContext, CliPlugin
from .exit_codes import EXIT_CONFLICT, EXIT_INTERRUPTED, EXIT_OK, EXIT_USAGE
from .safety import redact
from .session import SESSION_ID
from .terminal_sanitize import sanitize_terminal_text

DESKTOP_FILE_MAX = 256 * 1024
_APPROVALS = ("careful", "smart", "ultra", "always")
_PHASES = ("plan", "build")


def register_presets(sub: argparse._SubParsersAction) -> None:
    from .session_presets import CONVERSATION_MODES, FILES_MODES, LAYERS

    p = sub.add_parser("presets", help="Пресеты сессий: сохранить контекст сессии и начать с него новую задачу")
    cmds = p.add_subparsers(dest="presets_cmd", required=True, metavar="ACTION")

    save = cmds.add_parser("save", help="сохранить пресет из локальной сессии")
    save.add_argument("name", help="имя пресета")
    save.add_argument("--from", dest="from_session", metavar="SESSION",
                      help="id локальной сессии (по умолчанию — последняя)")
    save.add_argument("--at", dest="at_turn", type=int, metavar="TURN",
                      help="ход пользователя (0..N-1), до которого включительно берётся разговор")
    save.add_argument("--layers", metavar="LIST",
                      help=f"слои через запятую ({','.join(LAYERS)}); манифест файлов сохраняется всегда")
    save.add_argument("--conversation", choices=CONVERSATION_MODES, default="full",
                      help="full — префикс транскрипта, summary — сжатое резюме")
    save.add_argument("--files", choices=FILES_MODES, default="manifest",
                      help="manifest — список и sha256 (всегда), snapshot — ещё и копия рабочей папки")
    save.add_argument("--desktop-json", metavar="FILE", help="JSON вида Desktop (тема, панели, язык)")
    save.add_argument("--approval", choices=_APPROVALS, help="режим подтверждения, записываемый в настройки")
    save.add_argument("--phase", choices=_PHASES, help="фаза, записываемая в настройки")
    save.add_argument("--force", action="store_true", help="перезаписать пресет с тем же именем")
    save.add_argument("--workdir", metavar="DIR", help="папка проекта исходной сессии")
    save.add_argument("--config", metavar="FILE", help="конфиг проекта исходной сессии")
    save.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    lst = cmds.add_parser("list", help="список пресетов")
    lst.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    show = cmds.add_parser("show", help="манифест и сводка пресета")
    show.add_argument("name")
    show.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    apply = cmds.add_parser("apply", help="создать новую сессию из пресета")
    apply.add_argument("name")
    apply.add_argument("--workdir", metavar="DIR", help="папка проекта новой сессии (по умолчанию текущая)")
    apply.add_argument("--trust", action="store_true", help="применить импортированный (чужой) пресет")
    apply.add_argument("--overwrite", action="store_true", help="восстановить снимок файлов в непустую папку")
    apply.add_argument("--task", metavar="TEXT", help="новая задача — последним сообщением после префикса")
    apply.add_argument("--config", metavar="FILE", help="конфиг новой сессии (Desktop передаёт свой)")
    apply.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    exp = cmds.add_parser("export", help="выгрузить пресет в tar (с SHA256SUMS)")
    exp.add_argument("name")
    exp.add_argument("-o", "--output", required=True, metavar="FILE", help="путь к .tar")
    exp.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    imp = cmds.add_parser("import", help="загрузить пресет из tar (помечается imported_untrusted)")
    imp.add_argument("archive", metavar="FILE")
    imp.add_argument("--force", action="store_true", help="заменить пресет с тем же slug")
    imp.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    dele = cmds.add_parser("delete", help="удалить пресет")
    dele.add_argument("name")
    dele.add_argument("--json", action="store_true", help="один JSON-объект в stdout")


def _say(ctx: CliContext, text: str) -> None:
    print(sanitize_terminal_text(text, allow_newlines=True), file=ctx.stdout)


def _resolve(ctx: CliContext, args: argparse.Namespace, *, workdir: str | None, config: str | None):
    ns = copy.copy(args)
    ns.workdir, ns.config = workdir, config
    return ctx.resolve_config(ns)


def _session_dir(ctx: CliContext, args: argparse.Namespace, base: Path) -> Path:
    raw = args.from_session
    if raw is None:
        sid = ctx.newest_local(base)
        if not sid:
            raise _Usage("no_session", f"в {base} нет локальных сессий; укажите --from <session>")
        return base / sid
    candidate = Path(raw).expanduser()
    if ("/" in raw or raw.startswith(".")) and candidate.is_dir():
        return candidate.resolve()
    if not SESSION_ID.fullmatch(raw):
        raise _Usage("invalid_session", f"недопустимый id сессии: {raw!r}")
    return base / raw


class _Usage(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _read_desktop(path: str) -> Any:
    p = Path(path).expanduser()
    try:
        if p.stat().st_size > DESKTOP_FILE_MAX:
            raise _Usage("invalid_desktop", f"--desktop-json больше {DESKTOP_FILE_MAX} байт")
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise _Usage("invalid_desktop", f"--desktop-json не читается: {type(exc).__name__}") from None


def _layers_line(layers: dict[str, Any]) -> str:
    parts = []
    for name, spec in layers.items():
        if spec.get("included"):
            parts.append(f"{name}={spec['mode']}" if spec.get("mode") else name)
    return ", ".join(parts) or "-"


def handle_presets(args: argparse.Namespace, ctx: CliContext) -> int:
    from . import session_presets as sp

    as_json = bool(getattr(args, "json", False))
    cmd = args.presets_cmd
    try:
        if cmd == "save":
            cfg = _resolve(ctx, args, workdir=args.workdir, config=args.config)
            base = Path(cfg.session.dir)
            req = sp.SaveRequest(
                name=args.name, session_dir=_session_dir(ctx, args, base), cfg=cfg,
                workspace=Path(cfg.workspace.root), turn=args.at_turn,
                layers=sp.parse_layers(args.layers), conversation_mode=args.conversation,
                files_mode=args.files, desktop=_read_desktop(args.desktop_json) if args.desktop_json else None,
                approval=args.approval, phase=args.phase, force=args.force,
            )
            manifest = sp.save_preset(req)
            if as_json:
                ctx.emit({"ok": True, "preset": manifest}, ctx.stdout)
            else:
                _say(ctx, f"пресет сохранён: {manifest['slug']} (сессия {manifest['source']['session_id']}, "
                          f"ход {manifest['source']['turn']}; слои: {_layers_line(manifest['layers'])})")
            return EXIT_OK
        if cmd == "list":
            items = sp.list_presets()
            if as_json:
                ctx.emit({"presets": items, "root": str(sp.presets_root())}, ctx.stdout)
            elif not items:
                _say(ctx, f"пресетов нет ({sp.presets_root()})")
            else:
                for item in items:
                    if "error" in item:
                        _say(ctx, f"{item['slug']}  повреждён ({item['error']})")
                        continue
                    _say(ctx, f"{item['slug']}  {item['name']}  {item['created_at']}  {item['trust']}  "
                              f"{_layers_line(item['layers'])}")
            return EXIT_OK
        if cmd == "show":
            summary = sp.load_preset(args.name).summary()
            if as_json:
                ctx.emit(summary, ctx.stdout)
            else:
                stats = summary["stats"]
                _say(ctx, "\n".join([
                    f"пресет: {summary['name']} ({summary['slug']})",
                    f"создан: {summary['created_at']}; доверие: {summary['trust']}",
                    f"источник: сессия {summary['source']['session_id']}, ход {summary['source'].get('turn')}",
                    f"слои: {_layers_line(summary['layers'])}",
                    f"сообщений: {stats['messages']}; файлов в манифесте: {stats['files']}",
                ]))
            return EXIT_OK
        if cmd == "apply":
            workdir = Path(args.workdir).expanduser() if args.workdir else Path.cwd()
            if not workdir.is_dir():
                raise _Usage("workdir_missing", f"папка не найдена: {workdir}")
            cfg = _resolve(ctx, args, workdir=str(workdir), config=args.config)
            result = sp.apply_preset(
                args.name, workdir, sessions_dir=Path(cfg.session.dir), workspace=Path(cfg.workspace.root),
                trust_imported=args.trust, overwrite=args.overwrite, task=args.task,
            )
            payload = result.to_dict()
            if as_json:
                ctx.emit({"ok": True, **payload}, ctx.stdout)
                return EXIT_OK
            lines = [f"сессия: {result.session_id} (из пресета {result.slug}, сообщений {result.messages})"]
            files = result.files
            if files.get("mode") == "snapshot":
                lines.append(f"файлы: восстановлено {len(files.get('restored') or [])}")
            elif "matches" in files:
                if files["matches"]:
                    lines.append("файлы: совпадают с манифестом пресета")
                else:
                    for label, key in (("нет", "missing"), ("изменён", "changed"), ("лишний", "extra")):
                        for path in files.get(key) or []:
                            lines.append(f"файлы: {label}: {path}")
            profile = result.settings.get("llm_profile")
            if profile:
                lines.append(f"LLM-профиль пресета: {profile} (в чате: /model {profile})")
            lines.append("продолжить: " + " ".join(result.resume_command))
            _say(ctx, "\n".join(lines))
            return EXIT_OK
        if cmd == "export":
            info = sp.export_preset(args.name, Path(args.output))
            if as_json:
                ctx.emit({"ok": True, **info}, ctx.stdout)
            else:
                _say(ctx, f"экспортирован: {info['slug']} → {info['path']} (файлов {info['files']}, sha256 {info['sha256']})")
            return EXIT_OK
        if cmd == "import":
            manifest = sp.import_preset(Path(args.archive), force=args.force)
            if as_json:
                ctx.emit({"ok": True, "preset": manifest}, ctx.stdout)
            else:
                _say(ctx, f"импортирован: {manifest['slug']} ({sp.TRUST_IMPORTED_UNTRUSTED}); "
                          f"просмотрите `sqwidix presets show {manifest['slug']}` и примените с --trust")
            return EXIT_OK
        if cmd == "delete":
            slug = sp.delete_preset(args.name)
            if as_json:
                ctx.emit({"ok": True, "deleted": slug}, ctx.stdout)
            else:
                _say(ctx, f"пресет удалён: {slug}")
            return EXIT_OK
        raise _Usage("unknown_command", f"неизвестная подкоманда presets: {cmd!r}")
    except KeyboardInterrupt:
        print("прервано", file=ctx.stderr)
        return EXIT_INTERRUPTED
    except (sp.PresetError, _Usage) as exc:
        return _fail(ctx, as_json, exc.code, str(exc))
    except (OSError, ValueError) as exc:
        return _fail(ctx, as_json, "error", f"{type(exc).__name__}: {exc}")


# Typed Desktop error codes (`harness-app/src/shared/errors.ts::CORE_CLI_ERROR_CODES`) per core preset error.
_DESKTOP_CODES = {
    "not_found": "preset_not_found", "exists": "preset_exists",
    "untrusted_preset": "preset_untrusted", "untrusted_workdir": "preset_untrusted",
    "corrupt": "preset_invalid", "integrity": "preset_invalid", "unsafe_path": "preset_invalid",
    "unsafe_archive": "preset_invalid", "invalid_name": "preset_invalid", "secret_detected": "preset_invalid",
}


def _fail(ctx: CliContext, as_json: bool, code: str, message: str) -> int:
    safe = sanitize_terminal_text(redact(message), allow_newlines=False)
    if as_json:
        ctx.emit({"ok": False, "error": code, "code": _DESKTOP_CODES.get(code, "core_cli_usage"), "message": safe},
                 ctx.stdout)
    print(f"ошибка presets ({code}): {safe}", file=ctx.stderr)
    return EXIT_CONFLICT if code in ("exists", "integrity") else EXIT_USAGE


presets_plugin = CliPlugin(
    name="presets", register=register_presets, handler=handle_presets,
    needs_config=False, json_config_error=True,
)
