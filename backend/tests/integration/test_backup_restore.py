"""Бэкап и восстановление на настоящем PostgreSQL: согласованная точка, проверка, карантин после restore."""

import io
import os
import secrets
import stat
import tarfile
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql

from swarmdeck.ops.backup import (
    ARCHIVE_PREFIX,
    DUMP_REF,
    ROWCOUNTS_REF,
    PgTarget,
    create_backup,
    rotate_backups,
    verify_archive,
)
from swarmdeck.ops.restore import RestoreRefused, restore_backup, schema_heads
from swarmdeck.wire import c16_backup as w
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

HASH = "sha256:" + "a" * 64


def seed(conninfo: str) -> dict[str, uuid.UUID]:
    ids = {k: uuid.uuid4() for k in ("queued", "running", "done", "run", "op", "attempt", "owner")}
    with psycopg.connect(conninfo) as c:
        base = "INSERT INTO tasks (id, root_id, role, source, goal, created_by, state{extra}) VALUES (%s, %s, 'researcher', 'owner', 'g', %s, %s{more})"
        c.execute(base.format(extra="", more=""), (ids["queued"], ids["queued"], ids["owner"], "queued"))
        c.execute(base.format(extra=", run_epoch", more=", 1"), (ids["running"], ids["running"], ids["owner"], "running"))
        c.execute(base.format(extra=", result_outcome", more=", 'completed'"), (ids["done"], ids["done"], ids["owner"], "done"))
        c.execute(
            "INSERT INTO agent_runs (run_id, task_id, attempt_no, lease_id, holder_id, status, lease_state, run_epoch, "
            "leader_epoch, stop_epoch, restore_epoch, policy_revision, token_hash, expires_at) VALUES "
            "(%s, %s, 1, %s, %s, 'running', 'active', 1, 1, 0, 0, 1, %s, now() + interval '1 minute')",
            (ids["run"], ids["running"], uuid.uuid4(), uuid.uuid4(), HASH),
        )
        c.execute("UPDATE tasks SET active_run_id = %s WHERE id = %s", (ids["run"], ids["running"]))
        c.execute(
            "INSERT INTO resource_leases (resource_lease_id, task_id, run_id, kind, profile_revision, state, ram_bytes, "
            "cpu_millicores, pids, disk_bytes, inodes, physical_ref, expires_at) VALUES "
            "(%s, %s, %s, 'executor', 1, 'active', 1, 1, 1, 1, 1, 'container-1', now() + interval '1 minute')",
            (uuid.uuid4(), ids["running"], ids["run"]),
        )
        c.execute(
            "INSERT INTO external_operations (operation_id, task_id, logical_action_key, kind, safety, arguments_hash, state) "
            "VALUES (%s, %s, 'send:1', 'registration', 'nonrepeatable', %s, 'dispatched')",
            (ids["op"], ids["running"], HASH),
        )
        c.execute(
            "INSERT INTO operation_attempts (attempt_id, operation_id, attempt_no, run_id, state, sent) "
            "VALUES (%s, %s, 1, %s, 'dispatched', 'unknown')",
            (ids["attempt"], ids["op"], ids["run"]),
        )
        c.execute(
            "INSERT INTO command_receipts (principal_id, command_kind, target_scope, command_id, request_hash, state, response) "
            "VALUES (%s, 'task.create', 'owner', %s, %s, 'completed', '{}')",
            (ids["owner"], uuid.uuid4(), HASH),
        )
    return ids


def rows(conninfo: str, query: str, *params):
    with psycopg.connect(conninfo) as c:
        return c.execute(query, params).fetchall()


@pytest.fixture
def source(pg_db):
    ids = seed(pg_db.sync_conninfo)
    return PgTarget.from_conninfo(pg_db.sync_conninfo), pg_db, ids


@pytest.fixture
def restored(pg_admin):
    parts, admin = pg_admin
    names: list[str] = []

    def name() -> str:
        names.append(f"swd_restore_{os.getpid()}_{secrets.token_hex(3)}")
        return names[-1]

    yield name, PgTarget(parts, "postgres")
    for n in names:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(n)))


def conninfo_of(target: PgTarget, name: str) -> str:
    return target.with_db(name).conninfo()


def test_backup_is_verified_private_and_matches_the_schema_head(source, tmp_path):
    target, _, _ = source
    result = create_backup(target, tmp_path / "backups")
    mode = stat.S_IMODE(result.path.stat().st_mode)
    assert mode == 0o600 and stat.S_IMODE(result.path.parent.stat().st_mode) == 0o700
    m = result.manifest
    assert m.verification_state is w.VerificationState.verified and m.format_version == "backup-1"
    assert m.schema_revision in schema_heads() and m.crypto_version == "none-1"
    assert [f.entry_ref for f in m.files] == [DUMP_REF, ROWCOUNTS_REF] and m.files[0].bytes > 0
    assert verify_archive(result.path).ok
    assert not list((tmp_path / "backups").glob(".staging-*"))
    assert "password" not in m.model_dump_json().lower()


def test_restore_lands_in_a_new_database_paused_with_old_authority_revoked(source, restored, tmp_path):
    target, pg_db, ids = source
    new_name, admin = restored
    before_epoch = rows(pg_db.sync_conninfo, "SELECT restore_epoch FROM system_control")[0][0]
    archive = create_backup(target, tmp_path / "b").path

    name = new_name()
    state = restore_backup(archive, admin=admin, new_db=name)
    conn = conninfo_of(admin, name)

    assert state.paused is True and state.dispatch_ready is False
    assert state.state is w.RestoreStatus.reconciliation_pending
    assert state.reconciliation_operation_ids == [str(ids["op"])]
    assert state.restore_epoch == str(before_epoch + 1)
    uuid.UUID(state.restore_id)

    control = rows(conn, "SELECT paused, dispatch_ready, restore_epoch, restore_id, pause_reason FROM system_control")[0]
    assert control[:3] == (True, False, before_epoch + 1) and str(control[3]) == state.restore_id
    assert rows(conn, "SELECT count(*) FROM tasks")[0][0] == 3
    assert rows(conn, "SELECT lease_state, status FROM agent_runs") == [("revoked", "lost")]
    # ресурсный lease архива не освобождается сам: процесса на новом хосте нет, но это не доказано — остаётся занятым
    assert rows(conn, "SELECT state, revision FROM resource_leases") == [("orphaned", 2)]
    assert rows(conn, "SELECT state, resume_state, active_run_id FROM tasks WHERE id = %s", ids["running"]) == [("paused", "queued", None)]
    assert rows(conn, "SELECT state, resume_state FROM tasks WHERE id = %s", ids["queued"]) == [("paused", "queued")]
    assert rows(conn, "SELECT state FROM tasks WHERE id = %s", ids["done"]) == [("done",)]
    assert rows(conn, "SELECT count(*) FROM task_holds WHERE kind = 'restore'")[0][0] == 2
    op = rows(conn, "SELECT state, unknown_reason FROM external_operations")[0]
    assert op[0] == "unknown" and op[1]
    assert rows(conn, "SELECT state, outcome, sent FROM operation_attempts") == [("final", "unknown", "unknown")]
    assert rows(conn, "SELECT count(*) FROM command_receipts")[0][0] == 1

    # исходная БД не тронута
    live = rows(pg_db.sync_conninfo, "SELECT paused, restore_epoch FROM system_control")[0]
    assert live == (False, before_epoch)
    assert rows(pg_db.sync_conninfo, "SELECT state FROM external_operations") == [("dispatched",)]


def test_dump_is_a_consistent_point_not_a_moving_target(source, restored, tmp_path):
    target, pg_db, ids = source
    new_name, admin = restored
    late = uuid.uuid4()

    def write_after_snapshot():
        with psycopg.connect(pg_db.sync_conninfo, autocommit=True) as other:
            other.execute(
                "INSERT INTO tasks (id, root_id, role, source, goal, created_by, state) "
                "VALUES (%s, %s, 'coder', 'owner', 'поздняя', %s, 'queued')",
                (late, late, ids["owner"]),
            )

    result = create_backup(target, tmp_path / "b", after_snapshot=write_after_snapshot)
    name = new_name()
    restore_backup(result.path, admin=admin, new_db=name)
    restored_tasks = {r[0] for r in rows(conninfo_of(admin, name), "SELECT id FROM tasks")}
    assert late not in restored_tasks and ids["queued"] in restored_tasks
    assert late in {r[0] for r in rows(pg_db.sync_conninfo, "SELECT id FROM tasks")}
    assert int(result.manifest.operation_watermark) > 0


def _rewrite(src, dst, mutate):
    with tarfile.open(src) as t_in, tarfile.open(dst, "w:gz") as t_out:
        for member in t_in.getmembers():
            data = mutate(member.name, t_in.extractfile(member).read())
            info = tarfile.TarInfo(member.name)
            info.size = len(data)
            t_out.addfile(info, io.BytesIO(data))


def test_tampered_archive_fails_verification_and_is_never_restored(source, restored, tmp_path):
    target, _, _ = source
    new_name, admin = restored
    good = create_backup(target, tmp_path / "b").path
    bad = tmp_path / "tampered.tar.gz"
    _rewrite(good, bad, lambda name, data: data[:200] + bytes([data[200] ^ 0xFF]) + data[201:] if name == DUMP_REF else data)

    report = verify_archive(bad)
    assert not report.ok and report.manifest.verification_state is w.VerificationState.failed
    assert any("хэш" in p for p in report.problems)

    name = new_name()
    with pytest.raises(RestoreRefused) as caught:
        restore_backup(bad, admin=admin, new_db=name)
    assert caught.value.reason == "archive_invalid"
    assert not rows(admin.with_db("postgres").conninfo(), "SELECT 1 FROM pg_database WHERE datname = %s", name)


def test_archive_members_must_be_plain_files_inside_the_namespace(tmp_path):
    path = tmp_path / "evil.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        evil = tarfile.TarInfo("../outside.txt")
        evil.size = 1
        tar.addfile(evil, io.BytesIO(b"x"))
        link = tarfile.TarInfo("db/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    report = verify_archive(path)
    assert not report.ok and any("небезопасный путь" in p for p in report.problems)
    assert any("не обычный файл" in p for p in report.problems)
    assert not verify_archive(tmp_path / "missing.tar.gz").ok


def test_restore_never_overwrites_an_existing_database(source, restored, tmp_path):
    target, pg_db, _ = source
    _, admin = restored
    archive = create_backup(target, tmp_path / "b").path
    with pytest.raises(RestoreRefused) as caught:
        restore_backup(archive, admin=admin, new_db=pg_db.name)
    assert caught.value.reason == "target_exists"
    assert rows(pg_db.sync_conninfo, "SELECT paused FROM system_control") == [(False,)]


def test_restore_refuses_an_archive_of_another_schema_revision(source, restored, tmp_path, monkeypatch):
    target, _, _ = source
    new_name, admin = restored
    archive = create_backup(target, tmp_path / "b").path
    monkeypatch.setattr("swarmdeck.ops.restore.schema_heads", lambda: {"9999"})
    name = new_name()
    with pytest.raises(RestoreRefused) as caught:
        restore_backup(archive, admin=admin, new_db=name)
    assert caught.value.reason == "schema_incompatible"
    assert not rows(admin.with_db("postgres").conninfo(), "SELECT 1 FROM pg_database WHERE datname = %s", name)


def test_rotation_keeps_seven_and_a_failed_backup_deletes_nothing(source, tmp_path):
    target, _, _ = source
    dest = tmp_path / "b"
    for day in range(1, 10):
        create_backup(target, dest, now=datetime(2026, 10, day, 4, 30, tzinfo=UTC))
    kept = sorted(p.name for p in dest.glob(f"{ARCHIVE_PREFIX}*"))
    assert len(kept) == 7 and kept[0].startswith(f"{ARCHIVE_PREFIX}20261003") and kept[-1].startswith(f"{ARCHIVE_PREFIX}20261009")

    def boom():
        raise RuntimeError("сбой посреди копирования")

    with pytest.raises(RuntimeError):
        create_backup(target, dest, now=datetime(2026, 10, 10, 4, 30, tzinfo=UTC), after_snapshot=boom)
    assert sorted(p.name for p in dest.glob(f"{ARCHIVE_PREFIX}*")) == kept
    assert not list(dest.glob(".staging-*"))
    assert rotate_backups(dest, keep=7) == ()


def test_rotation_counts_only_sound_archives_and_never_lets_a_broken_one_push_out_a_good_copy(tmp_path):
    dest = tmp_path / "b"
    dest.mkdir()
    names = [f"{ARCHIVE_PREFIX}202610{day:02d}-aaaaaaaa.tar.gz" for day in range(1, 11)]
    for name in names:
        (dest / name).write_bytes(b"x")
    broken = {names[9], names[7]}  # два новейших «повреждены»
    removed = rotate_backups(dest, keep=7, verify=lambda p: SimpleNamespace(ok=p.name not in broken))
    assert sorted(p.name for p in removed) == names[:1] and sorted(p.name for p in dest.iterdir()) == names[1:]


def test_backup_is_refused_before_writing_when_space_is_short(source, tmp_path):
    from dontdo.guards.space import FsStat

    target, _, _ = source
    dest = tmp_path / "b"
    with pytest.raises(SwarmError) as caught:
        create_backup(target, dest, stat=lambda _p: FsStat(free_bytes=10, free_inodes=10**6))
    assert caught.value.code is ErrorCode.resource_wait
    assert not list(dest.iterdir())
