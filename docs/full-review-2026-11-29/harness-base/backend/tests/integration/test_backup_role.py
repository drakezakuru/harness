"""Бэкап под НАСТОЯЩЕЙ ролью swarmdeck_backup (не суперпользователем): защита строк и права не должны ломать дамп (PostgreSQL)."""

import pytest
from test_backup_restore import restored, source  # noqa: F401

from swarmdeck.db.roles import BACKUP
from swarmdeck.ops.backup import PgTarget, create_backup, read_rowcounts, verify_archive

pytestmark = pytest.mark.pg


def as_backup_role(target: PgTarget) -> PgTarget:
    return PgTarget({**target.parts, "options": f"-c role={BACKUP}"}, target.dbname)


def test_the_backup_role_dumps_every_table_including_those_with_row_level_security(source, tmp_path):  # noqa: F811
    target, pg_db, ids = source
    result = create_backup(as_backup_role(target), tmp_path / "b")
    assert verify_archive(result.path).ok
    counts = read_rowcounts(result.path)
    assert counts["tasks"] == 3 and "session_runs" in counts


def test_a_backup_login_without_bypassrls_fails_loudly_instead_of_dumping_part_of_the_data(source, tmp_path):  # noqa: F811
    import psycopg

    from swarmdeck.ops.backup import BackupError

    target, pg_db, _ = source
    with psycopg.connect(pg_db.sync_conninfo, autocommit=True) as admin:
        admin.execute("ALTER ROLE swarmdeck_backup NOBYPASSRLS")
        try:
            with pytest.raises(BackupError):
                create_backup(as_backup_role(target), tmp_path / "b")
        finally:
            admin.execute("ALTER ROLE swarmdeck_backup BYPASSRLS")
    assert not list((tmp_path / "b").glob("swarmdeck-backup-*"))  # неполной копии не появилось


def test_row_counts_under_the_backup_role_are_not_silently_hidden_by_row_security(source, tmp_path):  # noqa: F811
    import psycopg

    target, pg_db, _ = source
    with psycopg.connect(pg_db.sync_conninfo, autocommit=True) as admin:
        admin.execute(
            "INSERT INTO session_runs (session_id, task_id, root_task_id, run_id, run_epoch, role, started_at, retention_class) "
            "SELECT gen_random_uuid(), t.id, t.id, r.run_id, 1, 'researcher', now(), 'standard' FROM tasks t JOIN agent_runs r ON r.task_id = t.id LIMIT 1"
        )
        seen_by_admin = admin.execute("SELECT count(*) FROM session_runs").fetchone()[0]
    assert seen_by_admin >= 1
    assert read_rowcounts(create_backup(as_backup_role(target), tmp_path / "b").path)["session_runs"] == seen_by_admin
