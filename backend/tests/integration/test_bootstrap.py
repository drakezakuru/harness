"""Установка с нуля: bootstrap (база, логины, секретные файлы) → миграции → пароль владельца → doctor. Настоящие логины по паролю (PostgreSQL)."""

import os
import secrets
import stat
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from swarmdeck import doctor, set_password
from swarmdeck.config import load_settings
from swarmdeck.db.bootstrap import KEY_FILES, LOGINS, bootstrap
from swarmdeck.doctor import Level
from swarmdeck.ops.backup import PgTarget, create_backup
from swarmdeck.ops.restore_check import check_restore

pytestmark = pytest.mark.pg
BACKEND = Path(__file__).resolve().parents[2]


def parse_env(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line)


@pytest.fixture
def instance(pg_admin, tmp_path):
    parts, admin = pg_admin
    suffix = secrets.token_hex(3)
    db, prefix = f"swd_boot_{os.getpid()}_{suffix}", f"swdb{suffix}"
    port = int(admin.execute("SHOW port").fetchone()[0])
    info = {"conninfo": PgTarget(parts, "postgres").conninfo(), "db": db, "prefix": prefix, "port": port, "out": tmp_path / "secrets"}
    yield info
    admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db)))
    for login in LOGINS:
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(f"{prefix}_{login.suffix}")))


def run_bootstrap(info):
    return bootstrap(info["conninfo"], db=info["db"], prefix=info["prefix"], out=info["out"], host="127.0.0.1", port=info["port"], owner_id=uuid.UUID(int=7))


def tcp_login_works(env_file: Path) -> bool:
    try:
        psycopg.connect(doctor.make_conninfo(**doctor.libpq_args(parse_env(env_file)["SWARMDECK_DATABASE_URL"])), connect_timeout=3).close()
    except psycopg.OperationalError:
        return False
    return True


def test_files_and_logins_are_private_distinct_and_never_overwritten(instance):
    report = run_bootstrap(instance)
    out = instance["out"]
    assert len(report.created_logins) == len(LOGINS) and report.existing_logins == ()
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    files = {p.name: p for p in out.iterdir()}
    assert set(files) == {"swarmdeck.env", "migration.dsn", "backup.dsn", "retention.dsn", "restore_test.dsn", *KEY_FILES}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files.values())
    keys = [files[name].read_bytes() for name in KEY_FILES]
    assert len(set(keys)) == len(keys) and len(files["master.key"].read_bytes()) == len(files["hmac.key"].read_bytes()) == 32
    env = parse_env(files["swarmdeck.env"])
    assert env["SWARMDECK_DATABASE_URL"].startswith("postgresql+asyncpg://") and env["SWARMDECK_OWNER_ID"] == str(uuid.UUID(int=7))
    passwords = {env["SWARMDECK_DATABASE_URL"].split(":")[2].split("@")[0]}
    assert len(passwords) == 1 and len(next(iter(passwords))) == 48

    before = {name: p.read_bytes() for name, p in files.items()}
    again = run_bootstrap(instance)
    assert again.created_logins == () and len(again.existing_logins) == len(LOGINS) and again.written_files == ()
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before  # ничего не перезаписано


def test_a_fresh_install_migrates_gets_a_password_and_the_doctor_finds_no_errors(instance, tmp_path, monkeypatch, capsys):
    run_bootstrap(instance)
    out = instance["out"]
    if not tcp_login_works(out / "swarmdeck.env"):
        pytest.skip("вход по паролю по TCP недоступен в этом кластере (pg_hba)")
    env = {**parse_env(out / "swarmdeck.env"), "SWARMDECK_MIGRATION_DSN": (out / "migration.dsn").read_text(), "SWARMDECK_MIGRATOR_ROLE": "swarmdeck_migrator"}
    proc = subprocess.run([sys.executable, "-m", "alembic", "-c", str(BACKEND / "alembic.ini"), "upgrade", "head"], cwd=BACKEND, env={**os.environ, **env}, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-1500:]

    password_file = tmp_path / "pw"
    password_file.write_text("synthetic-owner-password")
    password_file.chmod(0o600)
    for key, value in {**env, "SWARMDECK_NEW_PASSWORD_FILE": str(password_file)}.items():
        monkeypatch.setenv(key, value)
    assert set_password.main() == 0

    settings = load_settings(env)
    checks = doctor.run_checks(settings, doctor.default_connect(settings, env))
    report = doctor.format_report(checks)
    assert [c.title for c in checks if c.level is Level.fail] == [], report
    ok = " | ".join(c.title for c in checks if c.level is Level.ok)
    for expected in ("Рабочая роль не может менять схему", "Схема базы на последней версии", "Пароль владельца задан", "Роль очистки может удалять",
                     "Роль проверки восстановления может создавать", "Роль бэкапа читает данные"):
        assert expected in ok, report
    assert "synthetic" not in report and env["SWARMDECK_DATABASE_URL"].split(":")[2].split("@")[0] not in report

    # защита строк (RLS) на session_runs: настоящие логины видят строку по своим политикам, логин без прав — нет
    with psycopg.connect(doctor.make_conninfo(**{**doctor.libpq_args((out / "restore_test.dsn").read_text()), "dbname": "postgres"}), autocommit=True) as probe:
        assert probe.execute("SELECT 1").fetchone()
    admin_args = {k: v for k, v in PgTarget.from_conninfo(instance["conninfo"]).parts.items()}
    with psycopg.connect(doctor.make_conninfo(**admin_args, dbname=instance["db"]), autocommit=True) as admin:
        admin.execute("SET session_replication_role = replica")  # родительские строки для проверки RLS не нужны
        admin.execute(
            "INSERT INTO session_runs (session_id, task_id, root_task_id, run_id, run_epoch, role, started_at, retention_class) "
            "VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 1, 'researcher', now(), 'standard')"
        )
    for login, expected in (("app", 1), ("retention", 1), ("backup", 1)):
        text = (out / ("swarmdeck.env" if login == "app" else f"{'migration' if login == 'migrator' else login}.dsn")).read_text()
        value = parse_env(out / "swarmdeck.env")["SWARMDECK_DATABASE_URL"] if login == "app" else text
        with psycopg.connect(doctor.make_conninfo(**doctor.libpq_args(value)), autocommit=True) as conn:
            assert conn.execute("SELECT count(*) FROM session_runs").fetchone()[0] == expected, login
    with psycopg.connect(doctor.make_conninfo(**admin_args, dbname=instance["db"]), autocommit=True) as admin:
        admin.execute("SET session_replication_role = replica")
        admin.execute("DELETE FROM session_runs")  # строка без родителей испортила бы дальнейший бэкап и восстановление

    # настоящий цикл «бэкап → проверка восстановления» под выданными логинами: бэкапит роль бэкапа, восстанавливает логин БЕЗ доступа к данным
    backup = PgTarget.from_conninfo((out / "backup.dsn").read_text())
    restore = PgTarget.from_conninfo((out / "restore_test.dsn").read_text())
    archive = create_backup(backup, tmp_path / "backups").path
    with psycopg.connect(restore.with_db(instance["db"]).conninfo()) as conn:
        assert conn.execute("SELECT has_table_privilege(current_user, 'tasks', 'SELECT')").fetchone()[0] is False
    result = check_restore(archive, admin=restore, new_db=f"swd_restore_test_{secrets.token_hex(4)}")
    assert result.ok and result.mismatches == (), result


def test_a_prefix_that_collides_with_a_group_role_is_refused_before_any_login_is_created(instance):
    instance["prefix"] = "swarmdeck"
    with pytest.raises(SystemExit, match="групповой ролью"):
        run_bootstrap(instance)


def test_an_interrupted_run_is_reported_and_only_repaired_on_request(instance):
    run_bootstrap(instance)
    out = instance["out"]
    for name in ("backup.dsn", "retention.dsn"):  # прежний запуск прервался до записи этих файлов
        (out / name).unlink()
    kept = {name: (out / name).read_bytes() for name in ("migration.dsn", "csrf.key", "swarmdeck.env")}

    report = run_bootstrap(instance)
    assert sorted(report.orphaned_logins) == sorted(f"{instance['prefix']}_{s}" for s in ("backup", "retention")) and report.created_logins == ()
    assert not (out / "backup.dsn").exists()  # без явной просьбы чужие пароли не меняются

    repaired = bootstrap(instance["conninfo"], db=instance["db"], prefix=instance["prefix"], out=out, host="127.0.0.1", port=instance["port"], rotate_missing=True)
    assert repaired.orphaned_logins == () and len(repaired.created_logins) == 2
    assert stat.S_IMODE((out / "backup.dsn").stat().st_mode) == 0o600 and (out / "retention.dsn").exists()
    assert {name: (out / name).read_bytes() for name in kept} == kept  # то, что было, не тронуто
