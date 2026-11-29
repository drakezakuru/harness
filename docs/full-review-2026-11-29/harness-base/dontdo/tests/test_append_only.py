"""B23 на живой БД: UPDATE/DELETE/TRUNCATE в журналах отклоняются даже владельцем таблицы."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from dontdo.guards.append_only import APPEND_ONLY_TABLES, install_sql

pytestmark = pytest.mark.pg


def test_install_sql_refuses_tables_outside_the_registry():
    with pytest.raises(ValueError):
        install_sql("tasks")
    assert len(install_sql("usage_events")) == 3


def test_credential_journals_are_registered_as_append_only():
    assert {"credential_audit", "credential_checks", "credential_ingestion_receipts"} <= APPEND_ONLY_TABLES
    assert len(install_sql("credential_audit")) == 3
    assert len(install_sql("credential_checks")) == 3
    assert len(install_sql("credential_ingestion_receipts")) == 3


async def _existing(owner_engine) -> set[str]:
    async with owner_engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
            )
        )
    return {name for (name,) in rows} & APPEND_ONLY_TABLES


async def test_agent_checkpoints_is_protected_and_listed(owner_engine):
    assert "agent_checkpoints" in await _existing(owner_engine)


async def test_every_existing_append_only_table_rejects_update_delete_truncate(owner_engine):
    tables = await _existing(owner_engine)
    assert tables, "в схеме нет ни одной append-only таблицы"
    for table in sorted(tables):
        async with owner_engine.connect() as conn:
            transaction = await conn.begin()
            try:
                with pytest.raises(DBAPIError) as caught:
                    await conn.execute(text(f"TRUNCATE {table} CASCADE"))
                assert "B21" in str(caught.value), table
                assert f"таблица {table} " in str(caught.value), table
            finally:
                await transaction.rollback()
        # построчные UPDATE/DELETE на пустой таблице не срабатывают: проверяем триггер по каталогу,
        # а действие на реальных строках — в test_update_of_a_stored_checkpoint_is_rejected
        async with owner_engine.connect() as conn:
            triggers = {
                name
                for (name,) in await conn.execute(
                    text(
                        "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) "
                        "AND NOT tgisinternal"
                    ),
                    {"t": table},
                )
            }
        assert {f"{table}_no_update_delete", f"{table}_no_truncate"} <= triggers


async def test_update_of_a_stored_checkpoint_is_rejected(owner_engine):
    import uuid

    task, run = uuid.uuid4(), uuid.uuid4()
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO tasks (id, root_id, role, source, goal, created_by, state) "
                "VALUES (:t, :t, 'coder', 'owner', 'g', :o, 'queued')"
            ),
            {"t": task, "o": uuid.uuid4()},
        )
        await conn.execute(
            text(
                "INSERT INTO agent_runs (run_id, task_id, attempt_no, lease_id, holder_id, status, "
                "lease_state, run_epoch, leader_epoch, stop_epoch, restore_epoch, policy_revision, "
                "token_hash, expires_at) VALUES (:r, :t, 1, :l, :h, 'running', 'active', 1, 1, 0, 0, "
                "1, :hash, now() + interval '1 minute')"
            ),
            {"r": run, "t": task, "l": uuid.uuid4(), "h": uuid.uuid4(), "hash": "sha256:" + "a" * 64},
        )
        await conn.execute(
            text(
                "INSERT INTO agent_checkpoints (run_id, step_seq, checkpoint_id, task_id, "
                "task_revision, prompt_bundle_id, adapter_digest) VALUES (:r, 0, :c, :t, 1, :b, :d)"
            ),
            {"r": run, "c": uuid.uuid4(), "t": task, "b": uuid.uuid4(), "d": "sha256:" + "c" * 64},
        )
    for statement in ("UPDATE agent_checkpoints SET task_revision = 2", "DELETE FROM agent_checkpoints"):
        with pytest.raises(DBAPIError) as caught:
            async with owner_engine.begin() as conn:
                await conn.execute(text(statement))
        assert "B21" in str(caught.value)
