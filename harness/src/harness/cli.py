"""CLI: `harness` with subcommands:
- `harness init [--workdir DIR] [--force] [--json]` — создать структуру harness-проекта
- `harness run [PROMPT|-] [--task T] [--workdir DIR] [--resume SESSION] [--json] [-o FILE] [--offline] [--intake careful|ultra] [--detach] [--command-id UUID]`
- `harness status [SESSION] [--workdir DIR] [--all] [--json]` — активные сессии проекта
- `harness review [SESSION] [--workdir DIR] [-o FILE] [--json]` — открыть отчёт сессии (Markdown)
- `harness cancel [SESSION] [--workdir DIR] [--reason TEXT] [--last] [--json]` — отменить локальную сессию
- `harness chat` (REPL; server REPL when `[owner]`+`[server]` are configured, local offline REPL otherwise)
- `harness sync preview|upload|download|diff|apply|rollback`
- `harness sessions list|show|export|resume|fork|archive|unarchive|status|events|steer|pause|unpause|cancel`
- `harness server status|worker|check|clean`
- `harness handoff SESSION [--config FILE] [--json]`
- `harness plan ingest [--root DIR]... [--out FILE] [--json]` (plan docs -> deduplicated backlog tasks)
- `harness parity list|run ACTION` (typed owner actions: chat, tasks, approvals, servers, models, keys, finance)
- `harness doctor [--json] [--summary]`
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
import subprocess
import uuid
import warnings
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from harness import plan_ingest
from harness._env import getenv
from .observability import ProgressPhase, format_progress, render_progress_line
from harness.check_catalog import CHECK_PRESETS
from harness.client_session import (
    EXIT_AUTH,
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
from harness.config import Config, ConfigError, load
from harness.intake import INTAKE_MODES, IntakeError, IntakeMode, conduct, is_approve
from harness.jev import HttpJevBridge
from harness.local_mode import (
    DEFAULT_CONFIG_NAME,
    LocalModeError,
    init_local,
    local_doctor,
    mode_of,
)
from harness.loop import Deps, resume_task, run_task
from harness.model import FallbackModel, HttpModel
from harness.notify import TelegramNotifier
from harness.observability import agent_events
from harness.handoff import HandoffBusy, HandoffError, load_handoff
from harness.owner_client import OwnerClientError, UnsupportedOwnerOperation
from harness.atomic_write import atomic_write_text
from harness.profile import ProfileError
from harness.project import cancel_session, init_project, read_cancel_marker, resolve_config, session_state, session_views
from harness.safety import APPROVAL_MODES, SELECTABLE_CHAT_MODES, redact
from harness.secret_paths import is_secret_path, is_vcs_or_config_path
from harness.self_install import (
    MODE_SELF_INSTALL,
    InstallTarget,
    SelfInstaller,
    SelfInstallError,
    default_manifest,
)
from harness.session import SESSION_ID, SessionError, new_session_id
from harness.surfaces import format_manifest, surface_manifest
from harness.sync_preview import PreviewError, offline_upload_preview
from harness.sync_transport import (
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
from harness.tools import workspace_capabilities
from harness.tui import (
    APPROVAL_MODES,
    DoctorCheck,
    LocalOfflineSwarmdeckClient,
    SwarmdeckClient,
    format_agent_tree,
    format_step_line,
    run_doctor,
)
from harness.tui.chat_repl import (
    export_session_markdown,
    list_sessions,
    read_session_records,
    run_chat_repl,
    run_server_repl,
)
from ._cycle_entry import add_cycle_parsers as _add_cycle_parsers, run_artifact_command


def _add_ssh(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--key-file")
    sp.add_argument("--known-hosts")


def _add_review_parser(sub) -> None:
    from harness.review import CLIENT_IDS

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


def _add_local_capability_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--network", choices=("denied", "gate"), default="denied",
                        help="сеть для инструментов: по умолчанию запрещена, gate требует явного допуска")
    parser.add_argument("--trusted-command", action="append", default=[], metavar="NAME=SHA256",
                        help="разрешить проектную команду, закрепив проверенный SHA-256")
    parser.add_argument("--trusted-mcp-file", metavar="FILE", help="явно доверенный внешний профиль MCP с правами 0600")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sqwidix",
        description="Агентское ядро: интерактивный терминал — sqwidix chat, headless CLI — sqwidix run.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    _add_review_parser(sub)
    _add_cycle_parsers(sub)
    sub.add_parser("desktop-workspace", help="Инвентарь и нативные действия Desktop для выбранной папки")

    # 1. harness run
    run_p = sub.add_parser("run", help="Запустить или возобновить задачу (headless; `-` или пусто — промпт из stdin)")
    run_p.add_argument("prompt", nargs="?", help="Текст задачи; `-` или отсутствие — читать stdin")
    run_p.add_argument("--task")
    run_p.add_argument("--resume", metavar="SESSION", help="Локальная сессия или UUID серверной задачи")
    run_p.add_argument("--config")
    run_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта: harness.toml и сессии берутся из неё")
    run_p.add_argument("--json", action="store_true", help="stdout — только JSONL-события (codex-совместимо), диагностика в stderr")
    run_p.add_argument("-o", "--output-last-message", metavar="FILE", help="записать последнее сообщение агента в файл")
    run_p.add_argument("--offline", action="store_true", help="локальный тестовый режим без сервера (явно)")
    run_p.add_argument("--detach", action="store_true", help="создать серверную задачу и выйти, не дожидаясь результата")
    run_p.add_argument("--command-id", help="UUID команды создания: тот же запрос после неизвестного исхода")
    run_p.add_argument("--poll-interval", type=float, default=1.0, metavar="SECONDS", help="период опроса журнала событий")
    run_p.add_argument("--role", default=None)
    run_p.add_argument("--mode", choices=sorted(APPROVAL_MODES), default=None,
                       help="режим подтверждений (careful | ultra; обязателен для локального запуска)")
    run_p.add_argument("--unsafe-auto", action="store_true", help=argparse.SUPPRESS)
    run_p.add_argument("--important", action="store_true")
    _add_local_capability_options(run_p)
    run_p.add_argument("--intake", choices=("off", *sorted(INTAKE_MODES)), default="off",
                       help="off — без интервью; careful — глубокий опрос и одобрение feature-идей перед задачей; ultra — то же без вопросов")
    run_p.add_argument("--auto-mode", action="store_true",
                       help="универсальный автономный режим: сам определяет нужен ли intake и сохраняет контракт задачи")
    run_p.add_argument("--wait-window", type=float, default=0.0, metavar="SECONDS",
                       help="окно ожидания (сек) при временном сбое обеих моделей (primary + fallback)")
    _add_ssh(run_p)

    # 2. harness chat
    chat_p = sub.add_parser("chat", help="Интерактивный терминальный режим (REPL)")
    chat_p.add_argument("--config")
    chat_p.add_argument("--mode", choices=sorted(SELECTABLE_CHAT_MODES), default="careful")
    chat_p.add_argument("--session", help="локальная сессия или UUID серверной задачи")
    chat_p.add_argument("--offline", action="store_true")
    _add_local_capability_options(chat_p)
    _add_ssh(chat_p)

    surf_p = sub.add_parser("surfaces", help="CLI/TUI ядро, опциональный web и граница OSS")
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

    # 4b. harness handoff — терминальный статус сессии для следующего агента/роя
    handoff_p = sub.add_parser("handoff", help="Терминальный статус и квитанция передачи сессии (даже после смерти агента)")
    handoff_p.add_argument("session_id")
    handoff_p.add_argument("--config")
    handoff_p.add_argument("--json", action="store_true")
    handoff_p.add_argument("--finalize", action="store_true", help="совместимость: прерванные попытки закрываются при чтении")

    # 4c. harness sidecar — единый долгоживущий duplex stdio JSONL sidecar (SID-07)
    sidecar_p = sub.add_parser("sidecar", help="Долгоживущий локальный duplex JSONL sidecar")
    sidecar_p.add_argument("--config")
    sidecar_p.add_argument("--json", action="store_true", required=True, help="JSONL протокол (обязателен)")
    sidecar_p.add_argument("--trusted-command", action="append", default=[], metavar="NAME=SHA256")
    sidecar_p.add_argument("--trusted-mcp-file", metavar="FILE")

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

    # 5b. harness local — local-first standalone runtime (no server)
    loc_p = sub.add_parser("local", help="Локальный standalone-режим: без сервера и облачных ключей")
    loc_sub = loc_p.add_subparsers(dest="local_cmd", required=True)
    loc_init = loc_sub.add_parser("init", help="Создать автономный локальный профиль (идемпотентно)")
    loc_init.add_argument("--config", default=DEFAULT_CONFIG_NAME, help="путь создаваемого TOML-профиля")
    loc_init.add_argument("--workspace", default="./work")
    loc_init.add_argument("--sessions", default=None)
    loc_init.add_argument("--model", default="local")
    loc_init.add_argument("--model-url", default="http://127.0.0.1:12040/v1")
    loc_init.add_argument("--jev-url", default="http://127.0.0.1:12043")
    loc_init.add_argument("--force", action="store_true", help="перезаписать отличающийся профиль")
    loc_init.add_argument("--json", action="store_true")
    loc_doctor = loc_sub.add_parser("doctor", help="Проверить готовность локального режима")
    loc_doctor.add_argument("--config")
    loc_doctor.add_argument("--json", action="store_true")
    loc_run = loc_sub.add_parser("run", help="Выполнить задачу целиком локально (offline)")
    loc_run.add_argument("prompt", nargs="?")
    loc_run.add_argument("--task")
    loc_run.add_argument("--config")
    loc_run.add_argument("--resume", metavar="SESSION")
    loc_run.add_argument("--json", action="store_true")
    loc_run.add_argument("-o", "--output-last-message", metavar="FILE")
    loc_run.add_argument("--show-mode", action="store_true", help="показать выбранный режим и выйти")
    loc_run.add_argument("--mode", choices=sorted(APPROVAL_MODES), default=None,
                         help="режим подтверждений (careful | ultra)")
    loc_run.add_argument("--unsafe-auto", action="store_true", help=argparse.SUPPRESS)
    loc_run.add_argument("--poll-interval", type=float, default=1.0, metavar="SECONDS")

    # 5c. harness self-install — install a worker on an existing server via SSH key+IP
    sel_p = sub.add_parser("self-install", help="Установить воркер на существующий сервер по SSH-ключу и IP")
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
    par_p = sub.add_parser("parity", help="Типизированные действия владельца: чат, задачи, согласования, серверы, модели, ключи, финансы")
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
        settings_p = sub.add_parser(group, help="Общие owner-настройки; изменения применяются к новой работе")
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
    plan_p = sub.add_parser("plan", help="План-доки харнесса -> backlog-задачи (дедуп, схема, owner-гейт)")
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

    # 8. harness doctor
    doc_p = sub.add_parser("doctor", help="Диагностика конфига, ключей 0600, модели, JEV, SSH и (с [owner]) сервера")
    doc_p.add_argument("--config")
    doc_p.add_argument("--key-file")
    doc_p.add_argument("--known-hosts")
    doc_p.add_argument("--json", action="store_true", help="стабильный словарь checks.<id> в stdout")
    doc_p.add_argument("--summary", action="store_true", help="только не-ok строки и итог")
    doc_p.add_argument("--offline", action="store_true")
    doc_p.add_argument("--notify-test", action="store_true", help="проверить доставку уведомлений (не read-only)")

    # 8. harness init: проект (рабочая папка, harness.toml, каталог сессий)
    init_p = sub.add_parser("init", help="Инициализировать harness-проект в рабочей папке")
    init_p.add_argument("--workdir", metavar="DIR", help="Рабочая папка проекта (по умолчанию текущая)")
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
    sk_install.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    sk_list = skills_sub.add_parser("list", help="Показать установленные скиллы")
    sk_list.add_argument("--root", metavar="DIR", help="Каталог скиллов")
    sk_list.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    cs_p = sub.add_parser("code-search", help="AST + BM25 поиск символов и функций в проекте")
    cs_p.add_argument("query", help="Поисковый запрос")
    cs_p.add_argument("--workdir", metavar="DIR", default=".", help="Рабочая папка проекта")
    cs_p.add_argument("--limit", type=int, default=10, help="Максимум результатов")
    cs_p.add_argument("--json", action="store_true", help="один JSON-объект в stdout")

    return parser


def _local_model(
    cfg: Config,
    *,
    wait_window_s: float = 0.0,
    retry_delay_s: float = 1.0,
    on_wait: Callable[[int, float, str], None] | None = None,
) -> HttpModel | FallbackModel:
    kw: dict[str, Any] = {}
    if wait_window_s > 0.0 or on_wait is not None or retry_delay_s != 1.0:
        kw = {"wait_window_s": wait_window_s, "retry_delay_s": retry_delay_s, "on_wait": on_wait}
    if cfg.fallback_model is not None:
        return FallbackModel(cfg.model, cfg.fallback_model, **kw)
    return HttpModel(cfg.model, **kw)


def _default_deps(cfg: Config, *, network_mode: str = "denied", ask_network=None,
                  trusted_commands: dict[str, str] | None = None, mcp_file: str | None = None) -> Deps:
    project_only = cfg.fallback_model is not None or cfg.mini_model is not None
    capabilities = workspace_capabilities(cfg, network_mode="denied" if project_only else network_mode,
                                         ask_network=ask_network, trusted_commands=trusted_commands)
    mcp_call = None
    if mcp_file and not project_only:
        from harness.mcp import McpError, McpGate
        from harness.mcp_stdio import execute_stdio_mcp, load_trusted_mcp_file
        from harness.port import ToolError

        try:
            trusted = load_trusted_mcp_file(Path(mcp_file), workspace=Path(cfg.workspace.root))
        except (McpError, OSError, ValueError) as exc:
            raise ConfigError("не удалось загрузить доверенный профиль MCP") from exc
        gate = McpGate(trusted, permission_mode="ask", network_mode="denied", network_gate=capabilities.network_gate)

        def mcp_call(server: str, tool: str) -> str:
            try:
                return gate.call_tool(server, tool, execute_stdio_mcp)
            except McpError as exc:
                raise ToolError(str(exc)) from None

    return Deps(
        model=_local_model(cfg),
        bridge=HttpJevBridge(cfg.jev.url, timeout=cfg.jev.timeout),
        notifier=TelegramNotifier(cfg.notify.key_file) if cfg.notify else None,
        web=capabilities.web,
        project_memory=capabilities.project_memory,
        skills_index=capabilities.skills_index,
        project_commands=capabilities.project_commands,
        mcp_call=mcp_call,
        allowed_tools=frozenset({"read", "write", "search_files", "spawn", "wait_children"}) if project_only else None,
        mini_model=HttpModel(cfg.mini_model) if cfg.mini_model is not None else None,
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
    """Positional prompt, `--task`, or stdin (absent prompt or `-`), like `codex exec`."""
    if args.task is not None and args.prompt not in (None, "-"):
        raise ValueError("укажите задачу один раз: позиционно или через --task")
    text = args.task if args.task is not None else args.prompt
    if text is None or text == "-":
        try:
            if getattr(stdin, "isatty", lambda: False)():
                raise ValueError("нужна задача: аргумент, --task или stdin")
            text = stdin.read()
        except (OSError, UnicodeError) as exc:
            raise ValueError("нужна задача: аргумент, --task или stdin") from exc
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


def _cmd_run(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    json_mode = args.json
    sink = Sink(json_mode, env.stdout, env.stderr)
    intake_mode = getattr(args, "intake", "off")
    if intake_mode != "off" and cfg.server is not None and not args.offline:
        env.err("ошибка: --intake работает только в локальном режиме (--offline); серверный запуск не опрашивает владельца")
        return EXIT_USAGE
    if intake_mode != "off" and args.resume:
        env.err("ошибка: --intake несовместим с --resume")
        return EXIT_USAGE
    try:
        if args.resume and (args.task is not None or args.prompt is not None):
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
    if unsafe_auto:
        env.err("ПРЕДУПРЕЖДЕНИЕ: --unsafe-auto включает тестовый режим never (hard floor сохранён)")
        selected_mode = "never"
    elif explicit_mode in APPROVAL_MODES:
        selected_mode = explicit_mode
    elif intake_mode in APPROVAL_MODES:
        selected_mode = intake_mode
    else:
        msg = "ошибка: для локального запуска обязателен --mode careful|ultra"
        if not json_mode:
            env.err(msg)
        else:
            _emit({"type": "error", "message": "explicit_mode_required", "detail": msg, "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    try:
        if env.deps is None:
            env.deps = _local_deps_for_env(env)
    except ConfigError as exc:
        return _project_error(env, "invalid_config", f"ошибка конфигурации: {exc}")
    deps = dataclasses.replace(env.deps, approval_mode=selected_mode, unsafe_auto=unsafe_auto)
    wait_window_s = max(0.0, float(getattr(args, "wait_window", 0.0) or 0.0))
    if wait_window_s <= 0.0:
        wait_window_s = max(0.0, float(getattr(cfg, "model_wait_window_s", 0.0) or 0.0))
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

    if wait_window_s > 0 and isinstance(deps.model, (HttpModel, FallbackModel)):
        deps = dataclasses.replace(deps, model=_local_model(cfg, wait_window_s=wait_window_s, on_wait=_on_model_wait))
    if deps.mcp_call is not None and deps.confirm is None and not unsafe_auto:
        def confirm(action: str, reason: str) -> bool:
            if not getattr(env.stdin, "isatty", lambda: False)():
                return False
            env.err(redact(f"Подтвердите действие: {action} ({reason})"))
            try:
                return is_approve(env.input_fn("Разрешить один раз? [y/N] "))
            except (EOFError, OSError):
                return False

        deps = dataclasses.replace(deps, confirm=confirm)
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
    sid = args.resume or new_session_id()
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
        env.err("модель недоступна: задача не начата")
        if json_mode:
            _emit({"type": "error", "message": "model_unavailable", "exit_code": EXIT_USAGE}, env.stdout)
        return EXIT_USAGE
    if intake_mode != "off":
        try:
            prompt = _cli_intake(env, prompt, intake_mode, sid)
        except (IntakeError, EOFError) as exc:
            env.err(f"intake прерван: {exc}")
            return EXIT_USAGE
    elif getattr(args, "auto_mode", False):
        from harness.atomic_write import atomic_write_text
        from harness.intake import assess_prompt_completeness

        explicit_project = bool(getattr(args, "workdir", None) or getattr(args, "config", None))
        complete, questions = assess_prompt_completeness(
            prompt, project=str(cfg.workspace.root), explicit_project=explicit_project,
        )
        answers: dict[str, str] = {}
        defaults_used = False
        is_tty = bool(getattr(env.stdin, "isatty", lambda: False)()) if env.stdin is not None else False
        if not complete:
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
            "questions_asked": len(questions),
            "defaults_used": defaults_used,
        }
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
    deps = dataclasses.replace(deps, stop_after_model=True, should_stop=cancel_fn)
    if json_mode:
        sink.event({"type": "thread.started", "thread_id": sid})
        sink.event({"type": "turn.started"})
    try:
        chosen_role = getattr(args, "role", None)
        if args.resume:
            report = resume_task(cfg, deps, args.resume)
        elif chosen_role is not None:
            from harness.subagent_registry import RoleNotFoundError, default_registry
            try:
                default_registry().get(chosen_role)
            except RoleNotFoundError as exc:
                raise SessionError(str(exc)) from exc
            report = run_task(cfg, deps, prompt, sid, role=chosen_role)
        else:
            report = run_task(cfg, deps, prompt, sid)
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
            next_action=f"sqwidix run --resume {sid}",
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
    }
    if args.output_last_message:
        write_last_message(args.output_last_message, report.summary, sink)
    terminal_links: dict[str, str] = {"session_dir": str(session_dir)}
    if args.output_last_message:
        terminal_links["output"] = str(args.output_last_message)
    if (session_dir / "task_contract.json").exists():
        terminal_links["contract"] = str(session_dir / "task_contract.json")
    report_md = session_dir / "report.md"
    report_path_str = (
        str(report_md) if report_md.exists()
        else (str(args.output_last_message) if args.output_last_message else "")
    )
    is_cancelled = report.aborted or report.stop_reason in ("stopped", "cancelled", "user_cancel", "interrupted")
    terminal_payload = format_progress(
        ProgressPhase.CANCELLED if is_cancelled else ProgressPhase.COMPLETED,
        step=report.steps,
        label=report.summary,
        reason=report.stop_reason if is_cancelled else "",
        session_id=report.session,
        report_path=report_path_str,
        links=terminal_links,
        next_action=f"sqwidix run --offline --resume {report.session}" if (report.partial or report.exit_code != 0) else "",
    )
    if json_mode:
        sink.event(terminal_payload)
        resumable = bool(report.partial or report.exit_code != 0)
        item_payload: dict[str, Any] = {
            "id": "final", "type": "agent_message", "text": report.summary,
            "stop_reason": report.stop_reason, "partial": report.partial,
            "exit_code": report.exit_code, "simulated": bool(args.offline),
        }
        if resumable:
            item_payload["resume_command"] = f"harness run --offline --resume {report.session}"
        sink.event({"type": "item.completed", "item": item_payload})
        if report.exit_code == 0:
            sink.event({"type": "turn.completed", "usage": usage, "session": report.session, "simulated": bool(args.offline)})
        else:
            sink.event({"type": "turn.failed", "error": {"message": f"{report.stop_reason}: {report.summary}"},
                        "usage": usage, "stop_reason": report.stop_reason, "exit_code": report.exit_code,
                        "simulated": bool(args.offline)})
        return report.exit_code
    resume_hint = (
        f"\nпродолжить: harness run --offline --resume {report.session}"
        if (report.partial or report.exit_code != 0) else ""
    )
    env.out(
        f"\n{render_progress_line(terminal_payload)}\n"
        f"итог: {report.summary}\nпричина={report.stop_reason}  exit={report.exit_code}  "
        f"сессия: {report.session}  шагов: {report.steps}  потрачено: {report.usd:.4f} USD"
        f"{'  [partial]' if report.partial else ''}{resume_hint}"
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
    if cfg.server is not None and not args.offline:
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
        return run_server_repl(cfg, client, input_fn=env.input_fn, out_fn=env.out, approval_mode=args.mode,
                               key_resolver=kr, known_hosts_lines=kh, runner=env.runner, attach_task=args.session)
    try:
        if env.deps is None:
            env.deps = _local_deps_for_env(env)
    except ConfigError as exc:
        env.err(f"ошибка конфигурации: {exc}")
        return EXIT_USAGE
    if args.offline:
        env.err("локальный offline-режим (явно): сервер не используется, работает модель из конфигурации")
    return run_chat_repl(cfg, env.deps, client=env.client, input_fn=env.input_fn, out_fn=env.out,
                         approval_mode=args.mode, initial_session_id=args.session)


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
                from harness.upload_client import UploadError, run_upload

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
            from harness.client_session import human_line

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
    from harness.client_session import human_line

    return human_line(obj)


def _newest_local(base: Path) -> str | None:
    items = list_sessions(base)
    return items[-1]["session_id"] if items else None


def _cmd_sessions_local(env: _Env) -> int:
    args, cfg = env.args, env.cfg
    base = Path(cfg.session.dir)
    cmd = args.sessions_cmd
    try:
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
    from harness import parity_client as pc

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
    from harness.parity_client import ParityError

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
            from harness import desktop_resources, execution_policy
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


def _cmd_handoff(env: _Env) -> int:
    """Печатает долговечный терминальный статус сессии: точка чтения для следующего агента/роя."""
    args = env.args
    sid = args.session_id
    if not SESSION_ID.fullmatch(sid):
        env.err(f"недопустимое имя сессии: {sid!r}")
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
def _cmd_plan(env: _Env) -> int:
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


def _cmd_doctor(env: _Env) -> int:
    args, cfg, deps = env.args, env.cfg, env.deps
    kr = env.key_resolver
    if kr is None and args.key_file:
        kr = lambda _ref: args.key_file
    kh = env.known_hosts_lines
    if kh is None and args.known_hosts and Path(args.known_hosts).is_file():
        kh = Path(args.known_hosts).read_text(encoding="utf-8").splitlines()
    model_check = (lambda: deps.model.check()) if deps is not None else None
    jev_check = None
    local_model_error: ConfigError | None = None
    if deps is not None and hasattr(deps.bridge, "reachable"):
        jev_check = lambda: bool(deps.bridge.reachable())  # type: ignore[union-attr]
    elif deps is None and not env.server_mode:
        # The real CLI has no injected deps: doctor still checks the LOCAL model and JEV (the server profile is separate).
        try:
            model_check = _local_model(cfg).check
        except ConfigError as exc:
            local_model_error = exc
        jev_check = HttpJevBridge(cfg.jev.url, timeout=cfg.jev.timeout).reachable
    owner_client = None
    auth_error: BaseException | None = None
    if env.server_mode:
        try:
            owner_client = env.owner()
        except (OwnerClientError, ConfigError, ValueError) as exc:
            auth_error = exc
    doc = run_doctor(cfg, model_check=model_check, jev_check=jev_check, key_resolver=kr, known_hosts_lines=kh,
                     owner_client=owner_client)
    from harness.tui import DoctorCheck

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
        from harness.breakage_report import BreakageReporter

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
    if getattr(args, "cmd", None) == "init":
        return Config()
    workdir = getattr(args, "workdir", None)
    if (workdir is None and args.cmd in {"run", "status", "review", "cancel"}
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
    try:
        result = init_project(workdir, force=args.force)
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
}


def _cmd_surfaces(args: argparse.Namespace, stdout) -> int:
    manifest = surface_manifest()
    if args.json:
        _emit(manifest, stdout)
    else:
        print(format_manifest(manifest), file=stdout)
    return EXIT_OK


def _cmd_local(env: _Env) -> int:
    args = env.args
    command = args.local_cmd
    if command == "init":
        sessions_dir = args.sessions
        if sessions_dir is None:
            ws_abs = os.path.abspath(args.workspace)
            ws_tag = hashlib.sha256(ws_abs.encode("utf-8")).hexdigest()[:12]
            sessions_dir = str(Path.home() / ".sqwidix" / "local-sessions" / ws_tag)
        try:
            res = init_local(
                config_path=args.config, workspace=args.workspace, sessions=sessions_dir,
                model=args.model, model_url=args.model_url, jev_url=args.jev_url, force=args.force,
            )
        except LocalModeError as exc:
            env.err(f"ошибка локального режима: {exc}")
            return EXIT_USAGE
        if args.json:
            _emit(res.to_dict(), env.stdout)
        else:
            env.out(f"локальный профиль: {res.status} | config={res.config} | workspace={res.workspace} | sessions={res.sessions}")
        return EXIT_CONFLICT if res.status == "conflict" else EXIT_OK
    if command == "doctor":
        report = local_doctor(env.cfg)
        if args.json:
            _emit(report.to_dict(), env.stdout)
        else:
            env.out(report.format())
        return EXIT_OK if report.ok else EXIT_PARTIAL
    if command == "run":
        if getattr(args, "show_mode", False):
            _emit({"mode": mode_of(env.cfg), "config": getattr(args, "config", None)}, env.stdout)
            return EXIT_OK
        args.offline = True
        return _cmd_run(env)
    return EXIT_USAGE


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
    if argv and argv[0] == "desktop-workspace":
        from harness.desktop_workspace import main as desktop_workspace_main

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

    config_free_handlers = {"surfaces": _cmd_surfaces}
    if local_handler := config_free_handlers.get(args.cmd):
        try:
            return local_handler(args, stdout)
        except KeyboardInterrupt:
            print("прервано", file=stderr)
            return EXIT_INTERRUPTED
        except BrokenPipeError:
            return EXIT_OK

    if args.cmd == "review" and getattr(args, "review_cmd", None) != "session":
        from harness.review_cli import run_review

        try:
            return run_review(args, stdout, stderr)
        except KeyboardInterrupt:
            print("прервано", file=stderr)
            return EXIT_INTERRUPTED
        except BrokenPipeError:
            return EXIT_OK

    if args.cmd == "code-search":
        from harness.code_search import sniper_search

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
        from harness.skills_marketplace import (
            MarketplaceError,
            install_marketplace_skill,
            list_installed_skills,
            search_marketplace,
        )

        try:
            if args.skills_cmd == "search":
                found = search_marketplace(args.query, registry_url=args.registry, limit=args.limit)
                if args.json:
                    _emit({"skills": [s.to_dict() for s in found]}, stdout)
                else:
                    for s in found:
                        print(f"{s.name}: {s.description}", file=stdout)
                return EXIT_OK
            if args.skills_cmd == "install":
                root = Path(args.root) if args.root else None
                res = install_marketplace_skill(
                    args.slug,
                    registry_url=args.registry,
                    target_root=root,
                    target=getattr(args, "target", "harness"),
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
                        },
                        stdout,
                    )
                else:
                    print(f"установлен {res.name} -> {res.skill_file}", file=stdout)
                return EXIT_OK
            if args.skills_cmd == "list":
                root = Path(args.root) if args.root else None
                items = list_installed_skills(target_root=root)
                if args.json:
                    _emit({"skills": items}, stdout)
                else:
                    for item in items:
                        print(f"{item.get('name')}: {item.get('description', '')}", file=stdout)
                return EXIT_OK
        except MarketplaceError as exc:
            if args.json:
                _emit({"type": "error", "message": str(exc)}, stdout)
            else:
                print(f"ошибка маркетплейса: {exc}", file=stderr)
            return EXIT_USAGE

    try:
        cfg = _resolve_cli_config(args)
    except (ConfigError, OSError) as exc:
        if (args.cmd == "local" and (args.local_cmd == "init" or (args.local_cmd == "run" and getattr(args, "mode", False)))):
            cfg = Config()
        else:
            print(f"ошибка конфигурации: {exc}", file=stderr)
            if args.cmd in {"run", *_PROJECT_HANDLERS} and args.json:
                _emit({"type": "error", "message": str(exc), "exit_code": EXIT_USAGE}, stdout)
            return EXIT_USAGE

    if owner_factory is None:
        def owner_factory(config: Config):
            return open_owner_client(config, environ=environ)

    env = _Env(cfg, args, deps, client, runner, key_resolver, known_hosts_lines, input_fn, stdin, stdout, stderr,
               environ, owner_factory, parser)
    handlers = {"run": _cmd_run, "chat": _cmd_chat, "sync": _cmd_sync, "sessions": _cmd_sessions,
                "server": _cmd_server, "parity": _cmd_parity, "plan": _cmd_plan, "doctor": _cmd_doctor,
                "handoff": _cmd_handoff,
                "desktop-resources": _cmd_owner_settings, "execution-policy": _cmd_owner_settings}
    handlers["local"] = _cmd_local
    handlers["self-install"] = _cmd_self_install

    def _cmd_sidecar(e: _Env) -> int:
        from harness.sidecar import SidecarServer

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
