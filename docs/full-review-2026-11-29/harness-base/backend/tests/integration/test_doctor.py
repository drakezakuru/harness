"""Проверка готовности установки (`python -m swarmdeck.doctor`): на пустой и на настроенной системе, без сети (PostgreSQL)."""

import os
import uuid

import psycopg
import pytest
from test_backup_restore import conninfo_of, source  # noqa: F401

from swarmdeck import doctor
from swarmdeck.config import load_settings
from swarmdeck.db.roles import BACKUP, RETENTION, RUNTIME
from swarmdeck.doctor import Level

pytestmark = pytest.mark.pg
OWNER = str(uuid.UUID(int=7))
RESTORE_TEST_ROLE = "swd_doctor_restore_test"


def write_secret(tmp_path, name, value):
    path = tmp_path / name
    path.write_bytes(value)
    os.chmod(path, 0o600)
    return str(path)


def settings_for(tmp_path, **extra):
    base = {
        "SWARMDECK_DATABASE_URL": "postgresql+asyncpg://u:synthetic-pw@127.0.0.1/db", "SWARMDECK_OWNER_ID": OWNER,
        "SWARMDECK_CSRF_KEY_FILE": write_secret(tmp_path, "csrf", b"c" * 40), "SWARMDECK_FEED_KEY_FILE": write_secret(tmp_path, "feed", b"f" * 40),
    }
    return load_settings({**base, **extra})


def as_roles(pg_db, *kinds):
    """Подключения тестовой БД под нужной ролью (суперпользователь + SET ROLE); незаданные в настройках виды недоступны, как в боевом коде."""
    if "restore_test" in kinds:
        with psycopg.connect(pg_db.sync_conninfo, autocommit=True) as admin:
            admin.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'swd_doctor_restore_test') "
                "THEN CREATE ROLE swd_doctor_restore_test CREATEDB; END IF; END $$"
            )
            admin.execute(f"ALTER ROLE {RESTORE_TEST_ROLE} CREATEDB")
    roles = {"runtime": RUNTIME, "backup": BACKUP, "retention": RETENTION, "migration": None, "restore_test": RESTORE_TEST_ROLE}

    def connect(kind):
        if kind not in kinds:
            raise KeyError(kind)
        conn = psycopg.connect(pg_db.sync_conninfo, autocommit=True)
        if roles[kind]:
            conn.execute(f'SET ROLE "{roles[kind]}"')
        return conn

    return connect


def titles(checks, level):
    return [c.title for c in checks if c.level is level]


def test_the_report_describes_a_barely_configured_system_without_failures_but_with_clear_next_steps(tmp_path, pg_db):
    settings = settings_for(tmp_path)
    checks = doctor.run_checks(settings, as_roles(pg_db, "runtime"))
    assert titles(checks, Level.fail) == []
    warned = " | ".join(titles(checks, Level.warn))
    for expected in ("Пароль владельца не задан", "Очередь задач не стартует", "Нет включённого ключа", "Список официальных сайтов пуст", "Резервные копии не настроены",
                     "Очистка по сроку не включена", "Проверка восстановления не включена", "Версия схемы базы не проверена"):
        assert expected in warned
    assert "✅ База доступна рабочей роли" in doctor.format_report(checks) and "Итого: ошибок 0" in doctor.format_report(checks)


def test_a_configured_system_passes_and_the_checks_detect_wrong_roles_and_paths(source, tmp_path, pg_db):  # noqa: F811
    target, _, _ = source
    store = tmp_path / "store"
    store.mkdir(mode=0o700)
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    dsn = pg_db.sync_conninfo
    settings = settings_for(
        tmp_path, SWARMDECK_ARTIFACT_DIR=str(store), SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()),
        SWARMDECK_BACKUP_DIR=str(backups), SWARMDECK_BACKUP_DSN_FILE=write_secret(tmp_path, "bk", dsn.encode()),
        SWARMDECK_RETENTION_DSN_FILE=write_secret(tmp_path, "ret", b"postgresql+asyncpg://u:synthetic@127.0.0.1/db"),
        SWARMDECK_RESTORE_TEST_DSN_FILE=write_secret(tmp_path, "rt", dsn.encode()),
    )
    connect = as_roles(pg_db, "runtime", "backup", "retention", "restore_test")
    checks = doctor.run_checks(settings, connect)
    assert titles(checks, Level.fail) == [], doctor.format_report(checks)
    ok = " | ".join(titles(checks, Level.ok))
    for expected in ("Схема базы на последней версии", "Рабочая роль не может менять схему", "Каталог артефактов закрыт", "Инструменты pg_dump", "Места для бэкапа достаточно",
                     "Роль очистки может удалять", "Роль проверки восстановления может создавать"):
        assert expected in ok
    for role in (RUNTIME, RETENTION, BACKUP, "swarmdeck_migrator", "restore_test"):
        assert f"Матрица прав БД ({role}): в порядке" in ok

    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute("GRANT UPDATE ON outbox_events TO swarmdeck_runtime")
        admin.execute("REVOKE DELETE ON findings FROM swarmdeck_retention")
        admin.execute("GRANT DELETE ON findings TO swarmdeck_backup")
        admin.execute(f"GRANT SELECT ON findings TO {RESTORE_TEST_ROLE}")
    mismatched = doctor.run_checks(settings, connect)
    failed_matrix = " | ".join(titles(mismatched, Level.fail))
    assert f"Расхождение матрицы прав БД ({RUNTIME})" in failed_matrix
    assert f"Расхождение матрицы прав БД ({RETENTION})" in failed_matrix
    assert f"Расхождение матрицы прав БД ({BACKUP})" in failed_matrix
    assert "Расхождение матрицы прав БД (restore_test)" in failed_matrix
    report = doctor.format_report(mismatched)
    assert "лишний доступ к таблице outbox_events: UPDATE" in report
    assert "не хватает доступа к таблице findings: DELETE" in report
    assert "лишний доступ к таблице findings: DELETE" in report
    assert "synthetic" not in report and "postgresql" not in report

    store.chmod(0o755)
    backups.chmod(0o755)
    broken = doctor.run_checks(settings, connect)
    assert "Каталог артефактов открыт другим пользователям (права 755)" in " | ".join(titles(broken, Level.fail))
    assert "Каталог бэкапов открыт другим пользователям" in " | ".join(titles(broken, Level.fail))

    def superuser_runtime(kind):  # рабочий процесс подключён суперпользователем: должно быть замечено
        if kind != "runtime":
            raise KeyError(kind)
        return psycopg.connect(dsn, autocommit=True)

    minimal = settings_for(tmp_path)
    assert "У рабочей роли слишком много прав" in " | ".join(titles(doctor.run_checks(minimal, superuser_runtime), Level.fail))


def test_the_local_host_mode_is_reported_as_a_limited_mode_not_as_a_missing_hostctl(tmp_path, pg_db):
    full = {
        "SWARMDECK_WORKER": "1", "SWARMDECK_LOCAL_HOST": "1", "SWARMDECK_AGENT_MODEL": "smart",
        "SWARMDECK_MASTER_KEY_FILE": write_secret(tmp_path, "m", b"m" * 32), "SWARMDECK_HMAC_KEY_FILE": write_secret(tmp_path, "h", b"h" * 32),
        "SWARMDECK_ARTIFACT_DIR": str(tmp_path / "a"), "SWARMDECK_TOOLS_PRODUCER_ID": "00000000-0000-4000-8000-000000000072",
    }
    before = " | ".join(titles(doctor.run_checks(settings_for(tmp_path, **full), as_roles(pg_db, "runtime")), Level.warn))
    assert "Готовность ещё не выставлена" in before and "Очередь задач не стартует" not in before
    with psycopg.connect(pg_db.sync_conninfo, autocommit=True) as conn:
        conn.execute("UPDATE host_context SET environment = 'local_host', revision = revision + 1")
    after = " | ".join(titles(doctor.run_checks(settings_for(tmp_path, **full), as_roles(pg_db, "runtime")), Level.warn))
    assert "Режим без hostctl" in after


def test_an_unreachable_database_is_reported_without_leaking_the_connection_string(tmp_path, pg_db):
    settings = settings_for(tmp_path)

    def unreachable(kind):
        raise psycopg.OperationalError("connection to server at 127.0.0.1 failed: password synthetic-pw")

    report = doctor.format_report(doctor.run_checks(settings, unreachable))
    assert "База недоступна" in report or "база недоступна" in report
    assert "synthetic-pw" not in report and "127.0.0.1" not in report


def test_libpq_arguments_come_from_urls_and_conninfo_without_the_driver_name():
    assert doctor.libpq_args("postgresql+asyncpg://swarmdeck_login:p%40ss@db.internal:5433/swarmdeck") == {
        "host": "db.internal", "port": "5433", "user": "swarmdeck_login", "password": "p@ss", "dbname": "swarmdeck"}
    assert doctor.libpq_args("host=/var/run/postgresql user=bk")["user"] == "bk"


def test_main_refuses_broken_settings_without_a_traceback(monkeypatch, capsys):
    monkeypatch.delenv("SWARMDECK_DATABASE_URL", raising=False)
    monkeypatch.setenv("SWARMDECK_OWNER_ID", OWNER)
    assert doctor.main() == 2 and "Настройки" in capsys.readouterr().err


def _store_fingerprint(pg_db, version):
    with psycopg.connect(pg_db.sync_conninfo, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO credentials (credential_id, provider, zone, kind, label, secret_ciphertext, secret_nonce, crypto_version, key_version, secret_hmac, hmac_version)"
            " VALUES (%s, 'synthetic', 'owner', 'api_key', 'k', %s, %s, 'aes-256-gcm-v1', 1, %s, %s)",
            (uuid.uuid4(), os.urandom(40), os.urandom(12), os.urandom(32), version),
        )


def test_the_hmac_key_version_must_match_the_stored_fingerprints(tmp_path, pg_db):
    keys = {"SWARMDECK_MASTER_KEY_FILE": write_secret(tmp_path, "master", os.urandom(32)), "SWARMDECK_HMAC_KEY_FILE": write_secret(tmp_path, "hmac", os.urandom(32))}
    connect = as_roles(pg_db, "runtime")
    assert doctor.check_hmac(connect, settings_for(tmp_path)) == []  # ключи не заданы — проверять нечего
    empty = doctor.check_hmac(connect, settings_for(tmp_path, **keys))
    assert [c.level for c in empty] == [Level.ok]
    _store_fingerprint(pg_db, 1)
    assert [c.level for c in doctor.check_hmac(connect, settings_for(tmp_path, **keys))] == [Level.ok]
    wrong = doctor.check_hmac(connect, settings_for(tmp_path, SWARMDECK_HMAC_KEY_VERSION="2", **keys))
    assert [c.level for c in wrong] == [Level.fail] and "версии 1" in wrong[0].title and "rotate_hmac" in wrong[0].hint


def test_the_runtime_privilege_matrix_flags_structural_rights_and_unexpected_deletes(tmp_path, pg_db):
    runtime = as_roles(pg_db, "runtime")
    clean = doctor.run_checks(settings_for(tmp_path), runtime)
    assert not any("DELETE вне согласованного" in t or "TRUNCATE" in t for t in titles(clean, Level.warn) + titles(clean, Level.fail))
    with psycopg.connect(pg_db.sync_conninfo, autocommit=True) as conn:
        conn.execute("GRANT DELETE ON findings TO swarmdeck_runtime")
        conn.execute("GRANT TRUNCATE ON findings TO swarmdeck_runtime")
    flagged = doctor.run_checks(settings_for(tmp_path), runtime)
    assert "У рабочей роли есть DELETE вне согласованного списка" in " | ".join(titles(flagged, Level.warn))
    assert "У рабочей роли есть TRUNCATE, TRIGGER или REFERENCES" in " | ".join(titles(flagged, Level.fail))


def test_sandbox_checks_name_an_empty_chain_and_a_missing_host_service(tmp_path):
    import dataclasses

    from swarmdeck.config import SandboxSettings

    base = settings_for(tmp_path)
    assert "Песочницы (роль coder): выключены" in " | ".join(titles(doctor.check_sandbox(base), Level.warn))
    sock = tmp_path / "sandbox.sock"
    box = SandboxSettings(
        socket=str(sock), image="swarmdeck-sandbox@sha256:" + "a" * 64, workroot="/srv/x", network="swarmdeck-agents",
        gateway_url="http://172.30.0.1:8100", chain={}, user="1000:1000",
    )
    checks = doctor.check_sandbox(dataclasses.replace(base, sandbox=box))
    warned = " | ".join(titles(checks, Level.warn))
    assert "Песочницы (роль coder): включены" in " | ".join(titles(checks, Level.ok))
    assert "Цепочка CLI-кодеров пуста" in warned and "Служба песочниц (hostctl) не отвечает" in warned
    sock.touch()
    ready = dataclasses.replace(base, sandbox=dataclasses.replace(box, chain={"opencode": {"argv": ["opencode"]}}))
    assert titles(doctor.check_sandbox(ready), Level.warn) == []
