"""Схема, роли и инварианты БД ядра на настоящем PostgreSQL (не SQLite)."""

import re
import uuid
from enum import StrEnum

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.models import Base
from swarmdeck.wire import enums as e

pytestmark = pytest.mark.pg

# (таблица, constraint, перечисление Wire): буквальные списки миграции обязаны совпасть с enum.
ENUM_CHECKS: list[tuple[str, str, type[StrEnum]]] = [
    ("tasks", "ck_tasks_role", e.Role),
    ("tasks", "ck_tasks_source", e.TaskSource),
    ("tasks", "ck_tasks_state", e.TaskState),
    ("tasks", "ck_tasks_resume_state", e.ResumeState),
    ("tasks", "ck_tasks_watchdog", e.Watchdog),
    ("tasks", "ck_tasks_outcome", e.ResultOutcome),
    ("task_holds", "ck_task_holds_kind", e.HoldKind),
    ("task_waits", "ck_task_waits_reason", e.WaitReason),
    ("task_waits", "ck_task_waits_policy", e.CompletionPolicy),
    ("agent_runs", "ck_agent_runs_status", e.RunStatus),
    ("agent_runs", "ck_agent_runs_lease_state", e.LeaseState),
    ("command_receipts", "ck_command_receipts_state", e.CommandStatus),
    ("external_operations", "ck_external_operations_kind", e.OperationKind),
    ("external_operations", "ck_external_operations_safety", e.OperationSafety),
    ("external_operations", "ck_external_operations_state", e.OperationState),
    ("operation_attempts", "ck_operation_attempts_state", e.AttemptState),
    ("operation_attempts", "ck_operation_attempts_outcome", e.AttemptOutcome),
    ("operation_attempts", "ck_operation_attempts_sent", e.Sent),
]


def sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)


async def rejected(engine, sql: str, **params) -> DBAPIError:
    """Выполняет SQL в своей транзакции и возвращает ошибку БД (тест падает, если её нет)."""
    with pytest.raises(DBAPIError) as caught:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params)
    return caught.value


async def insert_root_task(engine, task_id=None, **overrides) -> uuid.UUID:
    task_id = task_id or uuid.uuid4()
    values = {
        "id": task_id, "root_id": task_id, "role": "researcher", "source": "owner",
        "goal": "g", "created_by": uuid.uuid4(), "state": "queued", **overrides,
    }
    cols = ", ".join(values)
    marks = ", ".join(f":{k}" for k in values)
    async with engine.begin() as conn:
        await conn.execute(text(f"INSERT INTO tasks ({cols}) VALUES ({marks})"), values)
    return task_id


async def test_models_match_migrated_schema(owner_engine):
    async with owner_engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT c.table_name, c.column_name, c.is_nullable "
                    "FROM information_schema.columns c "
                    "JOIN information_schema.tables t USING (table_catalog, table_schema, table_name) "
                    "WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'"
                )
            )
        ).all()
    db: dict[str, dict[str, bool]] = {}
    for table, column, nullable in rows:
        db.setdefault(table, {})[column] = nullable == "YES"

    problems = []
    for table in Base.metadata.sorted_tables:
        cols = db.get(table.name)
        if cols is None:
            problems.append(f"{table.name}: таблицы нет в БД")
            continue
        for col in table.columns:
            if col.name not in cols:
                problems.append(f"{table.name}.{col.name}: колонки нет в БД")
            elif cols[col.name] != bool(col.nullable):
                problems.append(f"{table.name}.{col.name}: nullable расходится")
        for extra in set(cols) - {c.name for c in table.columns}:
            problems.append(f"{table.name}.{extra}: нет в модели")
    for table in set(db) - {t.name for t in Base.metadata.sorted_tables} - {"alembic_version"}:
        problems.append(f"{table}: таблица без модели")
    assert not problems, "\n".join(problems)


async def test_check_literals_match_wire_enums(owner_engine):
    async with owner_engine.connect() as conn:
        for table, constraint, enum_cls in ENUM_CHECKS:
            definition = (
                await conn.execute(
                    text(
                        "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
                        "JOIN pg_class t ON t.oid = c.conrelid "
                        "WHERE t.relname = :t AND c.conname = :c"
                    ),
                    {"t": table, "c": constraint},
                )
            ).scalar_one_or_none()
            assert definition, f"{table}.{constraint}: constraint не найден"
            literals = set(re.findall(r"'([a-z_\-]+)'", definition))  # роли с дефисом (vault-keeper, gd-writer)
            assert literals == {m.value for m in enum_cls}, f"{table}.{constraint} ≠ {enum_cls.__name__}"


async def test_singleton_control_row_is_seeded_not_ready(owner_engine):
    async with owner_engine.connect() as conn:
        row = (await conn.execute(text("SELECT * FROM system_control"))).mappings().one()
    assert row["id"] == 1 and row["paused"] is False and row["dispatch_ready"] is False
    assert row["stop_epoch"] == 0 and row["restore_epoch"] == 0


async def test_runtime_has_minimal_rights(engine):
    for sql in [
        "CREATE TABLE evil (x int)",
        "DROP TABLE tasks",
        "TRUNCATE tasks",
        "DELETE FROM tasks",
        "DELETE FROM command_receipts",
        "UPDATE agent_checkpoints SET step_seq = 1",
        "INSERT INTO system_control (id) VALUES (2)",
    ]:
        err = await rejected(engine, sql)
        assert sqlstate(err) in {"42501", "23514"}, sql


async def test_epochs_and_revisions_never_decrease(engine):
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE system_control SET stop_epoch = 5, revision = 3"))
    err = await rejected(engine, "UPDATE system_control SET stop_epoch = 4")
    assert sqlstate(err) == "23514"
    err = await rejected(engine, "UPDATE system_control SET revision = 2")
    assert sqlstate(err) == "23514"
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE system_control SET stop_epoch = 5"))


async def test_task_invariants_are_enforced_by_the_database(engine):
    root = await insert_root_task(engine)
    child = uuid.uuid4()

    # терминал без outcome, outcome без терминала, paused без resume_state
    bad_rows = [
        {"state": "done"},
        {"state": "failed", "result_outcome": "partial"},
        {"state": "queued", "result_outcome": "completed"},
        {"state": "paused"},
        {"state": "queued", "resume_state": "queued"},
        {"role": "auto"},
        {"depth": 1},
    ]
    for override in bad_rows:
        with pytest.raises(DBAPIError):
            await insert_root_task(engine, **override)

    # дерево: потомок обязан иметь родителя, свой root и depth > 0
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO tasks (id, parent_id, root_id, depth, role, source, goal, created_by, "
                "state, child_request_id) VALUES (:id, :p, :p, 1, 'finder', 'spawn', 'g', :o, "
                "'queued', :req)"
            ),
            {"id": child, "p": root, "o": uuid.uuid4(), "req": uuid.uuid4()},
        )
    err = await rejected(
        engine,
        "INSERT INTO tasks (id, parent_id, root_id, depth, role, source, goal, created_by, state, "
        "child_request_id) SELECT :id, parent_id, root_id, depth, role, source, goal, created_by, "
        "state, child_request_id FROM tasks WHERE id = :child",
        id=uuid.uuid4(),
        child=child,
    )
    assert sqlstate(err) == "23505"  # дубль (parent_id, child_request_id)

    done = await insert_root_task(engine, state="done", result_outcome="partial")
    assert done


async def test_one_active_run_per_task_and_operation_key_unique(engine):
    task = await insert_root_task(engine)
    run_sql = (
        "INSERT INTO agent_runs (run_id, task_id, attempt_no, lease_id, holder_id, status, "
        "lease_state, run_epoch, leader_epoch, stop_epoch, restore_epoch, policy_revision, "
        "token_hash, expires_at) VALUES (:r, :t, :n, :l, :h, 'running', :s, :e, 1, 0, 0, 1, "
        ":hash, now() + interval '60 seconds')"
    )
    base = {"t": task, "h": uuid.uuid4()}

    async def add_run(n, state, token=None):
        async with engine.begin() as conn:
            await conn.execute(
                text(run_sql),
                {**base, "r": uuid.uuid4(), "l": uuid.uuid4(), "n": n, "s": state, "e": n,
                 "hash": token or "sha256:" + format(n, "064x")},
            )

    await add_run(1, "active")
    with pytest.raises(DBAPIError):
        await add_run(2, "active")
    await add_run(3, "revoked")
    with pytest.raises(DBAPIError):  # токен run уникален: по нему агент находит свой запуск
        await add_run(4, "revoked", token="sha256:" + format(3, "064x"))

    op_sql = (
        "INSERT INTO external_operations (operation_id, task_id, logical_action_key, kind, safety, "
        "arguments_hash, state) VALUES (:o, :t, :k, 'fetch', 'read_only', :h, 'prepared')"
    )
    args = {"t": task, "k": "fetch:1", "h": "sha256:" + "b" * 64}
    async with engine.begin() as conn:
        await conn.execute(text(op_sql), {**args, "o": uuid.uuid4()})
    err = await rejected(engine, op_sql, **args, o=uuid.uuid4())
    assert sqlstate(err) == "23505"
    err = await rejected(
        engine,
        "INSERT INTO external_operations (operation_id, logical_action_key, kind, safety, "
        "arguments_hash, state) VALUES (:o, 'k', 'fetch', 'read_only', :h, 'prepared')",
        o=uuid.uuid4(), h="sha256:" + "b" * 64,
    )
    assert sqlstate(err) == "23514"  # ни task_id, ни workflow_scope


async def test_the_key_version_of_a_secret_is_positive_in_the_database(owner_engine):
    """Ограничение приходит отдельной миграцией 0029 (раньше его дописали в уже применённую 0008)."""
    async with owner_engine.connect() as conn:
        definition = (
            await conn.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_credentials_key_version'"))
        ).scalar_one()
    assert "key_version" in definition and ">= 1" in definition


_PG_UDT = {
    "integer": "int4", "bigint": "int8", "smallint": "int2", "text": "text", "boolean": "bool",
    "uuid": "uuid", "jsonb": "jsonb", "bytea": "bytea", "timestamp with time zone": "timestamptz",
    "double precision": "float8", "float": "float8",
}


def _udt(compiled: str) -> str | None:
    """Имя типа PostgreSQL по DDL-типу ORM; None — тип без простого соответствия (varchar, numeric)."""
    compiled = compiled.lower()
    if compiled.endswith("[]"):
        inner = _udt(compiled[:-2])
        return f"_{inner}" if inner else None
    return _PG_UDT.get(compiled)


async def test_model_column_types_match_migrated_schema(owner_engine):
    async with owner_engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT table_name, column_name, udt_name FROM information_schema.columns "
                    "WHERE table_schema = 'public'"
                )
            )
        ).all()
    db = {(table, column): udt for table, column, udt in rows}
    problems = []
    for table in Base.metadata.sorted_tables:
        for col in table.columns:
            actual = db.get((table.name, col.name))
            expected = _udt(col.type.compile(dialect=postgresql.dialect()))
            if actual is not None and expected is not None and actual != expected:
                problems.append(f"{table.name}.{col.name}: модель {expected}, БД {actual}")
    assert not problems, "\n".join(problems)
