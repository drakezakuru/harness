"""Argument definitions for the Sqwidix terminal commands."""

from __future__ import annotations

import argparse

from . import __version__, plan_ingest
from .check_catalog import CHECK_PRESETS
from .config import CYCLE_PROFILES, ModelConfig
from .intake import INTAKE_MODES
from .modes import MODE_PHASE_ALIASES
from .safety import APPROVAL_MODES, SELECTABLE_CHAT_MODES
from ._cycle_entry import add_cycle_parsers as _add_cycle_parsers

# S137-27: everyday commands stay in the main help; infrastructure surfaces are
# grouped into a separate section (and still parse/run exactly as before).
INTERNAL_COMMANDS: tuple[tuple[str, str], ...] = (
    ("cycle", "Артефакты и управление локальными циклами"),
    ("diagnostics", "Очищенные локальные диагностические данные"),
    ("desktop-workspace", "Служебный мост рабочей папки для десктопа"),
    ("sidecar", "Долгоживущий duplex stdio JSONL sidecar"),
    ("parity", "Типизированные действия владельца (как у десктопа)"),
    ("desktop-resources", "Лимиты ресурсов десктопа (show/set)"),
    ("execution-policy", "Политика исполнения и модели (show/models/set)"),
    ("acp", "ACP-сервер на stdio (Agent Client Protocol)"),
)
_INTERNAL_NAMES = frozenset(name for name, _ in INTERNAL_COMMANDS)


class SqwidixParser(argparse.ArgumentParser):
    """Top-level parser whose help groups internal command surfaces (S137-27)."""

    def format_help(self) -> str:
        text = super().format_help().rstrip()
        width = max(len(name) for name, _ in INTERNAL_COMMANDS)
        lines = [text, "", "внутренние команды (служебные, работают как раньше):"]
        lines.extend(f"  {name.ljust(width)}  {description}" for name, description in INTERNAL_COMMANDS)
        return "\n".join(lines) + "\n"

    def format_usage(self) -> str:
        return super().format_usage()


def _hide_internal_from_help(sub: argparse._SubParsersAction) -> None:
    actions = getattr(sub, "_choices_actions", [])
    for action in list(actions):
        if getattr(action, "dest", None) in _INTERNAL_NAMES:
            actions.remove(action)


def _add_ssh(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--key-file")
    sp.add_argument("--known-hosts")


def _add_review_parser(sub) -> None:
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


def _add_compare_parser(sub) -> None:
    """S137-05: Arena-lite — N прогонов одной задачи по сохранённым [profiles.<name>]."""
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
    # SUPPRESS: `compare --out D pick id` и `compare pick id --out D` читают один и тот же dest.
    cmp_pick.add_argument("--out", metavar="DIR", default=argparse.SUPPRESS,
                          help="Каталог отчёта (по умолчанию — последний compare)")
    cmp_pick.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                          help="Одна JSON-квитанция в stdout")


def _add_plugins_parser(sub) -> None:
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
        if name == "search":
            command.add_argument("query", metavar="QUERY", help="Поиск по имени, описанию и тегам")
            command.add_argument("--limit", type=int, default=20, help="Число результатов (1..100)")
        elif name == "install":
            command.add_argument("name", metavar="NAME_OR_FILE", help="Имя из индекса или архив внутри проекта")
            command.add_argument("--scope", choices=("project", "global"), default="project")
            command.add_argument("--consent", metavar="CAPS", default="", help="Явное согласие через запятую")
            command.add_argument("--sha256", metavar="HEX", help="SHA-256 архива (для локального файла обязателен)")
        elif name != "list":
            command.add_argument("name", metavar="ID" if name == "inspect" else "ID_OR_GLOB")


def _add_recipe_parser(sub) -> None:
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


def _add_cycle_profile_option(parser: argparse.ArgumentParser) -> None:
    """S133-13: per-run override of `[cycle] profile`; the config stays the default."""
    parser.add_argument("--cycle-profile", choices=sorted(CYCLE_PROFILES), default=None,
                        help="профиль цикла на этот запуск: simple (снапшот на шаг, /undo,/redo) "
                             "или advanced (реестр циклов, ledger, rollback/rewind/export)")


def _add_local_capability_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--network", choices=("denied", "gate"), default="denied",
                        help="сеть для инструментов: по умолчанию запрещена, gate требует явного допуска")
    parser.add_argument("--trusted-command", action="append", default=[], metavar="NAME=SHA256",
                        help="разрешить проектную команду, закрепив проверенный SHA-256")
    parser.add_argument("--trusted-mcp-file", metavar="FILE", help="явно доверенный внешний профиль MCP с правами 0600")


def _build_parser() -> argparse.ArgumentParser:
    parser = SqwidixParser(
        prog="sqwidix",
        description="Агентское ядро: интерактивный терминал — sqwidix chat, headless CLI — sqwidix run.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--dump-default-config", action="store_true",
                        help="напечатать конфигурацию по умолчанию (секретов нет) и выйти")
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")
    _add_review_parser(sub)
    _add_compare_parser(sub)
    _add_recipe_parser(sub)
    _add_plugins_parser(sub)
    _add_cycle_parsers(sub)
    sub.add_parser("desktop-workspace")

    # 1. harness run
    run_p = sub.add_parser("run", help="Запустить или возобновить задачу (headless; `-` или пусто — промпт из stdin)")
    run_p.add_argument("prompt", nargs="?", help="Текст задачи; `-` или отсутствие — читать stdin")
    run_p.add_argument("--resume", metavar="SESSION", help="Локальная сессия или UUID серверной задачи")
    run_p.add_argument("--config")
    run_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта: harness.toml и сессии берутся из неё")
    run_p.add_argument("--json", action="store_true", help="stdout — только JSONL-события (codex-совместимо), диагностика в stderr")
    run_p.add_argument("--output-format", choices=("text", "json", "jsonl"), default="text",
                       help="text — обычный вывод; json — один финальный JSON-объект; jsonl — как --json")
    run_p.add_argument("--ephemeral", action="store_true",
                       help="не писать сессию, чекпоинт и handoff на диск (CI/корпус)")
    run_p.add_argument("-o", "--output-last-message", metavar="FILE", help="записать последнее сообщение агента в файл")
    run_p.add_argument("--offline", action="store_true", help="локальный тестовый режим без сервера (явно)")
    run_p.add_argument("--non-interactive", action="store_true",
                       help="локальный запуск без вопросов и подтверждений с сохранением текущих прав")
    run_p.add_argument("--detach", action="store_true", help="создать серверную задачу и выйти, не дожидаясь результата")
    run_p.add_argument("--command-id", help="UUID команды создания: тот же запрос после неизвестного исхода")
    run_p.add_argument("--poll-interval", type=float, default=1.0, metavar="SECONDS", help="период опроса журнала событий")
    run_p.add_argument("--role", default=None)
    run_p.add_argument("--mode", choices=sorted(APPROVAL_MODES | frozenset(MODE_PHASE_ALIASES)), default=None,
                       help="режим подтверждений (по умолчанию careful) или фаза: plan|architect (только чтение и plan-файл), build|act")
    run_p.add_argument("--goal", metavar="OBJECTIVE",
                       help="цель: /goal-режим с независимым verifier по свежему tool-доказательству")
    run_p.add_argument("--goal-check", action="append", default=[], metavar="CHECK",
                       help="проверка цели: contains:<текст> | regex:<шаблон> | absent:<текст> | exit:<код> (повторяемая)")
    run_p.add_argument("--unsafe-auto", action="store_true", help=argparse.SUPPRESS)
    run_p.add_argument("--important", action="store_true")
    _add_cycle_profile_option(run_p)
    _add_local_capability_options(run_p)
    run_p.add_argument("--intake", choices=("off", "auto", *sorted(INTAKE_MODES)), default="off",
                       help="off — без интервью; careful — глубокий опрос и одобрение feature-идей перед задачей; ultra — то же без вопросов")
    run_p.add_argument("--auto-mode", action="store_const", const="auto", dest="intake", help=argparse.SUPPRESS)
    run_p.add_argument("--wait-window", type=float, default=None, metavar="SECONDS",
                       help="окно ожидания (сек) при временном сбое модели (по умолчанию 15)")
    _add_ssh(run_p)

    # 2. harness chat
    chat_p = sub.add_parser("chat", help="Интерактивный терминальный режим (REPL)")
    chat_p.add_argument("--config")
    chat_p.add_argument("--mode", choices=sorted(SELECTABLE_CHAT_MODES), default="careful",
                        help="режим подтверждения; plan|build|architect|act — фаза сессии "
                             "(plan: только чтение и plan-файл, переход в build — явный)")
    # S133-01: `chat --mode plan|build` is rewritten to this hidden flag in main()
    # so the approval-mode choices keep their published contract.
    chat_p.add_argument("--phase", choices=("plan", "build"), default=None, help=argparse.SUPPRESS)
    chat_p.add_argument("--session", help="локальная сессия или UUID серверной задачи")
    chat_p.add_argument("--offline", action="store_true")
    chat_p.add_argument(
        "--blocking-turn",
        action="store_true",
        help="выполнять локальный ход синхронно (блокировать промпт до завершения задачи)",
    )
    chat_p.add_argument(
        "--queue-limit",
        type=int,
        default=8,
        help="максимальный размер очереди задач /queue (1..8, по умолчанию 8)",
    )
    _add_cycle_profile_option(chat_p)
    _add_local_capability_options(chat_p)
    _add_ssh(chat_p)

    # S134-07: ACP (Agent Client Protocol) server over stdio.
    acp_p = sub.add_parser("acp", help="ACP-сервер на stdio (initialize, session/*, requestPermission)")
    acp_p.add_argument("--config")
    acp_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    acp_p.add_argument("--mode", choices=("careful", "ultra"), default="careful")
    _add_cycle_profile_option(acp_p)
    _add_local_capability_options(acp_p)

    surf_p = sub.add_parser("surfaces", help="Манифест поверхностей: CLI/TUI, опциональный web, панель")
    surf_p.add_argument("--json", action="store_true", help="стабильный манифест поверхностей в stdout")

    # 3. harness sync
    sync_p = sub.add_parser("sync", help="Синхронизация рабочей папки (preview, upload, download, diff, apply, rollback)")
    sync_sub = sync_p.add_subparsers(dest="sync_cmd", required=True)

    for name in ("preview", "upload", "download", "diff", "apply", "rollback"):
        sp = sync_sub.add_parser(name)
        sp.add_argument("--config")
        sp.add_argument("--staging-id", default="staging-1")
        sp.add_argument("--owner-id")
        sp.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
        sp.add_argument("--offline", action="store_true")
        if name in ("preview", "upload", "download"):
            _add_ssh(sp)
        if name == "download":
            sp.add_argument("--run", metavar="RUN_ID", help="скачать результат серверного прогона (run UUID) в новый staging")
        if name == "preview":
            sp.add_argument("--live", action="store_true", help="Выполнить живой rsync --dry-run по SSH")
        if name in ("diff", "apply"):
            sp.add_argument("--fail-on-conflict", action="store_true", help="код выхода 3, если есть конфликты")
        if name == "apply":
            sp.add_argument("--files", nargs="*", help="Список конкретных файлов для применения")
        if name == "rollback":
            sp.add_argument("--rollback-id", required=True)

    # 4. harness sessions
    sess_p = sub.add_parser("sessions", help="Управление и просмотр сессий")
    sess_sub = sess_p.add_subparsers(dest="sessions_cmd", required=True)

    def sess(name: str, *, positional: str | None = None, optional_id: bool = False) -> argparse.ArgumentParser:
        sp = sess_sub.add_parser(name)
        if positional:
            sp.add_argument(positional)
        if optional_id:
            sp.add_argument("session_id", nargs="?")
            sp.add_argument("--last", action="store_true")
        sp.add_argument("--config")
        sp.add_argument("--offline", action="store_true")
        sp.add_argument("--json", action="store_true")
        return sp

    sess("list")
    s_show = sess("show", positional="session_id")
    s_show.add_argument("--agent", help="Отфильтровать события конкретного агента (root, root.1...)")
    s_exp = sess("export", positional="session_id")
    s_exp.add_argument("--output", "-o", help="Путь для сохранения Markdown-отчёта")
    s_card = sess("card", positional="session_id")
    s_card.add_argument("--html", action="store_true", help="Вывести карточку итога как безопасный HTML")
    for name in ("resume", "fork"):
        sp = sess(name, optional_id=True)
        sp.add_argument("--poll-interval", type=float, default=1.0, metavar="SECONDS")
        sp.add_argument("prompt", nargs="?", help="resume: указание задаче; fork: цель новой задачи")
        _add_ssh(sp)
    sess("archive", positional="session_id")
    sess("unarchive", positional="session_id")
    sess("status", positional="session_id")
    ev = sess("events", positional="session_id")
    ev.add_argument("--follow", action="store_true")
    ev.add_argument("--from-start", action="store_true", help="явно начать с начала журнала (replay курсора)")
    st = sess("steer", positional="session_id")
    st.add_argument("text")
    st.add_argument("--agent", default="root", help="root, root.N или Task UUID")
    st.add_argument("--override-id", help="UUID указания: повтор того же запроса после неизвестного исхода")
    for name in ("pause", "unpause", "cancel"):
        sp = sess(name, positional="session_id")
        if name == "cancel":
            sp.add_argument("--tree", action="store_true", help="снять всю ветку")
        if name == "pause":
            sp.add_argument("--reason", default="owner pause")

    # 4a. sessions rewind/restore: точки write-journal + восстановление files/task/both
    # (F: S132-12/S135-08/S135-09; `restore` — имя из S135-09, `rewind` — из S135-08).
    for name in ("rewind", "restore"):
        rw = sess(name, optional_id=True)
        rw.add_argument("--list", action="store_true", help="Список точек rewind (seq, шаг, файл, время)")
        rw.add_argument("--to", type=int, metavar="SEQ", help="Откатиться к точке с этим write_seq")
        rw.add_argument("--dry-run", action="store_true", help="Показать план без изменения файлов и истории")
        mode_group = rw.add_mutually_exclusive_group()
        mode_group.add_argument("--files", action="store_true", help="Только файлы (по умолчанию)")
        mode_group.add_argument("--task", "--conversation", dest="task", action="store_true",
                                help="Только разговор: fork сессии без изменения файлов")
        mode_group.add_argument("--both", action="store_true", help="И файлы, и разговор (fork)")
        rw.add_argument("--yes", "-y", action="store_true", help="Не спрашивать подтверждение (для скриптов)")

    # 4b. harness handoff — терминальный статус сессии для следующего агента/роя
    handoff_p = sub.add_parser("handoff", help="Терминальный статус и квитанция передачи сессии (даже после смерти агента)")
    handoff_p.add_argument("session_id")
    handoff_p.add_argument("--config")
    handoff_p.add_argument("--json", action="store_true")
    handoff_p.add_argument("--finalize", action="store_true", help="совместимость: прерванные попытки закрываются при чтении")

    # 4c. harness sidecar — единый долгоживущий duplex stdio JSONL sidecar (SID-07)
    sidecar_p = sub.add_parser("sidecar")
    sidecar_p.add_argument("--config")
    sidecar_p.add_argument("--json", action="store_true", required=True, help="JSONL протокол (обязателен)")
    sidecar_p.add_argument("--trusted-command", action="append", default=[], metavar="NAME=SHA256")
    sidecar_p.add_argument("--trusted-mcp-file", metavar="FILE")
    _add_cycle_profile_option(sidecar_p)

    # 5. harness server
    srv_p = sub.add_parser("server", help="Управление подключённым сервером и пресетами проверок")
    srv_sub = srv_p.add_subparsers(dest="server_cmd", required=True)

    srv_status = srv_sub.add_parser("status")
    srv_status.add_argument("--config")
    srv_status.add_argument("--server-id")
    srv_status.add_argument("--offline", action="store_true")
    srv_status.add_argument("--json", action="store_true")

    srv_worker = srv_sub.add_parser("worker")
    srv_worker.add_argument("action", choices=["start", "stop", "restart"])
    srv_worker.add_argument("--config")
    srv_worker.add_argument("--server-id")
    srv_worker.add_argument("--offline", action="store_true")
    srv_worker.add_argument("--no-wait", action="store_true", help="не ждать итог: показать принятую операцию (queued)")
    srv_worker.add_argument("--json", action="store_true")

    srv_check = srv_sub.add_parser("check")
    srv_check.add_argument("preset", choices=sorted(CHECK_PRESETS))
    srv_check.add_argument("--config")
    srv_check.add_argument("--server-id")
    srv_check.add_argument("--offline", action="store_true")
    srv_check.add_argument("--revision", help="ссылка активной ревизии входа (по умолчанию — новейшая не снятая)")
    srv_check.add_argument("--run-id", help="UUID прогона: git-пресеты накладывают его результат на копию входа")
    srv_check.add_argument("--deadline", type=int, default=120, help="срок проверки, секунд (1–600)")
    srv_check.add_argument("--no-wait", action="store_true", help="не ждать итог: показать принятую операцию (queued)")
    srv_check.add_argument("--json", action="store_true")

    srv_clean = srv_sub.add_parser("clean")
    srv_clean.add_argument("--keep", type=int, default=3)
    srv_clean.add_argument("--config")
    srv_clean.add_argument("--server-id")
    srv_clean.add_argument("--offline", action="store_true")
    srv_clean.add_argument("--execute", action="store_true", help="после показа точного набора исполнить именно этот preview")
    srv_clean.add_argument("--no-wait", action="store_true", help="не ждать итог исполнения")
    srv_clean.add_argument("--json", action="store_true")

    # 5c. harness self-install — install a worker on an existing server via SSH key+IP
    sel_p = sub.add_parser("self-install", help="Установить воркер на существующий сервер по SSH")
    sel_sub = sel_p.add_subparsers(dest="self_cmd", required=True)

    def add_install_target(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--host", required=True, help="IP или ASCII-имя хоста")
        sp.add_argument("--user", default="root", help="SSH-пользователь")
        sp.add_argument("--workspace", required=True, help="выделенный абсолютный каталог на сервере")
        sp.add_argument("--fingerprint", required=True, help="отпечаток host-ключа SHA256:...")
        sp.add_argument("--port", type=int, default=22)
        _add_ssh(sp)
        sp.add_argument("--json", action="store_true")

    def add_install_id(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--install-id", required=True, help="идентификатор из квитанции apply")

    for name in ("plan", "apply", "verify", "rollback"):
        sp = sel_sub.add_parser(name)
        add_install_target(sp)
        if name in {"apply", "plan"}:
            sp.add_argument("--skills-dir", help="каталог с дополнительными skills/*.md")
            sp.add_argument("--model", default="local")
            sp.add_argument("--model-url", default="http://127.0.0.1:12040/v1")
            sp.add_argument("--jev-url", default="http://127.0.0.1:12043")
        if name in {"verify", "rollback"}:
            add_install_id(sp)
    sel_doc = sel_sub.add_parser("doctor", help="Проверить SSH-доступ и prerequisites сервера")
    add_install_target(sel_doc)

    # 6. harness parity: typed owner actions (core/server/finance), the same catalog the desktop uses
    par_p = sub.add_parser("parity")
    par_sub = par_p.add_subparsers(dest="parity_cmd", required=True)
    par_list = par_sub.add_parser("list", help="каталог действий (без сети)")
    par_list.add_argument("--area")
    par_list.add_argument("--json", action="store_true")
    par_run = par_sub.add_parser("run", help="выполнить ОДНО действие каталога; произвольных путей нет")
    par_run.add_argument("action")
    par_run.add_argument("--param", "-p", action="append", default=[], metavar="ИМЯ=ЗНАЧЕНИЕ")
    par_run.add_argument("--params-json", help="параметры одним JSON-объектом (для десктопа)")
    par_run.add_argument("--revision", help="ревизия объекта из чтения: без неё изменение существующего отказывает")
    par_run.add_argument("--command-id", help="UUID команды: повтор с тем же id не создаёт второй эффект")
    par_run.add_argument("--yes", action="store_true", help="подтвердить действие, которое меняет состояние или тратит деньги")
    par_run.add_argument("--config")
    par_run.add_argument("--json", action="store_true")

    for group, actions in (("desktop-resources", ("show", "set")), ("execution-policy", ("show", "models", "set"))):
        settings_p = sub.add_parser(group)
        settings_sub = settings_p.add_subparsers(dest="settings_cmd", required=True)
        for action in actions:
            sp = settings_sub.add_parser(action)
            sp.add_argument("--config")
            sp.add_argument("--json", action="store_true", help="одна JSON-квитанция в stdout")
            if action == "set":
                sp.add_argument("--expected-revision", required=True, help="ревизия из явного show; при replay не менять")
                sp.add_argument("--command-id", required=True, help="UUID; unknown повторять только с тем же UUID и телом")
                if group == "desktop-resources":
                    sp.add_argument("--tasks-max", required=True, type=int)
                    sp.add_argument("--memory-max-mib", required=True, type=int)
                    sp.add_argument("--cpu-quota-percent", required=True, type=int)
                else:
                    sp.add_argument("--settings-json", required=True, help="полный settings из show с намеренными изменениями (JSON, не путь)")

    # 7. harness plan: plan docs -> backlog tasks (harness autopilot)
    plan_p = sub.add_parser("plan", help="Планы: backlog (`ingest`) и зоны F-01 (`split`/`run`)")
    plan_sub = plan_p.add_subparsers(dest="plan_cmd", required=True)
    plan_ingest_p = plan_sub.add_parser("ingest", help="Извлечь этапы/задачи из plan-доков в backlog")
    plan_ingest_p.add_argument("--root", action="append", default=[], metavar="DIR",
                               help="каталог план-доков (повторяемо); по умолчанию harness/docs/ПЛАНЫ")
    plan_ingest_p.add_argument("--out", metavar="FILE", help="атомарная запись backlog JSON только при изменении")
    plan_ingest_p.add_argument("--json", action="store_true", help="одна JSON-квитанция в stdout")
    plan_ingest_p.add_argument("--gate-all", action="store_true", help="все задачи на согласование владельцу")
    plan_ingest_p.add_argument("--gate-none", action="store_true", help="отключить owner-гейт (только для тестов)")
    plan_ingest_p.add_argument("--large-title-chars", type=int, default=plan_ingest.DEFAULT_LARGE_TITLE_CHARS,
                               help="порог крупной задачи (по умолчанию 120)")

    # F-01 4.3.7: split a WORK-like plan into zones/briefs; run executes waves 2–3 and merge.
    plan_split_p = plan_sub.add_parser("split", help="Разбить план на зоны: брифы и zones.json в <session>/zones/")
    plan_split_p.add_argument("--plan", metavar="FILE", help="markdown-план WORK.md (по умолчанию последний plan-<N>.md сессии)")
    plan_split_p.add_argument("--zone-map", metavar="FILE", help="zone-map.toml (по умолчанию zone-map.toml рабочей папки)")
    plan_split_p.add_argument("--run-id", help="слаг run [a-z0-9-] (по умолчанию генерируется)")
    plan_split_p.add_argument("--session", help="id сессии; по умолчанию самая новая локальная")
    plan_split_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    plan_split_p.add_argument("--config")
    plan_split_p.add_argument("--json", action="store_true", help="одна JSON-квитанция в stdout")
    plan_run_p = plan_sub.add_parser("run", help="Выполнить зоны волнами 2–3 и последовательный merge")
    plan_run_p.add_argument("--run-id", help="слаг run из plan split (по умолчанию последний)")
    plan_run_p.add_argument("--session", help="id сессии; по умолчанию самая новая локальная")
    plan_run_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    plan_run_p.add_argument("--config")
    plan_run_p.add_argument("--json", action="store_true", help="одна JSON-квитанция в stdout")

    # 8. harness doctor
    doc_p = sub.add_parser("doctor", help="Диагностика конфига, ключей 0600, модели, JEV, SSH и (с [owner]) сервера")
    doc_p.add_argument("--config")
    doc_p.add_argument("--key-file")
    doc_p.add_argument("--known-hosts")
    doc_p.add_argument("--json", action="store_true", help="стабильный словарь checks.<id> в stdout")
    doc_p.add_argument("--summary", action="store_true", help="только не-ok строки и итог")
    doc_p.add_argument("--offline", action="store_true")
    doc_p.add_argument("--test-generation", action="store_true",
                       help="один короткий запрос генерации к основной модели (может расходовать квоту)")
    doc_p.add_argument("--notify-test", action="store_true", help="проверить доставку уведомлений (не read-only)")

    # 8. harness init: проект (рабочая папка, harness.toml, каталог сессий)
    init_p = sub.add_parser("init", help="Инициализировать harness-проект в рабочей папке")
    init_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта (по умолчанию текущая)")
    init_p.add_argument("--offline", action="store_true", help="создать автономный профиль с указанными каталогами")
    init_p.add_argument("--config", default=None, help="путь создаваемого TOML-профиля (--offline)")
    init_p.add_argument("--workspace", default=None, help="рабочая папка автономного профиля (--offline)")
    init_p.add_argument("--sessions", default=None, help="каталог сессий автономного профиля (--offline)")
    init_p.add_argument("--jev-url", default="http://127.0.0.1:12043")
    init_p.add_argument("--model", default=ModelConfig.model, help="идентификатор модели")
    init_p.add_argument("--model-url", default=ModelConfig.base_url, help="OpenAI-совместимый base URL")
    init_p.add_argument("--model-key-file", help="внешний файл ключа с правами 0600")
    init_p.add_argument("--force", action="store_true", help="Перезаписать маркер проекта и harness.toml")
    init_p.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    # 9. harness status: активные локальные сессии проекта
    status_p = sub.add_parser("status", help="Показать сессии проекта: активные или все")
    status_p.add_argument("session_id", nargs="?", help="Конкретная локальная сессия (иначе все)")
    status_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    status_p.add_argument("--config")
    status_p.add_argument("--all", action="store_true", help="Показать завершённые и отменённые, а не только активные")
    status_p.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    # 11. harness cancel: отмена локальной сессии
    cancel_p = sub.add_parser("cancel", help="Отметить локальную сессию отменённой")
    cancel_p.add_argument("session_id", nargs="?", help="Локальная сессия")
    cancel_p.add_argument("--last", action="store_true", help="Отменить самую новую активную сессию")
    cancel_p.add_argument("--reason", default="owner cancel", help="Причина отмены (в маркер и журнал)")
    cancel_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    cancel_p.add_argument("--config")
    cancel_p.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    # 12. harness skills: облачный маркетплейс скиллов (search / install / list)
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
    # S137-13: явный scope и назначение, которое видно до записи.
    sk_install.add_argument(
        "--scope",
        choices=("project", "global"),
        default="global",
        help="Куда ставится скилл: project — .harness/skills рабочей папки проекта, global — кэш пользователя",
    )
    sk_install.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта (для --scope project)")
    sk_install.add_argument("--config", help="путь TOML-профиля (для --scope project)")
    sk_install.add_argument("--dry-run", action="store_true",
                            help="Напечатать назначение и выйти: без сети и без записи")
    sk_install.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    sk_list = skills_sub.add_parser("list", help="Показать установленные скиллы")
    sk_list.add_argument("--root", metavar="DIR", help="Каталог скиллов")
    sk_list.add_argument(
        "--scope",
        choices=("project", "global"),
        default="global",
        help="Чей индекс показывать: project — рабочая папка проекта, global — кэш пользователя",
    )
    sk_list.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта (для --scope project)")
    sk_list.add_argument("--config", help="путь TOML-профиля (для --scope project)")
    sk_list.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    # S137-11: несколько источников реестра скиллов (sqwidix / claude).
    sk_sources = skills_sub.add_parser("sources", help="Источники реестра скиллов: add/list/remove")
    sk_sources_sub = sk_sources.add_subparsers(dest="sources_cmd", required=True)
    sk_src_add = sk_sources_sub.add_parser("add", help="Добавить источник реестра (HTTPS)")
    sk_src_add.add_argument("url", help="URL JSON-индекса источника")
    sk_src_add.add_argument("--name", required=True, metavar="SLUG", help="Короткое имя источника")
    sk_src_add.add_argument(
        "--format",
        choices=("sqwidix", "claude"),
        default="sqwidix",
        help="Формат индекса: sqwidix (по умолчанию) или claude",
    )
    sk_src_add.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
    sk_src_list = sk_sources_sub.add_parser("list", help="Показать источники реестра")
    sk_src_list.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
    sk_src_remove = sk_sources_sub.add_parser("remove", help="Удалить источник реестра по имени")
    sk_src_remove.add_argument("name", metavar="SLUG", help="Имя источника")
    sk_src_remove.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    # 13. harness config: effective profile dump (S138-11), secrets redacted, no network.
    config_p = sub.add_parser("config", help="Эффективная конфигурация (секреты скрыты, без сети)")
    config_sub = config_p.add_subparsers(dest="config_cmd", required=True)
    cfg_dump = config_sub.add_parser("dump", help="Напечатать эффективный профиль (TOML или JSON)")
    cfg_dump.add_argument("--config")
    cfg_dump.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    cfg_dump.add_argument("--format", choices=("toml", "json"), default=None, help="по умолчанию toml")
    cfg_dump.add_argument("--json", action="store_true", help="то же, что --format json")
    cfg_dump.add_argument("--default", "--dump-default-config", dest="default_config", action="store_true",
                          help="только встроенные значения по умолчанию, без файла профиля")

    cs_p = sub.add_parser("code-search", help="AST + BM25 поиск символов и функций в проекте")
    cs_p.add_argument("query", help="Поисковый запрос")
    cs_p.add_argument("--workdir", metavar="DIR", default=".", help="Рабочая папка проекта")
    cs_p.add_argument("--limit", type=int, default=10, help="Максимум результатов")
    cs_p.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    # S137-31: минимальный trust store для автономных режимов (goal/auto/spawn).
    trust_p = sub.add_parser("trust", help="Доверие рабочей папке для автономных режимов (goal/auto/spawn)")
    trust_sub = trust_p.add_subparsers(dest="trust_cmd", required=True)
    trust_allow = trust_sub.add_parser("allow", help="пометить папку доверенной (0600-хранилище)")
    trust_allow.add_argument("path", nargs="?", default=".", help="рабочая папка (по умолчанию текущая)")
    trust_allow.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
    trust_deny = trust_sub.add_parser("deny", help="снять отметку доверия")
    trust_deny.add_argument("path", nargs="?", default=".", help="рабочая папка (по умолчанию текущая)")
    trust_deny.add_argument("--json", action="store_true", help="один JSON-объект в stdout")
    trust_list = trust_sub.add_parser("list", help="показать доверенные папки")
    trust_list.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    _hide_internal_from_help(sub)
    return parser
