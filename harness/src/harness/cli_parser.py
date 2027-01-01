"""Argument definitions for the Sqwidix OSS core CLI and plugin registration."""

from __future__ import annotations

import argparse

from . import __version__, plan_ingest
from .cli_plugins import CliPlugin, discover_plugins
from .config import CYCLE_PROFILES, ModelConfig
from .intake import INTAKE_MODES
from .modes import MODE_PHASE_ALIASES
from .safety import APPROVAL_MODES, SELECTABLE_CHAT_MODES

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


class SqwidixParser(argparse.ArgumentParser):
    """Top-level parser whose help groups internal command surfaces (S137-27)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._cli_plugins: dict[str, CliPlugin] = {}
        self._internal_commands: list[tuple[str, str]] = []

    def format_help(self) -> str:
        text = super().format_help().rstrip()
        if not self._internal_commands:
            return text + "\n"
        width = max(len(name) for name, _ in self._internal_commands)
        lines = [text, "", "внутренние команды (служебные, работают как раньше):"]
        lines.extend(f"  {name.ljust(width)}  {description}" for name, description in self._internal_commands)
        return "\n".join(lines) + "\n"

    def format_usage(self) -> str:
        return super().format_usage()


def _hide_internal_from_help(sub: argparse._SubParsersAction, internal_names: frozenset[str]) -> None:
    actions = getattr(sub, "_choices_actions", [])
    for action in list(actions):
        if getattr(action, "dest", None) in internal_names:
            actions.remove(action)


def _add_ssh(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--key-file")
    sp.add_argument("--known-hosts")


def _add_cycle_profile_option(parser: argparse.ArgumentParser) -> None:
    """S133-13: per-run override of `[cycle] profile`; the config stays the default."""
    parser.add_argument(
        "--cycle-profile", choices=sorted(CYCLE_PROFILES), default=None,
        help="профиль цикла на этот запуск: simple (снапшот на шаг, /undo,/redo) "
             "или advanced (реестр циклов, ledger, rollback/rewind/export)",
    )


# W045-04: одинаковый набор для `run` и `chat`; `never` — только вместе с `run --unsafe-auto`.
APPROVAL_CHOICES: tuple[str, ...] = ("careful", "smart", "ultra", "always", "never")
PHASE_CHOICES: tuple[str, ...] = ("plan", "build", "architect", "act")


def _add_approval_phase_options(parser: argparse.ArgumentParser, *, allow_never: bool = True) -> None:
    choices = APPROVAL_CHOICES if allow_never else tuple(c for c in APPROVAL_CHOICES if c != "never")
    parser.add_argument(
        "--approval", choices=choices, default=None,
        help="режим подтверждений: careful (по умолчанию, спрашивать перед изменениями), smart|ultra "
             "(рутину внутри рабочей папки без вопросов), always; never — только с run --unsafe-auto",
    )
    parser.add_argument(
        "--phase", choices=PHASE_CHOICES, default=None,
        help="фаза сессии: plan|architect — только чтение и plan-файл; build|act — исполнение (по умолчанию)",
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


def _register_plugins(parser: SqwidixParser, sub: argparse._SubParsersAction) -> None:
    plugins = discover_plugins()
    internal_descs = dict(INTERNAL_COMMANDS)
    internal_names: set[str] = set()
    registered_internal: list[tuple[str, str]] = []
    for plugin in plugins:
        if plugin.name in sub.choices:
            continue
        plugin.register(sub)
        parser._cli_plugins[plugin.name] = plugin
        if plugin.internal:
            internal_names.add(plugin.name)
            desc = plugin.help_text or internal_descs.get(plugin.name, "")
            registered_internal.append((plugin.name, desc))
    _hide_internal_from_help(sub, frozenset(internal_names))
    parser._internal_commands = registered_internal


def _build_parser() -> SqwidixParser:
    parser = SqwidixParser(
        prog="sqwidix",
        description="Агентское ядро: интерактивный терминал — sqwidix chat, headless CLI — sqwidix run.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--dump-default-config", action="store_true",
        help="напечатать конфигурацию по умолчанию (секретов нет) и выйти",
    )
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    # 1. sqwidix run
    run_p = sub.add_parser("run", help="Запустить или возобновить задачу (headless; `-` или пусто — промпт из stdin)")
    run_p.add_argument("prompt", nargs="?", help="Текст задачи; `-` или отсутствие — читать stdin")
    run_p.add_argument("--resume", metavar="SESSION", help="Локальная сессия или UUID серверной задачи")
    run_p.add_argument("--config")
    run_p.add_argument("--sprint-seconds", type=int, metavar="SECONDS")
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
    _add_approval_phase_options(run_p)
    run_p.add_argument("--mode", choices=sorted(APPROVAL_MODES | frozenset(MODE_PHASE_ALIASES)), default=None,
                       help="устарел: используйте --approval и --phase (значение раскладывается так же)")
    run_p.add_argument("--goal", metavar="OBJECTIVE",
                       help="цель: /goal-режим с независимым verifier по свежему tool-доказательству")
    run_p.add_argument("--goal-check", action="append", default=[], metavar="CHECK",
                       help="проверка цели: contains:<текст> | regex:<шаблон> | absent:<текст> | exit:<код> | "
                            "file:<путь>:<SHA-256> (локально, после read; повторяемая)")
    run_p.add_argument("--unsafe-auto", action="store_true", help=argparse.SUPPRESS)
    run_p.add_argument("--important", action="store_true")
    _add_cycle_profile_option(run_p)
    _add_local_capability_options(run_p)
    run_p.add_argument("--intake", choices=("off", "auto", *sorted(INTAKE_MODES)), default="off",
                       help="off — без интервью; auto — выделить цель и проверку, уточнить недостающее в доверенной папке; "
                            "careful — глубокий опрос и одобрение feature-идей перед задачей; ultra — то же без вопросов")
    run_p.add_argument("--auto-mode", action="store_const", const="auto", dest="intake", help=argparse.SUPPRESS)
    run_p.add_argument("--wait-window", type=float, default=None, metavar="SECONDS",
                       help="окно ожидания (сек) при временном сбое модели (по умолчанию 15)")
    _add_ssh(run_p)

    # 2. sqwidix chat
    chat_p = sub.add_parser("chat", help="Интерактивный терминальный режим (REPL)")
    chat_p.add_argument("--config")
    chat_p.add_argument("--sprint-seconds", type=int, metavar="SECONDS")
    _add_approval_phase_options(chat_p, allow_never=False)
    chat_p.add_argument("--mode", choices=sorted(SELECTABLE_CHAT_MODES | frozenset(MODE_PHASE_ALIASES)), default=None,
                        help="устарел: используйте --approval и --phase (значение раскладывается так же)")
    chat_p.add_argument("--intake", choices=("careful", "ultra", "off"), default="off",
                        help="интервью перед задачей: off (по умолчанию) | careful | ultra; не зависит от --approval")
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

    # 3. sqwidix surfaces
    surf_p = sub.add_parser("surfaces", help="Манифест поверхностей: CLI/TUI, опциональный web, панель")
    surf_p.add_argument("--json", action="store_true", help="стабильный манифест поверхностей в stdout")

    # 4. sqwidix sessions
    sess_p = sub.add_parser("sessions", help="Управление и просмотр сессий")
    sess_sub = sess_p.add_subparsers(dest="sessions_cmd", required=True)

    def sess(
        name: str,
        *,
        positional: str | None = None,
        optional_id: bool = False,
        help: str | None = None,
        json_help: str | None = None,
    ) -> argparse.ArgumentParser:
        sp = sess_sub.add_parser(name, help=help)
        if positional:
            sp.add_argument(positional)
        if optional_id:
            sp.add_argument("session_id", nargs="?")
            sp.add_argument("--last", action="store_true")
        sp.add_argument("--config")
        sp.add_argument("--offline", action="store_true")
        sp.add_argument("--json", action="store_true", help=json_help)
        return sp

    sess(
        "list",
        help="Список сессий: локальные сессии или серверные задачи владельца",
        json_help="машинный JSON-список (локально и на сервере)",
    )
    s_show = sess(
        "show",
        positional="session_id",
        help="Показать сессию: дерево агентов и ход событий (или события агента --agent)",
        json_help="на сервере — JSON-вид задачи с деревом; локально флаг игнорируется, вывод остаётся текстовым",
    )
    s_show.add_argument("--agent", help="Отфильтровать события конкретного агента (root, root.1...)")
    s_exp = sess(
        "export",
        positional="session_id",
        help="Экспортировать отчёт сессии в Markdown (stdout или -o FILE); --summary — ограниченная сводка",
        json_help="без --summary игнорируется (экспорт остаётся полным Markdown); с --summary — один JSON-объект сводки",
    )
    s_exp.add_argument(
        "--output", "-o",
        help="Путь для сохранения отчёта: Markdown по умолчанию или JSON при --summary --json; "
             "для --summary при устаревшем источнике (exit 3) файл всё равно записывается "
             "с явной пометкой staleness=changed_during_read",
    )
    s_exp.add_argument(
        "--summary", action="store_true",
        help="Ограниченная читаемая сводка записи сессии (не контекст модели): Markdown; с --json — один "
             "JSON-объект сводки; -o сохраняет выбранный формат; при изменении источника во время чтения "
             "exit 3 и вывод/файл с пометкой staleness=changed_during_read "
             "(локальные сессии; в профиле [server] нужен --offline)",
    )
    s_card = sess(
        "card",
        positional="session_id",
        help="Карточка итога локальной сессии (JSON; --html — безопасный HTML; на сервере недоступно)",
        json_help="компактный JSON карточки в одну строку (по умолчанию — форматированный JSON)",
    )
    s_card.add_argument("--html", action="store_true", help="Вывести карточку итога как безопасный HTML")
    for name in ("resume", "fork"):
        sp = sess(
            name,
            optional_id=True,
            help=(
                "Возобновить локальную или серверную сессию (--last — самая новая)"
                if name == "resume"
                else "Создать новую задачу от неизменяемой ревизии входа (только сервер; локально недоступно)"
            ),
        )
        sp.add_argument("--poll-interval", type=float, default=1.0, metavar="SECONDS")
        sp.add_argument("prompt", nargs="?", help="resume: указание задаче; fork: цель новой задачи")
        _add_ssh(sp)
    sess("archive", positional="session_id",
         help="Архивировать локальную неработающую сессию без удаления истории (--offline); сервером не поддерживается")
    sess("unarchive", positional="session_id",
         help="Снять локальный архив; старые запросы решений недействительны; сервером не поддерживается")
    sess("status", positional="session_id", help="Статус серверной задачи владельца (локально недоступно)")
    ev = sess("events", positional="session_id", help="Поток событий серверной задачи (--follow, --from-start)")
    ev.add_argument("--follow", action="store_true")
    ev.add_argument("--from-start", action="store_true", help="явно начать с начала журнала (replay курсора)")
    st = sess("steer", positional="session_id", help="Передать указание агенту серверной задачи (root, root.N или Task UUID)")
    st.add_argument("text")
    st.add_argument("--agent", default="root", help="root, root.N или Task UUID")
    st.add_argument("--override-id", help="UUID указания: повтор того же запроса после неизвестного исхода")
    for name in ("pause", "unpause", "cancel"):
        sp = sess(
            name,
            positional="session_id",
            help={
                "pause": "Запросить паузу серверной задачи (--reason)",
                "unpause": "Снять паузу владельца серверной задачи",
                "cancel": "Отменить серверную задачу (--tree — всю ветку)",
            }[name],
        )
        if name == "cancel":
            sp.add_argument("--tree", action="store_true", help="снять всю ветку")
        if name == "pause":
            sp.add_argument("--reason", default="owner pause")

    for name in ("rewind", "restore"):
        rw = sess(
            name,
            optional_id=True,
            help=(
                "Откатить файлы/разговор локальной сессии к точке rewind"
                if name == "rewind"
                else "Синоним rewind: откат файлов/разговора локальной сессии к точке rewind"
            ),
        )
        rw.add_argument("--list", action="store_true", help="Список точек rewind (seq, шаг, файл, время)")
        rw.add_argument("--to", type=int, metavar="SEQ", help="Откатиться к точке с этим write_seq")
        rw.add_argument("--dry-run", action="store_true", help="Показать план без изменения файлов и истории")
        mode_group = rw.add_mutually_exclusive_group()
        mode_group.add_argument("--files", action="store_true", help="Только файлы (по умолчанию)")
        mode_group.add_argument("--task", "--conversation", dest="task", action="store_true",
                                help="Только разговор: fork сессии без изменения файлов")
        mode_group.add_argument("--both", action="store_true", help="И файлы, и разговор (fork)")
        rw.add_argument("--yes", "-y", action="store_true", help="Не спрашивать подтверждение (для скриптов)")

    # 5. sqwidix plan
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

    # 6. sqwidix doctor
    doc_p = sub.add_parser("doctor", help="Диагностика конфига, ключей 0600, модели, JEV, SSH и (с [owner]) сервера")
    doc_p.add_argument("--config")
    doc_p.add_argument("--verify-sandbox", action="store_true")
    doc_p.add_argument("--key-file")
    doc_p.add_argument("--known-hosts")
    doc_p.add_argument("--json", action="store_true", help="стабильный словарь checks.<id> в stdout")
    doc_p.add_argument("--summary", action="store_true", help="только не-ok строки и итог")
    doc_p.add_argument("--offline", action="store_true")
    doc_p.add_argument("--test-generation", action="store_true",
                       help="один короткий запрос генерации к основной модели (может расходовать квоту)")
    doc_p.add_argument("--notify-test", action="store_true", help="проверить доставку уведомлений (не read-only)")

    # 7. sqwidix init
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

    # 8. sqwidix status
    status_p = sub.add_parser("status", help="Показать сессии проекта: активные или все")
    status_p.add_argument("session_id", nargs="?", help="Конкретная локальная сессия (иначе все)")
    status_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    status_p.add_argument("--config")
    status_p.add_argument("--all", action="store_true", help="Показать завершённые и отменённые, а не только активные")
    status_p.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    # 9. sqwidix cancel
    cancel_p = sub.add_parser("cancel", help="Отметить локальную сессию отменённой")
    cancel_p.add_argument("session_id", nargs="?", help="Локальная сессия")
    cancel_p.add_argument("--last", action="store_true", help="Отменить самую новую активную сессию")
    cancel_p.add_argument("--reason", default="owner cancel", help="Причина отмены (в маркер и журнал)")
    cancel_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта")
    cancel_p.add_argument("--config")
    cancel_p.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    _register_plugins(parser, sub)
    return parser
