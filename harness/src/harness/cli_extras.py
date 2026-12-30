"""Local non-core CLI command plugins (`review`, `compare`, `plugins`, `recipe`, `acp`, `skills`, `config`, `code-search`, `trust`, `cycle`, `diagnostics`, `cron`)."""

from __future__ import annotations

import argparse
import json
import re
from copy import copy
from pathlib import Path
from typing import Any

from ._cycle_entry import add_cycle_parser, add_diagnostics_parser, run_artifact_command
from .cli_plugins import CliContext, CliPlugin
from .cli_presets import presets_plugin
from .config import CYCLE_PROFILES, Config, ConfigError
from .exit_codes import EXIT_INTERRUPTED, EXIT_OK, EXIT_UNAVAILABLE, EXIT_USAGE
from .project import resolve_config
from .safety import contains_secret
from .secret_paths import is_secret_path, is_vcs_or_config_path
from .session import SessionError
from .session_export_guard import (
    SessionExportGuardError,
    SourceChangedDuringRead,
    check_export_output,
    read_session_for_review,
    safe_write_export_text,
    select_newest_private_session,
    validate_session_id,
)
from .tui.chat_sessions import render_session_markdown


def _add_cycle_profile_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cycle-profile", choices=sorted(CYCLE_PROFILES), default=None,
        help="профиль цикла на этот запуск: simple (снапшот на шаг, /undo,/redo) "
             "или advanced (реестр циклов, ledger, rollback/rewind/export)",
    )
    parser.add_argument(
        "--work-profile", choices=("flash", "cardinal", "persistent", "crash_test"), default=None,
        help="профиль работы роя: flash, cardinal, persistent или crash_test",
    )
    parser.add_argument(
        "--standalone", action="store_true", default=False,
        help="запуск без сторонних плагинов (plugin_fallback standalone mode)",
    )


def _add_local_capability_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--network", choices=("denied", "gate"), default="denied",
        help="сеть для инструментов: по умолчанию запрещена, gate требует явного допуска",
    )
    parser.add_argument(
        "--trusted-command", action="append", default=[], metavar="NAME=SHA256",
        help="разрешить проектную команду, закрепив проверенный SHA-256",
    )
    parser.add_argument(
        "--trusted-mcp-file", metavar="FILE",
        help="явно доверенный внешний профиль MCP с правами 0600",
    )


def _resolve_with_json_error(args: argparse.Namespace, ctx: CliContext) -> Config | None:
    try:
        return ctx.resolve_config(args)
    except (ConfigError, OSError) as exc:
        print(f"ошибка конфигурации: {exc}", file=ctx.stderr)
        if getattr(args, "json", False):
            ctx.emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, ctx.stdout)
        return None


# ---- review -----------------------------------------------------------------

def _register_review(sub) -> None:
    from .review import CLIENT_IDS

    rev_p = sub.add_parser("review", help="Review: код разработчика и два независимых отзыва клиентов")
    rev_sub = rev_p.add_subparsers(dest="review_cmd", required=True)
    rev_start = rev_sub.add_parser("start", help="зарегистрировать код разработчика")
    rev_start.add_argument("--code-file", required=True)
    rev_fb = rev_sub.add_parser("feedback", help="отзыв клиента: like/dislike из JSON-файла")
    rev_fb.add_argument("--client", choices=CLIENT_IDS, required=True)
    rev_fb.add_argument("--items-file", required=True)
    rev_fb.add_argument("--key", default="", help="idempotency key повторной отправки")
    rev_int = rev_sub.add_parser("integrate", help="интегрировать отзывы обоих клиентов в улучшенную ревизию")
    rev_int.add_argument("--output", "-o", help="записать улучшенный код в файл")
    rev_show = rev_sub.add_parser("show", help="статус review; до интеграции --client показывает только свой отзыв")
    rev_show.add_argument("--client", choices=CLIENT_IDS)
    for sp in (rev_start, rev_fb, rev_int, rev_show):
        sp.add_argument("review_id")
        sp.add_argument("--state-dir", default=".harness-review", help="каталог review.jsonl / review.json")
        sp.add_argument("--json", action="store_true", help="одна JSON-квитанция в stdout")
    rev_session = rev_sub.add_parser("session", help="Открыть отчёт локальной сессии (Markdown)")
    rev_session.add_argument("session_id", nargs="?", help="Локальная сессия (по умолчанию самая новая)")
    rev_session.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    rev_session.add_argument("--config")
    rev_session.add_argument("-o", "--output", metavar="FILE", help="Сохранить отчёт в файл")
    rev_session.add_argument("--json", action="store_true", help="один JSON-объект в stdout (state + report)")


def _preprocess_review(argv: list[str]) -> list[str]:
    if (argv and argv[0] == "review"
            and (len(argv) == 1 or argv[1] not in {"start", "feedback", "integrate", "show", "session"})
            and (len(argv) == 1 or argv[1] not in {"-h", "--help"})):
        return [argv[0], "session", *argv[1:]]
    return argv


def _handle_review(args: argparse.Namespace, ctx: CliContext) -> int:
    if getattr(args, "review_cmd", None) != "session":
        from .review_cli import run_review

        return run_review(args, ctx.stdout, ctx.stderr)

    cfg = _resolve_with_json_error(args, ctx)
    if cfg is None:
        return EXIT_USAGE
    env = ctx.make_env(cfg)
    base = Path(cfg.session.dir)
    output = args.output

    def _guard_fail(exc: SessionExportGuardError) -> int:
        env.err(f"ошибка сессии: {exc}")
        code = EXIT_UNAVAILABLE if getattr(exc, "reason", "") == "directory" else EXIT_USAGE
        if args.json:
            ctx.emit({"type": "error", "message": str(exc), "exit_code": code}, env.stdout)
        return code

    try:
        sid = args.session_id
        if sid is not None:
            validate_session_id(sid)
        if output:
            check_export_output(
                output,
                protected_session=(base, sid) if sid is not None else None,
                create_parents=True,
            )
        if sid is None:
            sid = select_newest_private_session(base)
            if sid is None:
                env.err("нет сессий для отчёта; сначала `harness run`")
                if args.json:
                    ctx.emit({"type": "error", "message": "no_sessions", "exit_code": EXIT_USAGE}, env.stdout)
                return EXIT_USAGE
            if output:
                check_export_output(output, protected_session=(base, sid), create_parents=True)
        read = read_session_for_review(base, sid)
        if read.journal.changed_during_read:
            raise SourceChangedDuringRead()
        markdown = render_session_markdown(sid, read.journal.records, read.journal.skipped_lines)
    except SessionExportGuardError as exc:
        return _guard_fail(exc)
    if output:
        try:
            protected_files = [
                (read.journal.source_identity.st_dev, read.journal.source_identity.st_ino),
            ]
            if read.checkpoint_identity is not None:
                protected_files.append((read.checkpoint_identity.st_dev, read.checkpoint_identity.st_ino))
            safe_write_export_text(
                output,
                markdown,
                protected_session=(base, sid),
                protected_dir_identity=(
                    read.journal.session_dir_identity.st_dev,
                    read.journal.session_dir_identity.st_ino,
                ),
                protected_file_identities=protected_files,
                create_parents=True,
            )
        except SessionExportGuardError as exc:
            return _guard_fail(exc)
    if args.json:
        payload = {"type": "review", "session_id": sid, "state": read.state, "report": markdown}
        if output:
            payload["output"] = str(output)
        ctx.emit(payload, env.stdout)
        return EXIT_OK
    if output:
        env.out(f"отчёт сохранён в {output}")
    else:
        env.stdout.write(markdown if markdown.endswith("\n") else markdown + "\n")
        env.stdout.flush()
    return EXIT_OK


# ---- compare ----------------------------------------------------------------

def _register_compare(sub) -> None:
    cmp_p = sub.add_parser("compare", help="Сравнение моделей: прогоны одной задачи в изолированных workdir")
    cmp_p.add_argument("--task-file", metavar="FILE", help="Файл задачи (Markdown): один текст всем профилям")
    cmp_p.add_argument("--profile", action="append", default=[], metavar="NAME",
                       help="Сохранённый [profiles.<name>]; можно повторить для нескольких моделей")
    cmp_p.add_argument("--runs", type=int, default=1, metavar="N", help="Прогонов на профиль (по умолчанию 1)")
    cmp_p.add_argument("--out", metavar="DIR", help="Каталог отчёта compare.json/compare.md")
    cmp_p.add_argument("--keep", action="store_true", help="Оставить workdir и журналы сессий прогонов")
    cmp_p.add_argument("--allow-copy", action="store_true",
                       help="Разрешить копию не-git папки (diff через difflib, method=copy)")
    cmp_p.add_argument("--config")
    cmp_p.add_argument("--workdir", metavar="DIR", help="Основная рабочая папка проекта")
    cmp_p.add_argument("--json", action="store_true", help="Один JSON-объект отчёта в stdout")
    cmp_sub = cmp_p.add_subparsers(dest="compare_cmd")
    cmp_pick = cmp_sub.add_parser("pick", help="Вручную выбрать победителя прогона")
    cmp_pick.add_argument("run_id")
    cmp_pick.add_argument("--out", metavar="DIR", default=argparse.SUPPRESS,
                          help="Каталог отчёта (по умолчанию — последний compare)")
    cmp_pick.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                          help="Одна JSON-квитанция в stdout")


def _handle_compare(args: argparse.Namespace, ctx: CliContext) -> int:
    from . import compare as compare_impl

    if getattr(args, "compare_cmd", None) == "pick":
        try:
            receipt = compare_impl.pick_winner(compare_impl.resolve_out_dir(args.out), args.run_id)
        except (compare_impl.CompareError, OSError, ValueError) as exc:
            if args.json:
                ctx.emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, ctx.stdout)
            else:
                print(f"ошибка compare: {exc}", file=ctx.stderr)
            return EXIT_USAGE
        if args.json:
            ctx.emit(receipt, ctx.stdout)
        else:
            print(f"победитель: {receipt['winner']}", file=ctx.stdout)
            print(f"отчёт: {receipt['compare_md']}", file=ctx.stdout)
        return EXIT_OK

    cfg = _resolve_with_json_error(args, ctx)
    if cfg is None:
        return EXIT_USAGE
    env = ctx.make_env(cfg)
    try:
        report = compare_impl.run_compare(
            cfg,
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
            ctx.emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, env.stdout)
        else:
            env.err(f"ошибка compare: {exc}")
        return EXIT_USAGE
    if args.json:
        ctx.emit(report, env.stdout)
    else:
        env.out(compare_impl.format_summary(report, out_dir))
    return EXIT_OK


# ---- plugins ----------------------------------------------------------------

def _register_plugins(sub) -> None:
    from .extension_index import KINDS

    parser = sub.add_parser("plugins", help="Каталог расширений, правила проекта, поиск и установка")
    commands = parser.add_subparsers(dest="plugins_cmd", required=True)
    for name, help_text in (
        ("list", "Показать локальные расширения без сети"),
        ("inspect", "Манифест, совместимость и статус без запуска расширения"),
        ("enable", "Включить по идентификатору или маске (* и ?)"),
        ("disable", "Отключить по идентификатору или маске (* и ?)"),
        ("search", "Найти расширения в HTTPS-индексе"),
        ("install", "Установить данные из индекса или локального архива, без запуска"),
        ("uninstall", "Отключить пакет и убрать только его записи MCP"),
    ):
        command = commands.add_parser(name, help=help_text, allow_abbrev=False)
        command.add_argument("--workdir", metavar="DIR", help="Доверенная папка проекта")
        command.add_argument("--json", action="store_true", help="Один JSON-объект в stdout")
        if name in ("list", "inspect"):
            command.add_argument("--trusted-mcp-file", metavar="FILE", type=str,
                                 help="Явно выбранный внешний профиль 0600 вместо проектного mcp.json")
        if name in ("search", "install"):
            command.add_argument("--registry", metavar="HTTPS_URL", help="Адрес выбранного индекса")
            command.add_argument("--kind", choices=KINDS, help="Тип расширения в индексе")
        if name == "inspect":
            command.add_argument("--deep", action="store_true")
        if name == "search":
            command.add_argument("query", metavar="QUERY", help="Поиск по имени, описанию и тегам")
            command.add_argument("--limit", type=int, default=20, help="Число результатов (1..100)")
        elif name == "install":
            command.add_argument("name", metavar="NAME_OR_FILE", help="Имя из индекса или архив внутри проекта")
            command.add_argument("--scope", choices=("project", "global"), default="project")
            command.add_argument("--consent", metavar="CAPS", default="", help="Явное согласие через запятую")
            command.add_argument("--sha256", metavar="HEX", help="SHA-256 архива (для локального файла обязателен)")
            command.add_argument("--require-signature", action="store_true")
            command.add_argument("--signature", metavar="ED25519_HEX")
            command.add_argument("--public-key", metavar="ED25519_HEX")
            command.add_argument("--capability-ceiling", metavar="CAPS")
        elif name != "list":
            command.add_argument("name", metavar="ID" if name == "inspect" else "ID_OR_GLOB")


def _check_plugin_destination(root: Path, scope: str, kind: str, name: str) -> None:
    from .plugin_discovery import discover_plugins
    from .plugins import PLUGIN_ID_RE, PluginError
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


def _workspace_mcp_ledger(root: Path):
    from hashlib import sha256

    from .mcp_ledger import McpLedger

    directory = Path.home() / ".cache" / "sqwidix" / "plugin-ledgers"
    if any(p.is_symlink() for p in (directory, directory.parent, directory.parent.parent)):
        raise ValueError("unsafe plugin ledger directory")
    scope = sha256(str(root.resolve()).encode()).hexdigest()
    return McpLedger(directory / f"{scope}.json")


def _register_package_ledger(root: Path, path: Path, package) -> None:
    servers = {}
    if package.components.mcp:
        from .atomic_write import safe_open_read_bytes

        component = json.loads(safe_open_read_bytes(path, Path(package.components.mcp), max_bytes=1_048_576)[0])
        if not isinstance(component, dict):
            raise ValueError("invalid plugin MCP component")
        servers = component.get("mcpServers", component.get("servers", {}))
        if not isinstance(servers, dict):
            raise ValueError("invalid plugin MCP servers")
    ledger = _workspace_mcp_ledger(root)
    # Project user configuration stays authoritative and is never rewritten.
    # Reserve its server names without copying their settings or credentials.
    if (root / ".harness" / "mcp.json").is_file():
        from .atomic_write import safe_open_read_bytes

        data = safe_open_read_bytes(root, Path(".harness/mcp.json"), max_bytes=1_048_576)[0]
        user_config = json.loads(data)
        if isinstance(user_config, dict):
            user_servers = user_config.get("mcpServers", user_config.get("servers", {}))
            if isinstance(user_servers, dict):
                servers = {name: entry for name, entry in servers.items() if name not in user_servers}
    ledger.install_plugin(package.id, servers, extension_path=path)


def _plugin_market(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    from . import extension_index
    from .atomic_write import safe_open_read_bytes
    from .plugin_capabilities import parse_consent
    from .plugin_package import MAX_PACKAGE_BYTES, install_plugin_package, parse_plugin_package
    from .plugins import PLUGIN_ID_RE, PluginError
    from .plugins_store import workspace_root
    from .skills_marketplace import DEFAULT_REGISTRY_URL, require_sha256

    def index():
        url = args.registry if args.registry is not None else DEFAULT_REGISTRY_URL
        if (not url.startswith("https://") or "?" in url or "#" in url or contains_secret(url)):
            raise PluginError("index_url_invalid", "index_url_invalid")
        return extension_index.fetch_extension_index(url)

    if args.plugins_cmd == "search":
        if not 1 <= args.limit <= 100:
            raise PluginError("index_limit_invalid", "index_limit_invalid")
        matches = index().search(args.query, kind=args.kind, limit=args.limit)
        return {"plugins": [
            {"name": item.name, "kind": item.kind, "version": item.version, "engines": item.engines,
             "sha256": require_sha256(item) if item.sha256 is not None else None}
            for item in matches if PLUGIN_ID_RE.fullmatch(item.name) and not contains_secret(item.name)
            and item.engines.isprintable() and not item.name.startswith("builtin.")
        ]}
    root = workspace_root(root, trusted=True)
    consent = parse_consent(args.consent)
    signing = dict(require_signature=args.require_signature, signature=args.signature, public_key=args.public_key,
                   capability_ceiling=parse_consent(args.capability_ceiling) if args.capability_ceiling is not None else None)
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
        package = parse_plugin_package(data, expected_sha256=args.sha256, **signing)
        _check_plugin_destination(root, args.scope, "plugin", package.id)
        installed = install_plugin_package(data, expected_sha256=args.sha256, workspace=root,
                                           scope=args.scope, consent=consent, **signing)
        _register_package_ledger(root, installed.plugin_dir, package)
        return {"name": installed.id, "kind": "plugin", "scope": installed.scope, "version": installed.version,
                "sha256": installed.sha256, "path": str(installed.plugin_dir),
                "capabilities": list(installed.capabilities)}

    if any(value is not None and value is not False for value in signing.values()):
        raise PluginError("plugin_policy_requires_local_archive", "plugin_policy_requires_local_archive")
    if not PLUGIN_ID_RE.fullmatch(args.name) or contains_secret(args.name):
        raise PluginError("extension_name_invalid", "extension_name_invalid")
    catalog = index()
    entry = catalog.select(args.name, kind=args.kind)
    require_sha256(entry)
    _check_plugin_destination(root, args.scope, entry.kind, entry.name)
    result = extension_index.install_extension_entry(
        entry, registry_url=catalog.registry_url, workspace=root, scope=args.scope, consent=consent,
        expected_sha256=args.sha256,
    )
    if result.package is not None:
        _register_package_ledger(root, result.path, result.package)
    return {"name": result.name, "kind": result.kind, "scope": result.scope, "version": result.version,
            "sha256": result.sha256, "path": str(result.path),
            "capabilities": list(result.package.capabilities) if result.package else []}


def _handle_plugins(args: argparse.Namespace, ctx: CliContext) -> int:
    from .extension_index import ExtensionIndexError
    from .plugin_capabilities import CAPABILITIES, CapabilityError
    from .plugin_discovery import discover_plugins
    from .plugins import PluginError
    from .plugins_store import set_enabled
    from .skills_marketplace import MarketplaceError

    env = ctx.make_env(Config())
    cmd = args.plugins_cmd
    try:
        root = ctx.project_workdir(args)
        if cmd in {"search", "install"}:
            result = _plugin_market(args, root)
            if args.json:
                ctx.emit(result, env.stdout)
            elif cmd == "search":
                for match in result["plugins"]:
                    env.out(f"{match['name']}\t{match['kind']}\t{match['version'] or '-'}\t{match['engines'] or '*'}")
            else:
                env.out(f"Установлено: {result['name']} ({result['kind']}, {result['scope']}) → {result['path']}")
            return EXIT_OK
        if cmd == "uninstall":
            from .mcp_ledger import validate_plugin_id
            from .plugins_store import workspace_root

            root = workspace_root(root, trusted=True)
            validate_plugin_id(args.name)
            ledger = _workspace_mcp_ledger(root)
            if args.name not in ledger.load()["plugin_digests"]:
                raise PluginError("plugin_not_managed", "plugin_not_managed")
            set_enabled(root, args.name, enable=False)
            ledger.uninstall_plugin(args.name)
            if args.json:
                ctx.emit({"ok": True, "id": args.name, "enabled": False, "package_retained": True}, env.stdout)
            else:
                env.out(f"Пакет отключён: {args.name}; его записи MCP сняты, файлы сохранены.")
            return EXIT_OK
        if cmd in {"enable", "disable"}:
            on = cmd == "enable"
            set_enabled(root, args.name, enable=on)
            if args.json:
                ctx.emit({"ok": True, "pattern": args.name, "enabled": on}, env.stdout)
            else:
                env.out(("Включено: " if on else "Отключено: ") + args.name)
            return EXIT_OK
        profile = Path(args.trusted_mcp_file) if args.trusted_mcp_file else None
        catalog = discover_plugins(root, trusted_mcp_file=profile)
        if cmd == "inspect":
            item = catalog.inspect(args.name)
            if args.deep:
                item["ledger_hashes"] = _workspace_mcp_ledger(root).verify_startup_extension_hashes().to_dict()
            if args.json:
                ctx.emit(item, env.stdout)
            else:
                env.out(json.dumps(item, ensure_ascii=False, indent=2))
        else:
            items = [item.view(catalog.patterns) for item in catalog.entries]
            if args.json:
                ctx.emit({"plugins": items}, env.stdout)
            else:
                env.out("id\ttype\tenabled\tversion\tengines\tsha256\tpath\tsource")
                for item in items:
                    env.out("\t".join(str(value) for value in item.values()))
        return EXIT_OK
    except BrokenPipeError:
        raise
    except Exception as exc:  # noqa: BLE001
        code = "extension_error" if cmd in {"search", "install"} else "plugin_discovery_error"
        if (isinstance(exc, (PluginError, ExtensionIndexError, MarketplaceError))
                and isinstance(exc.code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", exc.code)):
            code = exc.code
        cause = exc if isinstance(exc, CapabilityError) else exc.__cause__
        missing = [c for c in CAPABILITIES if isinstance(cause, CapabilityError) and c in cause.missing]
        if args.json:
            ctx.emit({"ok": False, "error": code, **({"missing": missing} if missing else {})}, env.stdout)
        else:
            env.err(f"Ошибка расширений: {code}" + (": " + ", ".join(missing) if missing else ""))
        return EXIT_USAGE


# ---- recipe -----------------------------------------------------------------

def _register_recipe(sub) -> None:
    recipe = sub.add_parser("recipe", help="Локальные рецепты: проверка, подстановка, запуск и ссылка")
    commands = recipe.add_subparsers(dest="recipe_cmd", required=True)
    for name, help_text in (
        ("validate", "Проверить YAML/JSON и схему без запуска"),
        ("render", "Подставить параметры в текст задачи"),
        ("run", "Выполнить в доверенной папке текущим локальным профилем"),
        ("deeplink", "Выдать ссылку внутри рабочей папки, не выполняя рецепт"),
    ):
        command = commands.add_parser(name, help=help_text, allow_abbrev=False)
        command.set_defaults(json=False)
        command.add_argument("file", metavar="FILE")
        command.add_argument("--workdir", metavar="DIR", help="Папка проекта с рецептом")
        if name == "validate":
            command.add_argument("--json", action="store_true", help="Выдать результат проверки в JSON")
        else:
            command.add_argument("--param", action="append", default=[], metavar="NAME=VALUE",
                                 help="Один параметр рецепта; можно повторять")
        if name == "run":
            command.add_argument("--config", help="Конфиг хоста; для проверок требуется verification.allowlist")
            command.add_argument("--max-steps", type=int, metavar="N", help="Предел шагов на попытку (1..500)")
            command.add_argument("--max-seconds", type=int, metavar="N", help="Предел секунд на попытку (60..86400)")


def _handle_recipe(args: argparse.Namespace, ctx: CliContext) -> int:
    from . import recipes
    from .plugin_discovery import discover_plugins
    from .plugins import PluginError, PluginRegistry
    from .recipe_yaml import RecipeYamlError
    from .trust import TrustStore

    cmd = args.recipe_cmd
    if cmd == "run":
        cfg = _resolve_with_json_error(args, ctx)
        if cfg is None:
            return EXIT_USAGE
    else:
        cfg = Config()
    env = ctx.make_env(cfg)
    root = ctx.project_workdir(args).absolute()
    try:
        params = recipes.parse_params(getattr(args, "param", ()))
        if cmd == "deeplink":
            env.out(recipes.make_deeplink(root, args.file, params))
            return EXIT_OK
        if cmd in ("validate", "render") and not args.workdir and Path(args.file).is_absolute():
            if is_secret_path(args.file) or is_vcs_or_config_path(args.file):
                raise recipes.RecipeError("recipe_path_rejected")
            root = Path(args.file).parent
        recipe = recipes.load_recipe(root, args.file)
        if cmd == "validate":
            if args.json:
                ctx.emit({"ok": True, "version": recipe.version, "parameters": len(recipe.parameters),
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

        def attempt(prompt: str, run_cfg: Config) -> int:
            if prompt == "-":
                raise recipes.RecipeError("recipe_parameter_invalid")
            if recipe.extensions:
                recipes.validate_extensions(recipe, *extensions())
            child = copy(env)
            child.cfg = run_cfg
            child.args = env.parser.parse_args(["run", "--offline", "--ephemeral"])
            child.args.prompt = prompt
            child.args.mode = recipe.settings.permission_mode
            return ctx.cmd_run(child)

        registry, patterns = extensions()
        return recipes.run_recipe(
            recipe, params, env.cfg, registry=registry, patterns=patterns, runner=attempt,
            emit=lambda event: ctx.emit(event, env.stderr),
            max_steps=args.max_steps, max_seconds=args.max_seconds,
        )
    except (recipes.RecipeError, RecipeYamlError) as exc:
        if args.json:
            error = {"ok": False, "error": exc.code}
            if isinstance(exc, RecipeYamlError):
                error["line"] = exc.line
            ctx.emit(error, env.stdout)
        else:
            env.err(f"Ошибка рецепта: {exc}")
        return EXIT_USAGE


# ---- acp --------------------------------------------------------------------

_ACP_SERVER_HELP = (
    "ACP v1-сервер на stdio (initialize, session/*, session/request_permission, toolCallId)"
)


def _register_acp(sub) -> None:
    acp_p = sub.add_parser("acp", help=_ACP_SERVER_HELP, description=_ACP_SERVER_HELP)
    acp_p.add_argument("--config")
    acp_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    acp_p.add_argument("--mode", choices=("careful", "ultra"), default="careful")
    _add_cycle_profile_option(acp_p)
    _add_local_capability_options(acp_p)


def _handle_acp(args: argparse.Namespace, ctx: CliContext) -> int:
    from .acp import AcpServer
    from .acp_secrets import ClientSecretStore

    env = ctx.make_env(ctx.cfg)
    try:
        deps = ctx.default_deps(
            env.cfg,
            network_mode=getattr(args, "network", "denied"),
            ask_network=lambda *_: "deny",
            trusted_commands=ctx.trusted_command_hashes(getattr(args, "trusted_command", ())),
            mcp_file=getattr(args, "trusted_mcp_file", None),
        )
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    server = AcpServer(
        env.cfg, deps=deps, stdin=env.stdin, stdout=env.stdout,
        secrets=ClientSecretStore.from_environ(env.environ),
        approval_mode=getattr(args, "mode", "careful"),
    )
    return server.serve()


# ---- skills -----------------------------------------------------------------

def _register_skills(sub) -> None:
    skills_p = sub.add_parser("skills", help="Облачный маркетплейс скиллов: поиск, установка и список")
    skills_sub = skills_p.add_subparsers(dest="skills_cmd", required=True)
    sk_search = skills_sub.add_parser("search", help="Поиск скиллов в удалённом реестре")
    sk_search.add_argument("query", nargs="?", default="", help="Поисковый запрос")
    sk_search.add_argument("--registry", help="URL JSON-индекса реестра")
    sk_search.add_argument("--limit", type=int, default=20, help="Максимум результатов")
    sk_search.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    sk_install = skills_sub.add_parser("install", help="Скачать и установить скилл в локальный кэш")
    sk_install.add_argument("slug", help="Имя скилла из реестра")
    sk_install.add_argument("--registry", help="URL JSON-индекса реестра")
    sk_install.add_argument("--root", metavar="DIR", help="Каталог установки (по умолчанию ~/.cache/harness/skills)")
    sk_install.add_argument(
        "--target",
        choices=("harness", "claude", "codex", "antigravity", "hermes", "all"),
        default="harness",
        help="Целевой харнесс для установки скилла",
    )
    sk_install.add_argument(
        "--scope", choices=("project", "global"), default="global",
        help="Куда ставится скилл: project — .harness/skills рабочей папки проекта, global — кэш пользователя",
    )
    sk_install.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта (для --scope project)")
    sk_install.add_argument("--config", help="путь TOML-профиля (для --scope project)")
    sk_install.add_argument("--dry-run", action="store_true", help="Напечатать назначение и выйти: без сети и без записи")
    sk_install.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    sk_list = skills_sub.add_parser("list", help="Показать установленные скиллы")
    sk_list.add_argument("--root", metavar="DIR", help="Каталог скиллов")
    sk_list.add_argument(
        "--scope", choices=("project", "global"), default="global",
        help="Чей индекс показывать: project — рабочая папка проекта, global — кэш пользователя",
    )
    sk_list.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта (для --scope project)")
    sk_list.add_argument("--config", help="путь TOML-профиля (для --scope project)")
    sk_list.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    sk_sources = skills_sub.add_parser("sources", help="Источники реестра скиллов: add/list/remove")
    sk_sources_sub = sk_sources.add_subparsers(dest="sources_cmd", required=True)
    sk_src_add = sk_sources_sub.add_parser("add", help="Добавить источник реестра (HTTPS)")
    sk_src_add.add_argument("url", help="URL JSON-индекса источника")
    sk_src_add.add_argument("--name", required=True, metavar="SLUG", help="Короткое имя источника")
    sk_src_add.add_argument("--format", choices=("sqwidix", "claude"), default="sqwidix",
                            help="Формат индекса: sqwidix (по умолчанию) или claude")
    sk_src_add.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
    sk_src_list = sk_sources_sub.add_parser("list", help="Показать источники реестра")
    sk_src_list.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
    sk_src_remove = sk_sources_sub.add_parser("remove", help="Удалить источник реестра по имени")
    sk_src_remove.add_argument("name", metavar="SLUG", help="Имя источника")
    sk_src_remove.add_argument("--json", action="store_true", help="один JSON-объект в stdout")


def _handle_skills(args: argparse.Namespace, ctx: CliContext) -> int:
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

    stdout, stderr = ctx.stdout, ctx.stderr

    def _skills_workspace(ns: argparse.Namespace) -> Path:
        workdir = getattr(ns, "workdir", None) or str(Path.cwd())
        cfg = resolve_config(workdir, getattr(ns, "config", None))
        return Path(cfg.workspace.root)

    def _destinations_payload(plan) -> list[dict[str, str]]:
        return [
            {"target": d.target, "skill_dir": str(d.skill_dir), "index_file": str(d.index_file)}
            for d in plan.destinations
        ]

    try:
        if args.skills_cmd == "sources":
            if args.sources_cmd == "add":
                source = add_source(args.url, name=args.name, format=args.format)
                payload = {"source": source.public_dict(), "sources": [item.public_dict() for item in load_sources()]}
                if args.json:
                    ctx.emit(payload, stdout)
                else:
                    print(f"добавлен источник {source.name}: {source.public_dict()['url']} (format={source.format})", file=stdout)
                return EXIT_OK
            if args.sources_cmd == "list":
                items = load_sources()
                if args.json:
                    ctx.emit({"sources": [item.public_dict() for item in items]}, stdout)
                elif not items:
                    print("источники реестра не заданы", file=stdout)
                else:
                    for item in items:
                        state = "enabled" if item.enabled else "disabled"
                        print(f"{item.name}\t{item.format}\t{state}\t{item.public_dict()['url']}", file=stdout)
                return EXIT_OK
            if args.sources_cmd == "remove":
                removed = remove_source(args.name)
                remaining = [item.public_dict() for item in load_sources()]
                if args.json:
                    ctx.emit({"removed": removed.name, "sources": remaining}, stdout)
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
                    payload = search_sources(args.query, sources=configured, limit=args.limit).to_dict()
                else:
                    found = search_marketplace(args.query, registry_url=None, limit=args.limit)
                    payload = {"skills": [skill.to_dict() for skill in found]}
            if args.json:
                ctx.emit(payload, stdout)
            else:
                for item in payload["skills"]:
                    origin = item.get("source")
                    suffix = f" [{origin}:{item.get('format')}]" if origin else ""
                    print(f"{item['name']}: {item.get('description', '')}{suffix}", file=stdout)
                for conflict in payload.get("conflicts", []):
                    print(f"конфликт: {conflict['name']} — выбран {conflict['winner']}, пропущен {conflict['ignored']}", file=stdout)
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
            if not args.json:
                for line in plan.lines():
                    print(line, file=stdout)
            if getattr(args, "dry_run", False):
                if args.json:
                    ctx.emit({"dry_run": True, "name": plan.name, "scope": plan.scope,
                              "destinations": _destinations_payload(plan)}, stdout)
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
                ctx.emit({
                    "name": res.name, "skill_file": str(res.skill_file),
                    "index_file": str(res.index_file), "sha256": res.sha256,
                    "targets": list(res.targets), "installed_paths": [str(p) for p in res.installed_paths],
                    "scope": res.scope, "destinations": _destinations_payload(plan),
                }, stdout)
            else:
                print(f"установлен {res.name} -> {res.skill_dir}", file=stdout)
            return EXIT_OK
        if args.skills_cmd == "list":
            scope = getattr(args, "scope", "global")
            root = Path(args.root) if args.root else None
            workspace = _skills_workspace(args) if scope == "project" and root is None else None
            items = list_installed_skills(target_root=root, scope=scope, workspace=workspace)
            if args.json:
                ctx.emit({"skills": items, "scope": scope}, stdout)
            else:
                for item in items:
                    print(f"{item.get('name')}: {item.get('description', '')}", file=stdout)
            return EXIT_OK
    except SkillsSourcesError as exc:
        if args.json:
            ctx.emit({"type": "error", "message": str(exc)}, stdout)
        else:
            print(f"ошибка источников: {exc}", file=stderr)
        return EXIT_USAGE
    except MarketplaceError as exc:
        if args.json:
            ctx.emit({"type": "error", "message": str(exc)}, stdout)
        else:
            print(f"ошибка маркетплейса: {exc}", file=stderr)
        return EXIT_USAGE
    except (ConfigError, OSError) as exc:
        if getattr(args, "json", False):
            ctx.emit({"type": "error", "message": f"ошибка конфигурации: {exc}"}, stdout)
        else:
            print(f"ошибка конфигурации: {exc}", file=stderr)
        return EXIT_USAGE
    return EXIT_USAGE


# ---- config -----------------------------------------------------------------

def _register_config(sub) -> None:
    config_p = sub.add_parser("config", help="Эффективная конфигурация (секреты скрыты, без сети)")
    config_sub = config_p.add_subparsers(dest="config_cmd", required=True)
    cfg_dump = config_sub.add_parser("dump", help="Напечатать эффективный профиль (TOML или JSON)")
    cfg_dump.add_argument("--config")
    cfg_dump.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    cfg_dump.add_argument("--format", choices=("toml", "json"), default=None, help="по умолчанию toml")
    cfg_dump.add_argument("--json", action="store_true", help="то же, что --format json")
    cfg_dump.add_argument("--default", "--dump-default-config", dest="default_config", action="store_true",
                          help="только встроенные значения по умолчанию, без файла профиля")


def _handle_config(args: argparse.Namespace, ctx: CliContext) -> int:
    from . import config_dump

    default_only = getattr(args, "config_cmd", None) == "dump" and bool(getattr(args, "default_config", False))
    cfg = Config() if default_only else _resolve_with_json_error(args, ctx)
    if cfg is None:
        return EXIT_USAGE
    env = ctx.make_env(cfg)
    if getattr(args, "config_cmd", None) != "dump":
        env.err("ошибка: неизвестная подкоманда config")
        return EXIT_USAGE
    if args.json and args.format == "toml":
        env.err("ошибка: --json несовместим с --format toml")
        return EXIT_USAGE
    fmt = args.format or ("json" if args.json else "toml")
    text = config_dump.dump_json(cfg) if fmt == "json" else config_dump.dump_toml(cfg)
    env.stdout.write(text)
    env.stdout.flush()
    return EXIT_OK


# ---- code-search ------------------------------------------------------------

def _register_code_search(sub) -> None:
    cs_p = sub.add_parser("code-search", help="AST + BM25 поиск символов и функций в проекте")
    cs_p.add_argument("query", help="Поисковый запрос")
    cs_p.add_argument("--workdir", metavar="DIR", default=".", help="Рабочая папка проекта")
    cs_p.add_argument("--limit", type=int, default=10, help="Максимум результатов")
    cs_p.add_argument("--json", action="store_true", help="один JSON-объект в stdout")


def _handle_code_search(args: argparse.Namespace, ctx: CliContext) -> int:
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
        ctx.emit({"hits": payload}, ctx.stdout)
    else:
        for item in payload:
            sym = f" [{item['kind']} {item['symbol']}]" if item["symbol"] else ""
            print(f"{item['path']}:{item['line']}{sym} (score={item['score']})", file=ctx.stdout)
    return EXIT_OK


# ---- trust ------------------------------------------------------------------

def _register_trust(sub) -> None:
    trust_p = sub.add_parser("trust", help="Доверие рабочей папке для автономных режимов (goal/auto/spawn)")
    trust_sub = trust_p.add_subparsers(dest="trust_cmd", required=True)
    trust_allow = trust_sub.add_parser("allow", help="пометить папку доверенной (0600-хранилище)")
    trust_allow.add_argument("path", nargs="?", default=".", help="рабочая папка (по умолчанию текущая)")
    from .trust import add_trust_cli_flags
    add_trust_cli_flags(trust_allow)
    trust_allow.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
    trust_deny = trust_sub.add_parser("deny", help="снять отметку доверия")
    trust_deny.add_argument("path", nargs="?", default=".", help="рабочая папка (по умолчанию текущая)")
    trust_deny.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
    trust_list = trust_sub.add_parser("list", help="показать доверенные папки")
    trust_list.add_argument("--json", action="store_true", help="один JSON-объект в stdout")


def _handle_trust(args: argparse.Namespace, ctx: CliContext) -> int:
    from .trust import TrustStore, TrustStoreError, canonical_workspace, format_trust_discovery_summary, trust_allow_workspace
    from .terminal_sanitize import sanitize_terminal_text

    try:
        store = TrustStore()
        if args.trust_cmd == "list":
            entries = [str(path) for path in store.workspaces()]
            if args.json:
                ctx.emit({"store": str(store.path), "trusted": entries}, ctx.stdout)
            elif entries:
                for entry in entries:
                    print(entry, file=ctx.stdout)
            else:
                print(f"доверенных папок нет (хранилище: {store.path})", file=ctx.stdout)
            return EXIT_OK
        target = canonical_workspace(args.path)
        try:
            if args.trust_cmd == "allow":
                decision = trust_allow_workspace(
                    target, store=store, scope=args.scope,
                    interactive=bool(getattr(ctx.stdin, "isatty", lambda: False)()),
                    confirm=lambda prompt: ctx.input_fn(prompt).strip().casefold() in {"y", "yes", "да"},
                    approve=args.approve, no_approve=args.no_approve,
                )
                from dataclasses import asdict

                summary = sanitize_terminal_text(
                    format_trust_discovery_summary(decision.discovery), allow_newlines=True,
                ) if decision.discovery else ""
                if args.json:
                    ctx.emit({"discovery": summary, "allowed": decision.allowed, "trusted": decision.trusted,
                              "result": "allowed" if decision.allowed else "declined",
                              "store": str(store.path), "workspace": str(target),
                              "scope": decision.scope, "target": str(decision.target) if decision.target else None,
                              "reason": decision.reason}, ctx.stdout)
                else:
                    if summary:
                        print(summary, file=ctx.stdout)
                    message = decision.reason or f"доверенная папка: {decision.target}"
                    print(sanitize_terminal_text(message, allow_newlines=True), file=ctx.stdout)
                return EXIT_OK if decision.allowed else EXIT_USAGE
            else:
                result = "removed" if store.untrust(target) else "absent"
        except TrustStoreError as exc:
            print(f"ошибка: {exc}", file=ctx.stderr)
            return EXIT_USAGE
        payload = {"store": str(store.path), "workspace": str(target), "result": result}
        if args.json:
            ctx.emit(payload, ctx.stdout)
        elif result == "allowed":
            print(f"доверенная папка: {target} (хранилище: {store.path})", file=ctx.stdout)
        elif result == "removed":
            print(f"отметка доверия снята: {target}", file=ctx.stdout)
        else:
            print(f"папка не была помечена: {target}", file=ctx.stdout)
        return EXIT_OK
    except KeyboardInterrupt:
        print("прервано", file=ctx.stderr)
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        return EXIT_OK


# ---- cron -------------------------------------------------------------------

def _add_cron_common_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    state_default: Any = argparse.SUPPRESS if suppress_defaults else None
    json_default: Any = argparse.SUPPRESS if suppress_defaults else False
    parser.add_argument(
        "--state-dir", metavar="DIR", default=state_default,
        help="Каталог состояния cron (по умолчанию ~/.sqwidix/cron или SQWIDIX_CRON_DIR)",
    )
    parser.add_argument(
        "--json", action="store_true", default=json_default,
        help="Один JSON-объект в stdout",
    )


def _register_cron(sub) -> None:
    cron_p = sub.add_parser("cron", help="Локальный планировщик задач (off по умолчанию, RFC 5545, A20)")
    _add_cron_common_options(cron_p, suppress_defaults=False)
    cron_sub = cron_p.add_subparsers(dest="cron_cmd", required=True)

    sp_status = cron_sub.add_parser("status", help="Статус планировщика и число зарегистрированных задач")
    _add_cron_common_options(sp_status, suppress_defaults=True)

    sp_en_sched = cron_sub.add_parser("enable-scheduler", help="Включить глобальный флаг планировщика")
    _add_cron_common_options(sp_en_sched, suppress_defaults=True)

    sp_dis_sched = cron_sub.add_parser("disable-scheduler", help="Выключить глобальный флаг планировщика")
    _add_cron_common_options(sp_dis_sched, suppress_defaults=True)

    sp_add = cron_sub.add_parser("add", help="Добавить или обновить задание (выключено без --enabled)")
    sp_add.add_argument("job_id", help="Идентификатор задания [A-Za-z0-9][A-Za-z0-9_-]{0,63}")
    sp_add.add_argument("--rrule", required=True, help="Правило RFC 5545 (FREQ=DAILY | FREQ=WEEKLY[;BYDAY=...])")
    sp_add.add_argument("--tz", "--tzid", dest="tzid", required=True, metavar="TZID", help="IANA часовой пояс")
    sp_add.add_argument("--at", default=None, metavar="HH:MM", help="Локальное время запуска HH:MM (по умолчанию 09:00)")
    sp_add.add_argument("--seconds", type=int, default=None, metavar="N", help="Бюджет A20: максимум секунд (> 0)")
    sp_add.add_argument("--steps", type=int, default=None, metavar="N", help="Бюджет A20: максимум шагов (> 0)")
    sp_add.add_argument("--catch-up", default="none", metavar="none|latest|all", help="Политика догоняния (none|latest|all)")
    sp_add.add_argument("--delivery", default="local", metavar="local|telegram|both", help="Канал доставки (local|telegram|both)")
    sp_add.add_argument("--prompt", default="", metavar="TEXT", help="Текст задачи без секретов")
    sp_add.add_argument("--telegram-key-file", default=None, metavar="FILE", help="Файл 0600 с ключами Telegram")
    sp_add.add_argument("--enabled", action="store_true", default=False, help="Сразу включить задание (по умолчанию off)")
    _add_cron_common_options(sp_add, suppress_defaults=True)

    sp_list = cron_sub.add_parser("list", help="Список заданий планировщика")
    sp_list.add_argument("--enabled-only", action="store_true", default=False, help="Показать только включённые задания")
    _add_cron_common_options(sp_list, suppress_defaults=True)

    sp_enable = cron_sub.add_parser("enable", help="Включить конкретное задание")
    sp_enable.add_argument("job_id")
    _add_cron_common_options(sp_enable, suppress_defaults=True)

    sp_disable = cron_sub.add_parser("disable", help="Выключить конкретное задание")
    sp_disable.add_argument("job_id")
    _add_cron_common_options(sp_disable, suppress_defaults=True)

    sp_validate = cron_sub.add_parser("validate", help="Строгая оффлайн-проверка JSON черновика без активации")
    val_group = sp_validate.add_mutually_exclusive_group(required=True)
    val_group.add_argument("--json-input", metavar="STR", help="JSON-строка черновика")
    val_group.add_argument("--file", metavar="PATH", help="Путь к JSON-файлу черновика")
    _add_cron_common_options(sp_validate, suppress_defaults=True)

    sp_tick = cron_sub.add_parser("tick", help="Выполнить единичный тик планировщика")
    sp_tick.add_argument("--now", default=None, metavar="ISO8601", help="Текущее UTC/aware время для тика")
    _add_cron_common_options(sp_tick, suppress_defaults=True)

    sp_history = cron_sub.add_parser("history", help="История запусков планировщика")
    sp_history.add_argument("job_id", nargs="?", default=None, help="Необязательный фильтр по job_id")
    sp_history.add_argument("--limit", type=int, default=50, metavar="N", help="Максимум записей (по умолчанию 50)")
    _add_cron_common_options(sp_history, suppress_defaults=True)


def _resolve_cron_state_dir(args: argparse.Namespace, ctx: CliContext) -> Path:
    import os

    raw = getattr(args, "state_dir", None)
    if raw:
        return Path(raw).expanduser()
    environ = ctx.environ if ctx.environ is not None else os.environ
    env_dir = environ.get("SQWIDIX_CRON_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".sqwidix" / "cron"


def _read_cron_draft_bytes(file_path: str) -> bytes:
    import errno
    import os
    import stat
    from .cron_store import CronStoreError, CronSymlinkError

    path = Path(file_path)
    if path.is_symlink():
        raise CronSymlinkError(errno.ELOOP, f"refusing symlink draft file: {path}")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CronSymlinkError(errno.ELOOP, f"refusing symlink draft file: {path}") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise CronStoreError(f"refusing non-regular draft file: {path}")
        max_bytes = 1024 * 1024
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise CronStoreError("cron draft file exceeds 1 MiB limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _handle_cron(args: argparse.Namespace, ctx: CliContext) -> int:
    from datetime import datetime, timezone
    from .cron_runner import run_cron_tick
    from .cron_schedule import CronValidationError, parse_cron_json, parse_cron_spec
    from .cron_store import (
        VALID_DELIVERY_CHANNELS,
        CronStore,
        CronStoreError,
        normalize_utc_timestamp,
        validate_job_id,
    )
    from .safety import redact

    as_json = bool(getattr(args, "json", False))
    cmd = getattr(args, "cron_cmd", None)

    try:
        if cmd == "validate":
            if getattr(args, "json_input", None) is not None:
                raw_payload: str | bytes = args.json_input
            else:
                raw_payload = _read_cron_draft_bytes(args.file)
            spec = parse_cron_json(raw_payload)
            if as_json:
                ctx.emit({"ok": True, "valid": True, "spec": spec.to_dict()}, ctx.stdout)
            else:
                print(
                    f"черновик cron корректен (rrule={spec.rrule}, tzid={spec.tzid}, at={spec.at}, enabled={spec.enabled})",
                    file=ctx.stdout,
                )
            return EXIT_OK

        state_dir = _resolve_cron_state_dir(args, ctx)
        store = CronStore(state_dir)

        if cmd == "status":
            scheduler_enabled = store.is_scheduler_enabled()
            jobs = store.list_jobs()
            enabled_count = sum(1 for item in jobs if item.enabled)
            payload = {
                "scheduler_enabled": scheduler_enabled,
                "jobs_count": len(jobs),
                "enabled_jobs_count": enabled_count,
                "state_dir": str(store.state_dir),
            }
            if as_json:
                ctx.emit(payload, ctx.stdout)
            else:
                print(
                    f"scheduler_enabled={scheduler_enabled} jobs={len(jobs)} "
                    f"enabled={enabled_count} state_dir={store.state_dir}",
                    file=ctx.stdout,
                )
            return EXIT_OK

        if cmd in ("enable-scheduler", "disable-scheduler"):
            target_enabled = cmd == "enable-scheduler"
            actual = store.set_scheduler_enabled(target_enabled)
            payload = {"ok": True, "scheduler_enabled": actual, "state_dir": str(store.state_dir)}
            if as_json:
                ctx.emit(payload, ctx.stdout)
            else:
                print("планировщик включён" if actual else "планировщик выключен", file=ctx.stdout)
            return EXIT_OK

        if cmd == "add":
            valid_id = validate_job_id(args.job_id)
            if args.delivery not in VALID_DELIVERY_CHANNELS:
                raise CronValidationError("delivery.invalid")
            budget: dict[str, int] = {}
            if args.seconds is not None:
                budget["seconds"] = args.seconds
            if args.steps is not None:
                budget["steps"] = args.steps
            spec_input: dict[str, Any] = {
                "enabled": bool(args.enabled),
                "rrule": args.rrule,
                "tzid": args.tzid,
                "budget": budget,
                "catch_up": args.catch_up,
                "delivery": "local" if args.delivery == "both" else args.delivery,
            }
            if args.at is not None:
                spec_input["at"] = args.at
            spec = parse_cron_spec(spec_input)
            saved = store.save_job(
                {
                    "job_id": valid_id,
                    "enabled": spec.enabled,
                    "rrule": spec.rrule,
                    "timezone": spec.tzid,
                    "at": spec.at,
                    "catch_up": spec.catch_up,
                    "delivery": args.delivery,
                    "prompt": args.prompt,
                    "telegram_key_file": args.telegram_key_file,
                    "seconds": spec.budget.seconds,
                    "steps": spec.budget.steps,
                }
            )
            if as_json:
                ctx.emit({"ok": True, "job": saved.to_dict()}, ctx.stdout)
            else:
                print(
                    f"сохранено задание {saved.job_id} "
                    f"(enabled={saved.enabled}, rrule={saved.rrule}, tz={saved.timezone}, at={saved.at})",
                    file=ctx.stdout,
                )
            return EXIT_OK

        if cmd == "list":
            jobs = store.list_jobs(enabled_only=bool(getattr(args, "enabled_only", False)))
            if as_json:
                ctx.emit(
                    {
                        "jobs": [item.to_dict() for item in jobs],
                        "count": len(jobs),
                        "scheduler_enabled": store.is_scheduler_enabled(),
                    },
                    ctx.stdout,
                )
            elif not jobs:
                print("заданий нет", file=ctx.stdout)
            else:
                for item in jobs:
                    print(
                        f"{item.job_id}\tenabled={item.enabled}\t{item.rrule}\t"
                        f"{item.timezone}\tat={item.at}\tcatch_up={item.catch_up}\tdelivery={item.delivery}",
                        file=ctx.stdout,
                    )
            return EXIT_OK

        if cmd in ("enable", "disable"):
            updated = store.set_job_enabled(args.job_id, cmd == "enable")
            if as_json:
                ctx.emit({"ok": True, "job": updated.to_dict()}, ctx.stdout)
            else:
                print(f"{updated.job_id}: enabled={updated.enabled}", file=ctx.stdout)
            return EXIT_OK

        if cmd == "tick":
            now_dt: datetime | None = None
            if args.now is not None:
                canonical_now = normalize_utc_timestamp(args.now)
                if canonical_now.endswith("Z"):
                    canonical_now = canonical_now[:-1] + "+00:00"
                now_dt = datetime.fromisoformat(canonical_now).astimezone(timezone.utc)
            report = run_cron_tick(store, now_utc=now_dt, run_startup_recovery=True)
            if as_json:
                ctx.emit(report.to_dict(), ctx.stdout)
            else:
                print(
                    f"tick: scheduler_enabled={report.scheduler_enabled} "
                    f"executed={len(report.executed)} skipped_disabled={len(report.skipped_disabled)} "
                    f"skipped_claimed={len(report.skipped_claimed)} errors={len(report.errors)}",
                    file=ctx.stdout,
                )
            return EXIT_OK

        if cmd == "history":
            entries = store.list_history(args.job_id, limit=args.limit)
            if as_json:
                ctx.emit(
                    {
                        "entries": [entry.to_dict() for entry in entries],
                        "count": len(entries),
                        "job_id": args.job_id,
                    },
                    ctx.stdout,
                )
            elif not entries:
                print("история запусков пуста", file=ctx.stdout)
            else:
                for entry in entries:
                    print(
                        f"{entry.scheduled_at_utc}\t{entry.job_id}\t{entry.status}\t"
                        f"delivery={entry.delivery_status or '-'}\t{entry.summary}",
                        file=ctx.stdout,
                    )
            return EXIT_OK

        raise CronStoreError(f"неизвестная подкоманда cron: {cmd!r}")
    except CronValidationError as exc:
        if as_json:
            ctx.emit(
                {
                    "ok": False,
                    **({"valid": False} if cmd == "validate" else {}),
                    "issues": list(exc.issues),
                    "error": str(exc),
                },
                ctx.stdout,
            )
        print(f"ошибка cron: {exc}", file=ctx.stderr)
        return EXIT_USAGE
    except (CronStoreError, OSError, ValueError) as exc:
        safe_msg = redact(str(exc))
        if as_json:
            ctx.emit(
                {
                    "ok": False,
                    **({"valid": False} if cmd == "validate" else {}),
                    "error": safe_msg,
                },
                ctx.stdout,
            )
        print(f"ошибка cron: {safe_msg}", file=ctx.stderr)
        return EXIT_USAGE


# ---- hooks ------------------------------------------------------------------


def add_hooks_parser(sub: argparse._SubParsersAction) -> None:
    """H08-S01-01: Register `sqwidix hooks doctor` and `sqwidix hooks disable --broken`."""
    hooks_p = sub.add_parser("hooks", help="Диагностика и управление проектными хуками (.harness/hooks.json)")
    hooks_sub = hooks_p.add_subparsers(dest="hooks_cmd", required=True)

    doc_p = hooks_sub.add_parser("doctor", help="Проверить определения хуков без запуска (показать ключи v1:... и проблемы)")
    doc_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта (по умолчанию текущая)")
    doc_p.add_argument("--file", metavar="FILE", help="Явный путь к hooks.json вместо <workdir>/.harness/hooks.json")
    doc_p.add_argument("--json", action="store_true", help="Один JSON-объект отчёта в stdout")

    dis_p = hooks_sub.add_parser("disable", help="Отключить сломанные хуки (--broken) или конкретный хук по ключу (--key)")
    mode = dis_p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--broken", action="store_true", help="Отключить все активные сломанные хуки в hooks.json")
    mode.add_argument("--key", metavar="HOOK_KEY", help="Отключить конкретный хук по ключу v1:<Event>:<matcher>:<hash16>")
    dis_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта (по умолчанию текущая)")
    dis_p.add_argument("--file", metavar="FILE", help="Явный путь к hooks.json вместо <workdir>/.harness/hooks.json")
    dis_p.add_argument("--dry-run", action="store_true", help="Показать изменения без записи в hooks.json")
    dis_p.add_argument("--json", action="store_true", help="Один JSON-объект отчёта в stdout")


def _handle_hooks(args: argparse.Namespace, ctx: CliContext) -> int:
    from .hooks import (
        default_hooks_config_path,
        diagnose_hooks_config,
        disable_broken_hooks,
        disable_hook_by_key,
    )
    from .safety import redact

    as_json = bool(getattr(args, "json", False))
    cmd = getattr(args, "hooks_cmd", None)
    try:
        workdir = ctx.project_workdir(args)
        hooks_path = Path(args.file) if getattr(args, "file", None) else default_hooks_config_path(workdir)
        if cmd == "doctor":
            report = diagnose_hooks_config(hooks_path, workdir=workdir)
            if as_json:
                ctx.emit(report, ctx.stdout)
            elif not report["exists"]:
                print(f"hooks.json не найден: {report['hooks_path']}", file=ctx.stdout)
            else:
                for item in report["hooks"]:
                    issues_str = ", ".join(item["issues"]) if item["issues"] else "-"
                    print(
                        f"{item['status']}\t{item['key']}\t{item['name']}\t{issues_str}",
                        file=ctx.stdout,
                    )
                print(
                    f"итого: total={report['total']} ok={report['healthy_count']} "
                    f"broken={report['broken_count']} disabled={report['disabled_count']}",
                    file=ctx.stdout,
                )
            return EXIT_OK if report["ok"] else EXIT_USAGE

        if cmd == "disable":
            dry_run = bool(getattr(args, "dry_run", False))
            if getattr(args, "broken", False):
                report = disable_broken_hooks(hooks_path, workdir=workdir, dry_run=dry_run)
            else:
                report = disable_hook_by_key(hooks_path, str(args.key), workdir=workdir, dry_run=dry_run)
            if as_json:
                ctx.emit(report, ctx.stdout)
            elif report["disabled_count"] == 0:
                print("нет хуков для отключения", file=ctx.stdout)
            else:
                verb = "будут отключены" if dry_run else "отключены"
                print(f"{verb} ({report['disabled_count']}): " + ", ".join(report["disabled_keys"]), file=ctx.stdout)
            return EXIT_OK

        raise ValueError(f"неизвестная подкоманда hooks: {cmd!r}")
    except (FileNotFoundError, KeyError, OSError, ValueError, json.JSONDecodeError) as exc:
        safe_msg = redact(str(exc))
        if as_json:
            ctx.emit({"ok": False, "error": safe_msg}, ctx.stdout)
        print(f"ошибка hooks: {safe_msg}", file=ctx.stderr)
        return EXIT_USAGE


# ---- cycle & diagnostics ----------------------------------------------------

def _handle_artifact(args: argparse.Namespace, ctx: CliContext) -> int:
    return run_artifact_command(args, ctx.stdout, ctx.stderr)


review_plugin = CliPlugin(
    name="review", register=_register_review, handler=_handle_review,
    needs_config=False, json_config_error=True, preprocess_argv=_preprocess_review,
)
compare_plugin = CliPlugin(
    name="compare", register=_register_compare, handler=_handle_compare,
    needs_config=False, json_config_error=True,
)
plugins_plugin = CliPlugin(
    name="plugins", register=_register_plugins, handler=_handle_plugins,
    needs_config=False,
)
recipe_plugin = CliPlugin(
    name="recipe", register=_register_recipe, handler=_handle_recipe,
    needs_config=False,
)
acp_plugin = CliPlugin(
    name="acp", register=_register_acp, handler=_handle_acp,
    internal=True, help_text=_ACP_SERVER_HELP,
)
skills_plugin = CliPlugin(
    name="skills", register=_register_skills, handler=_handle_skills,
    needs_config=False,
)
config_plugin = CliPlugin(
    name="config", register=_register_config, handler=_handle_config,
    needs_config=False,
)
code_search_plugin = CliPlugin(
    name="code-search", register=_register_code_search, handler=_handle_code_search,
    needs_config=False,
)
trust_plugin = CliPlugin(
    name="trust", register=_register_trust, handler=_handle_trust,
    needs_config=False,
)
cycle_plugin = CliPlugin(
    name="cycle", register=add_cycle_parser, handler=_handle_artifact,
    internal=True, help_text="Артефакты и управление локальными циклами",
    needs_config=False,
)
diagnostics_plugin = CliPlugin(
    name="diagnostics", register=add_diagnostics_parser, handler=_handle_artifact,
    internal=True, help_text="Очищенные локальные диагностические данные",
    needs_config=False,
)
cron_plugin = CliPlugin(
    name="cron", register=_register_cron, handler=_handle_cron,
    needs_config=False,
)
hooks_plugin = CliPlugin(
    name="hooks", register=add_hooks_parser, handler=_handle_hooks,
    needs_config=False,
)

PLUGINS: tuple[CliPlugin, ...] = (
    review_plugin,
    compare_plugin,
    plugins_plugin,
    recipe_plugin,
    acp_plugin,
    skills_plugin,
    config_plugin,
    code_search_plugin,
    trust_plugin,
    cycle_plugin,
    diagnostics_plugin,
    cron_plugin,
    hooks_plugin,
    presets_plugin,
)
