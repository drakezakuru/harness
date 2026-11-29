"""a14-audit: проверка SQL-миграции 0070 на живой PostgreSQL (изолированная тестовая БД).

Тест применяет артефакт `migrations/0070_audit_and_node_id.sql` к копии шаблонной БД
(см. `swarmdeck.testing.pg`), затем проверяет три пункта приёмки:
  * история `audit_log` перенесена в `roy_audit_log`, hash-chain сходится;
  * `agent_registry.node_id` стал uuid с FK на `roy_nodes`;
  * старый `audit_log` больше не таблица, а read-only view.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg

from swarmdeck.roy_control import audit

MIGRATION = Path(__file__).resolve().parents[3] / "migrations" / "0070_audit_and_node_id.sql"
OWNER = "11111111-1111-1111-1111-111111111111"
CHI_NODE = uuid.UUID("22222222-2222-2222-2222-222222222222")
UNKNOWN_NODE = uuid.UUID("33333333-3333-3333-3333-333333333333")


def _seed(conn: psycopg.Connection) -> None:
    conn.execute(
        """
INSERT INTO roy_nodes (node_id, name, host, token_hash, enabled)
VALUES (%s, 'chi1', '209.50.57.179', 'seed-hash', true)
""",
        (CHI_NODE,),
    )
    conn.execute(
        """
INSERT INTO agent_registry
    (agent_id, name, role, launch_method, status, node_id)
VALUES
    (%s, 'roy-bash-1', 'coder', 'roy-bash', 'running', 'chi1'),
    (%s, 'roy-bash-2', 'coder', 'roy-bash', 'done', 'lon-unknown'),
    (%s, 'roy-bash-3', 'coder', 'roy-bash', 'done', '')
""",
        (uuid.uuid4(), uuid.uuid4(), uuid.uuid4()),
    )
    for index, action in enumerate(("registry.created", "registry.stopped")):
        conn.execute(
            """
INSERT INTO audit_log
    (audit_id, actor_id, action, entity_type, entity_id,
     before_state, after_state, revision)
VALUES (%s, %s, %s, 'agent', %s, '{}'::jsonb, '{"status":"x"}'::jsonb, %s)
""",
            (uuid.uuid4(), uuid.UUID(OWNER), action, uuid.uuid4(), index + 1),
        )


async def test_migration_moves_history_normalizes_node_id_and_verifies_chain(
    pg_db, sessionmaker
):
    sql = MIGRATION.read_text(encoding="utf-8")
    with psycopg.connect(pg_db.sync_conninfo, autocommit=True) as conn:
        # Шаблон уже на head (0075), где audit_log — view, а node_id — uuid. Артефакт
        # проверяем на состоянии «до 0071»: откатываем 0071 и возвращаем старую форму.
        _rewind_to_pre_0071(conn)
        _seed(conn)
        legacy_ids = {
            row[0] for row in conn.execute("SELECT audit_id FROM audit_log").fetchall()
        }
        conn.execute(sql)

        kind = conn.execute(
            "SELECT relkind FROM pg_class WHERE oid = 'public.audit_log'::regclass"
        ).fetchone()[0]
        assert kind == "v"
        legacy_rows = conn.execute(
            "SELECT count(*) FROM roy_audit_log WHERE payload->>'legacy_source' = 'audit_log'"
        ).fetchone()[0]
        assert legacy_rows == 2
        view_ids = {row[0] for row in conn.execute("SELECT audit_id FROM audit_log").fetchall()}
        assert view_ids == legacy_ids

        data_type = conn.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'agent_registry' "
            "AND column_name = 'node_id'"
        ).fetchone()[0]
        assert data_type == "uuid"
        assert conn.execute(
            "SELECT count(*) FROM pg_constraint WHERE conname = 'fk_agent_registry_node'"
        ).fetchone()[0] == 1

        rows = dict(
            conn.execute("SELECT name, node_id FROM agent_registry ORDER BY name").fetchall()
        )
        assert rows["roy-bash-1"] == CHI_NODE
        assert rows["roy-bash-2"] is not None
        assert rows["roy-bash-3"] is None
        assert conn.execute(
            "SELECT enabled FROM roy_nodes WHERE node_id = %s", (rows["roy-bash-2"],)
        ).fetchone()[0] is False

        try:
            conn.execute(
                "INSERT INTO agent_registry "
                "(agent_id, name, role, launch_method, status, node_id) "
                "VALUES (%s, 'bad', 'coder', 'roy-bash', 'done', %s)",
                (uuid.uuid4(), UNKNOWN_NODE),
            )
        except psycopg.errors.ForeignKeyViolation:
            pass
        else:
            raise AssertionError("FK agent_registry.node_id -> roy_nodes не сработал")

    async with sessionmaker() as session:
        result = await audit.verify(session)
    assert result["ok"] is True
    assert result["checked"] >= 2


def _rewind_to_pre_0071(conn: psycopg.Connection) -> None:
    """Возвращает схему к состоянию перед 0071 (для проверки самого артефакта).

    Шаблонная БД собрана `alembic upgrade heads`; здесь нужна старая таблица `audit_log`
    с text-колонкой `node_id`, чтобы артефакт агента было к чему применять.
    """
    conn.execute("DROP VIEW IF EXISTS audit_log")
    conn.execute("ALTER TABLE audit_log_legacy RENAME TO audit_log")
    conn.execute("ALTER TABLE agent_registry DROP CONSTRAINT IF EXISTS fk_agent_registry_node")
    conn.execute(
        "ALTER TABLE agent_registry ALTER COLUMN node_id TYPE text USING node_id::text"
    )
    conn.execute("DROP INDEX IF EXISTS ix_agent_registry_node")
    conn.execute("CREATE INDEX ix_agent_registry_node ON agent_registry (node_id, status)")
    conn.execute("DELETE FROM roy_audit_log")
    conn.execute("ALTER TABLE roy_audit_log DISABLE TRIGGER USER")
