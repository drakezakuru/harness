"""Проверка готовности установки: `python -m swarmdeck.doctor` (те же переменные окружения, что у `serve`).

Только читает: база, файлы, права ролей, наличие инструментов бэкапа. В сеть не ходит (Telegram и провайдеров не проверяет), ничего
не создаёт и не меняет. Секреты и строки подключения в вывод не попадают — только названия пунктов и подсказки."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from sqlalchemy.engine import make_url

from swarmdeck.config import ConfigError, Settings, load_settings
from swarmdeck.db import grants as role_grants
from swarmdeck.db.grants._introspect import (
    COLUMN_PRIVILEGES as _COLUMN_PRIVILEGES,
)
from swarmdeck.db.grants._introspect import (
    SEQUENCE_PRIVILEGES as _SEQUENCE_PRIVILEGES,
)
from swarmdeck.db.grants._introspect import (
    TABLE_PRIVILEGES as _TABLE_PRIVILEGES,
)
from swarmdeck.db.roles import BACKUP, MIGRATOR, RETENTION, RUNTIME
from swarmdeck.ops.backup import BackupError, _tool
from swarmdeck.ops.restore import schema_heads


class Level(StrEnum):
    ok = "ok"
    warn = "warn"
    fail = "fail"


@dataclass(frozen=True)
class Check:
    level: Level
    title: str
    hint: str = ""


ICON = {Level.ok: "✅", Level.warn: "⚠", Level.fail: "❌"}
Connect = Callable[[str], psycopg.Connection]


def libpq_args(value: str) -> dict[str, str]:
    """URL SQLAlchemy (`postgresql+asyncpg://…`) или libpq-строка → параметры psycopg."""
    if "://" not in value:
        return {k: str(v) for k, v in conninfo_to_dict(value).items()}
    url = make_url(value)
    args = {"host": url.host, "port": url.port, "user": url.username, "password": url.password, "dbname": url.database, **url.query}
    return {k: str(v) for k, v in args.items() if v is not None}


def default_connect(settings: Settings, env: dict[str, str]) -> Connect:
    sources = {
        "runtime": settings.database_url, "retention": settings.retention_url, "backup": settings.backup_dsn,
        "restore_test": settings.restore_test_dsn, "migration": env.get("SWARMDECK_MIGRATION_DSN") or None,
    }

    def connect(kind: str) -> psycopg.Connection:
        value = sources[kind]
        if value is None:
            raise KeyError(kind)
        return psycopg.connect(make_conninfo(**libpq_args(value)), connect_timeout=5, autocommit=True)

    return connect


def _scalar(conn: psycopg.Connection, query: str, *params):
    row = conn.execute(query, params).fetchone()
    return None if row is None else row[0]


def _guarded(title: str, probe: Callable[[], Check | list[Check]]) -> list[Check]:
    try:
        result = probe()
    except psycopg.OperationalError:
        return [Check(Level.fail, title, "база недоступна с этими настройками (адрес, логин или пароль)")]
    except (psycopg.Error, OSError, BackupError) as exc:
        return [Check(Level.fail, title, f"не удалось проверить ({type(exc).__name__})")]
    return result if isinstance(result, list) else [result]


# Согласованный список выводится из деклараций (swarmdeck/db/grants), чтобы не дублировать матрицу.
RUNTIME_DELETE_ALLOWED = role_grants.delete_allowed(RUNTIME)
_TABLE_PRIVILEGE_SQL = (
    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND has_table_privilege(current_user, c.oid, %s) ORDER BY 1"
)


def check_runtime(connect: Connect) -> list[Check]:
    def probe() -> list[Check]:
        with connect("runtime") as conn:
            conn.execute("SELECT 1")
            can_create = _scalar(conn, "SELECT has_schema_privilege(current_user, 'public', 'CREATE')")
            can_delete = _scalar(conn, "SELECT has_table_privilege(current_user, 'outbox_events', 'DELETE')")
            deletable = {row[0] for row in conn.execute(_TABLE_PRIVILEGE_SQL, ("DELETE",)).fetchall()}
            structural = sorted({row[0] for kind in ("TRUNCATE", "TRIGGER", "REFERENCES") for row in conn.execute(_TABLE_PRIVILEGE_SQL, (kind,)).fetchall()})
        checks = [Check(Level.ok, "База доступна рабочей роли")]
        if structural:
            checks.append(Check(Level.fail, "У рабочей роли есть TRUNCATE, TRIGGER или REFERENCES", "таблицы: " + ", ".join(structural[:10])))
        excess = sorted(deletable - RUNTIME_DELETE_ALLOWED)
        if excess and not can_create and not can_delete:
            checks.append(Check(Level.warn, "У рабочей роли есть DELETE вне согласованного списка", "таблицы: " + ", ".join(excess[:10]) + " — проверьте миграцию"))
        if can_create or can_delete:
            checks.append(Check(Level.fail, "У рабочей роли слишком много прав", "она не должна создавать таблицы и удалять данные: выдайте рабочему процессу логин роли swarmdeck_runtime"))
        else:
            checks.append(Check(Level.ok, "Рабочая роль не может менять схему и удалять данные"))
        return checks

    return _guarded("База (рабочая роль)", probe)


def _matrix_expectations(role: str, tables: set[str], sequences: set[str]):
    if role in (RUNTIME, RETENTION):
        declared = role_grants.for_role(role)
        table_grants, sequence_grants = declared.tables, declared.sequences
    elif role == BACKUP:
        table_grants = {table: frozenset({"SELECT"}) for table in tables}
        sequence_grants = {sequence: frozenset({"SELECT"}) for sequence in sequences}
    elif role == MIGRATOR:
        table_grants = {table: frozenset(_TABLE_PRIVILEGES) for table in tables}
        sequence_grants = {sequence: frozenset(_SEQUENCE_PRIVILEGES) for sequence in sequences}
    else:  # restore-test login: CREATEDB is checked separately; it reads no application objects.
        table_grants, sequence_grants = {}, {}
    return table_grants, sequence_grants


def _role_matrix_check(conn: psycopg.Connection, role: str, label: str | None = None) -> Check:
    title_role = label or role
    if not _scalar(conn, "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", role):
        return Check(Level.fail, f"Матрица прав БД ({title_role}) расходится", "роль отсутствует в PostgreSQL")

    tables = {row[0] for row in conn.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')"
    ).fetchall()}
    sequences = {row[0] for row in conn.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'S'"
    ).fetchall()}
    expected_tables, expected_sequences = _matrix_expectations(role, tables, sequences)
    actual_tables = {
        (table, privilege) for table, privilege in conn.execute(
            "SELECT c.relname, p.privilege FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN unnest(%s::text[]) AS p(privilege) "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND has_table_privilege(%s, c.oid, p.privilege)",
            (list(_TABLE_PRIVILEGES), role),
        ).fetchall()
    }
    actual_sequences = {
        (sequence, privilege) for sequence, privilege in conn.execute(
            "SELECT c.relname, p.privilege FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN unnest(%s::text[]) AS p(privilege) "
            "WHERE n.nspname = 'public' AND c.relkind = 'S' "
            "AND has_sequence_privilege(%s, c.oid, p.privilege)",
            (list(_SEQUENCE_PRIVILEGES), role),
        ).fetchall()
    }
    actual_columns = {
        (table, column, privilege) for table, column, privilege in conn.execute(
            "SELECT c.relname, a.attname, p.privilege FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid "
            "CROSS JOIN unnest(%s::text[]) AS p(privilege) "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "AND has_column_privilege(%s, c.oid, a.attnum, p.privilege) "
            "AND NOT has_table_privilege(%s, c.oid, p.privilege)",
            (list(_COLUMN_PRIVILEGES), role, role),
        ).fetchall()
    }

    expected_columns = {
        (table, column, privilege)
        for (table, privilege), names in role_grants.columns(role).items()
        for column in names
    }

    differences: list[str] = []
    for table in sorted(expected_tables.keys() - tables):
        differences.append(f"нет таблицы {table}")
    expected_table_items = {(table, privilege) for table, grants in expected_tables.items() for privilege in grants}
    for table, privilege in sorted(actual_tables - expected_table_items):
        differences.append(f"лишний доступ к таблице {table}: {privilege}")
    for table, privilege in sorted(expected_table_items - actual_tables):
        differences.append(f"не хватает доступа к таблице {table}: {privilege}")
    expected_sequence_items = {(sequence, privilege) for sequence, grants in expected_sequences.items() for privilege in grants}
    for sequence, privilege in sorted(actual_sequences - expected_sequence_items):
        differences.append(f"лишний доступ к последовательности {sequence}: {privilege}")
    for sequence, privilege in sorted(expected_sequence_items - actual_sequences):
        differences.append(f"не хватает доступа к последовательности {sequence}: {privilege}")
    for table, column, privilege in sorted(actual_columns - expected_columns):
        differences.append(f"лишний доступ к столбцу {table}.{column}: {privilege}")
    for table, column, privilege in sorted(expected_columns - actual_columns):
        differences.append(f"не хватает доступа к столбцу {table}.{column}: {privilege}")
    if not differences:
        return Check(Level.ok, f"Матрица прав БД ({title_role}): в порядке")
    suffix = f"; и ещё {len(differences) - 8}" if len(differences) > 8 else ""
    return Check(Level.fail, f"Расхождение матрицы прав БД ({title_role})", "; ".join(differences[:8]) + suffix)


def check_privilege_matrix(connect: Connect, settings: Settings) -> list[Check]:
    def probe() -> list[Check]:
        checks: list[Check] = []
        with connect("runtime") as conn:
            checks.extend(_role_matrix_check(conn, role) for role in (RUNTIME, RETENTION, BACKUP, MIGRATOR))
        if settings.restore_test_dsn:
            with connect("restore_test") as conn:
                restore_role = str(_scalar(conn, "SELECT current_user"))
                checks.append(_role_matrix_check(conn, restore_role, "restore_test"))
        return checks

    return _guarded("Матрица прав БД", probe)


def check_schema(connect: Connect) -> list[Check]:
    for kind in ("backup", "migration"):
        try:
            with connect(kind) as conn:
                current = str(_scalar(conn, "SELECT version_num FROM alembic_version"))
        except KeyError:
            continue
        except psycopg.Error as exc:
            return [Check(Level.fail, "Версия схемы базы", f"не удалось прочитать ({type(exc).__name__})")]
        heads = schema_heads()
        if current in heads:
            return [Check(Level.ok, f"Схема базы на последней версии ({current})")]
        return [Check(Level.fail, f"Схема базы {current}, а код ждёт {', '.join(sorted(heads))}", "выполните alembic upgrade head от роли владельца схемы (или обновите код)")]
    return [Check(Level.warn, "Версия схемы базы не проверена", "нужен SWARMDECK_BACKUP_DSN_FILE или SWARMDECK_MIGRATION_DSN: у рабочей роли доступа к версии нет")]


def check_owner(connect: Connect, settings: Settings) -> list[Check]:
    def probe() -> list[Check]:
        with connect("runtime") as conn:
            has_password = _scalar(conn, "SELECT count(*) FROM owner_credentials WHERE owner_id = %s", settings.owner_id)
            paused, ready = conn.execute("SELECT paused, dispatch_ready FROM system_control").fetchone()
            environment = _scalar(conn, "SELECT environment FROM host_context")
        checks = [Check(Level.ok, "Пароль владельца задан") if has_password else Check(Level.warn, "Пароль владельца не задан", "python -m swarmdeck.set_password")]
        if paused:
            checks.append(Check(Level.warn, "Система на паузе", "снимите паузу в боте или панели, когда убедитесь, что всё в порядке"))
        if environment == "local_host":
            checks.append(Check(Level.warn, "Режим без hostctl (SWARMDECK_LOCAL_HOST): сеть хостом не проверена", "допустимо только для ролей без песочницы (исследователь, искатель); песочницы и браузер требуют hostctl"))
        elif not ready and settings.local_host:
            checks.append(Check(Level.warn, "Готовность ещё не выставлена", "рабочий процесс с SWARMDECK_LOCAL_HOST=1 выставит её после запуска; проверьте, что он работает"))
        elif not ready:
            checks.append(Check(Level.warn, "Очередь задач не стартует: нет готовности сети", "её выставляет служба hostctl (C14), либо режим SWARMDECK_LOCAL_HOST=1 для ролей без песочницы; без неё задачи и фоновые job'ы не запускаются"))
        return checks

    return _guarded("Владелец и состояние системы", probe)


def check_setup(connect: Connect) -> list[Check]:
    def probe() -> list[Check]:
        with connect("runtime") as conn:
            keys = _scalar(conn, "SELECT count(*) FROM credentials WHERE manual_enabled")
            domains = _scalar(conn, "SELECT count(*) FROM official_domains")
            profiles = _scalar(conn, "SELECT count(*) FROM search_profiles WHERE enabled")
        return [
            Check(Level.ok, "Есть включённый ключ провайдера") if keys else Check(Level.warn, "Нет включённого ключа провайдера", "панель → Ключи"),
            Check(Level.ok, "Указаны официальные сайты сервисов") if domains else Check(Level.warn, "Список официальных сайтов пуст", "пока он пуст, условия находок не будут «подтверждены» (панель → Обходы)"),
            Check(Level.ok, "Есть включённый профиль обхода") if profiles else Check(Level.warn, "Нет профиля обхода", "панель → Обходы"),
        ]

    return _guarded("Первичная настройка", probe)


def check_hmac(connect: Connect, settings: Settings) -> list[Check]:
    """Хранимые отпечатки секретов должны быть посчитаны ключом той версии, что в настройках (иначе служба не стартует)."""
    if settings.hmac_key_file is None:
        return []

    def probe() -> list[Check]:
        with connect("runtime") as conn:
            used = {row[0] for row in conn.execute("SELECT DISTINCT hmac_version FROM credentials WHERE secret_hmac IS NOT NULL").fetchall()}
        stale = sorted(used - {settings.hmac_key_version})
        if not stale:
            return [Check(Level.ok, f"Ключ отпечатков секретов: версия {settings.hmac_key_version}")]
        return [Check(
            Level.fail, f"Отпечатки секретов посчитаны ключом версии {', '.join(map(str, stale))}, а в настройках {settings.hmac_key_version}",
            "python -m swarmdeck.rotate_hmac или верните прежние ключ и SWARMDECK_HMAC_KEY_VERSION: со смесью версий служба не стартует",
        )]

    return _guarded("Ключ отпечатков секретов", probe)


def check_components(settings: Settings) -> list[Check]:
    def flag(on: bool, name: str, hint: str) -> Check:
        return Check(Level.ok, f"{name}: включено") if on else Check(Level.warn, f"{name}: выключено", hint)

    return [
        flag(settings.master_key_file is not None, "Приём ключей провайдеров и шлюз", "нужны SWARMDECK_MASTER_KEY_FILE и SWARMDECK_HMAC_KEY_FILE"),
        flag(settings.worker, "Рабочий цикл (помощники)", "SWARMDECK_WORKER=1 и SWARMDECK_AGENT_MODEL"),
        flag(settings.bot, "Telegram-бот", "SWARMDECK_BOT=1, токен и SWARMDECK_OWNER_TG_ID (связь с Telegram здесь не проверяется)"),
        flag(settings.search_url is not None, "Поиск по интернету (SearXNG)", "SWARMDECK_SEARCH_URL: без него помощники не ищут"),
    ]


def check_sandbox(settings: Settings) -> list[Check]:
    box = settings.sandbox
    if box is None:
        return [Check(Level.warn, "Песочницы (роль coder): выключены", "SWARMDECK_SANDBOX_*: без них задачи coder не исполняются")]
    checks = [Check(Level.ok, "Песочницы (роль coder): включены")]
    if not box.chain:
        checks.append(Check(Level.warn, "Цепочка CLI-кодеров пуста", "какие CLI запускать, решает владелец (SWARMDECK_SANDBOX_CHAIN_FILE) — без них задача coder завершится ошибкой"))
    if not Path(box.socket).exists():
        checks.append(Check(Level.warn, "Служба песочниц (hostctl) не отвечает", "нет сокета службы: запустите swarmdeck-hostctl — без неё coder-задачи не стартуют"))
    return checks


def check_artifacts(settings: Settings) -> list[Check]:
    if settings.artifact_dir is None:
        return [Check(Level.warn, "Каталог артефактов не задан", "SWARMDECK_ARTIFACT_DIR: без него файлы задач не сохраняются")]
    path = Path(settings.artifact_dir)
    if not path.is_dir():
        return [Check(Level.fail, "Каталога артефактов нет", "создайте его с правами 700 или запустите serve один раз")]
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        return [Check(Level.fail, f"Каталог артефактов открыт другим пользователям (права {mode:o})", "chmod 700")]
    return [Check(Level.ok, "Каталог артефактов закрыт (700)") if os.access(path, os.W_OK) else Check(Level.fail, "В каталог артефактов нельзя писать")]


def check_backup(connect: Connect, settings: Settings) -> list[Check]:
    if settings.backup_dir is None or settings.backup_dsn is None:
        return [Check(Level.warn, "Резервные копии не настроены", "SWARMDECK_BACKUP_DIR и SWARMDECK_BACKUP_DSN_FILE: без них бэкапа нет")]

    def probe() -> list[Check]:
        checks: list[Check] = []
        for tool in ("pg_dump", "pg_restore"):
            _tool(tool)  # BackupError, если нет
        checks.append(Check(Level.ok, "Инструменты pg_dump и pg_restore найдены"))
        with connect("backup") as conn:
            size = int(_scalar(conn, "SELECT pg_database_size(current_database())"))
            can_read = _scalar(conn, "SELECT pg_has_role(current_user, 'pg_read_all_data', 'USAGE')")
            bypass = _scalar(conn, "SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = current_user")
        checks.append(Check(Level.ok, "Роль бэкапа читает данные") if can_read else Check(Level.fail, "Роль бэкапа не читает все таблицы", "нужно членство в pg_read_all_data (swarmdeck_backup)"))
        if not bypass:
            checks.append(Check(Level.fail, "Логину бэкапа не хватает BYPASSRLS", "без него pg_dump падает на таблицах с защитой строк и бэкап не создаётся: ALTER ROLE <логин> BYPASSRLS от администратора"))
        directory = Path(settings.backup_dir)
        if not directory.exists():
            checks.append(Check(Level.warn, "Каталога бэкапов ещё нет", "будет создан при первом бэкапе (права 700)"))
            directory = directory.parent
        elif stat.S_IMODE(directory.stat().st_mode) & 0o077:
            checks.append(Check(Level.fail, "Каталог бэкапов открыт другим пользователям", "chmod 700"))
        free = shutil.disk_usage(directory).free
        checks.append(Check(Level.ok, "Места для бэкапа достаточно") if free >= size * 2 else Check(Level.fail, "Мало места для бэкапа", f"нужно не меньше двух размеров базы ({size * 2 // 2**20} МБ), свободно {free // 2**20} МБ"))
        return checks

    return _guarded("Резервные копии", probe)


def check_retention(connect: Connect, settings: Settings) -> list[Check]:
    if settings.retention_url is None:
        return [Check(Level.warn, "Очистка по сроку не включена", "SWARMDECK_RETENTION_DSN_FILE: без неё лента, исходящие и старые карточки копятся без предела")]

    def probe() -> list[Check]:
        with connect("retention") as conn:
            can = _scalar(conn, "SELECT has_table_privilege(current_user, 'outbox_events', 'DELETE') AND has_table_privilege(current_user, 'findings', 'DELETE')")
        return [Check(Level.ok, "Роль очистки может удалять по сроку") if can else Check(Level.fail, "Роль очистки не может удалять", "логин должен входить в роль swarmdeck_retention")]

    return _guarded("Очистка по сроку", probe)


def check_restore_test(connect: Connect, settings: Settings) -> list[Check]:
    if settings.restore_test_dsn is None:
        return [Check(Level.warn, "Проверка восстановления не включена", "SWARMDECK_RESTORE_TEST_DSN_FILE: без неё бэкап впервые проверяется в момент аварии")]

    def probe() -> list[Check]:
        with connect("restore_test") as conn:
            can = _scalar(conn, "SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user")
        return [Check(Level.ok, "Роль проверки восстановления может создавать временную БД") if can else Check(Level.fail, "Роли проверки восстановления не хватает права CREATEDB")]

    return _guarded("Проверка восстановления", probe)


def run_checks(settings: Settings, connect: Connect) -> list[Check]:
    return [
        *check_components(settings), *check_sandbox(settings), *check_runtime(connect), *check_schema(connect), *check_owner(connect, settings), *check_setup(connect), *check_hmac(connect, settings),
        *check_privilege_matrix(connect, settings), *check_artifacts(settings), *check_backup(connect, settings), *check_retention(connect, settings), *check_restore_test(connect, settings),
    ]


def format_report(checks: list[Check]) -> str:
    lines = [f"{ICON[c.level]} {c.title}" + (f" — {c.hint}" if c.hint else "") for c in checks]
    fails = sum(c.level is Level.fail for c in checks)
    warns = sum(c.level is Level.warn for c in checks)
    lines.append("")
    lines.append(f"Итого: ошибок {fails}, замечаний {warns}, в порядке {len(checks) - fails - warns}." + (" Исправьте ошибки до запуска." if fails else ""))
    return "\n".join(lines)


def main() -> int:
    env = dict(os.environ)
    try:
        settings = load_settings(env)
    except ConfigError as exc:
        print(f"❌ Настройки: {exc}", file=sys.stderr)
        return 2
    checks = run_checks(settings, default_connect(settings, env))
    print(format_report(checks))
    return 1 if any(c.level is Level.fail for c in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
