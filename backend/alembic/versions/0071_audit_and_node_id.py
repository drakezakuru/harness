"""0071: единый журнал аудита + `agent_registry.node_id` -> uuid (a14-audit).

Тело — оригинал агента `migrations/0070_audit_and_node_id.sql` (перенумерован в 0071).
Внешние BEGIN/COMMIT сняты: транзакцией управляет alembic.

ВНИМАНИЕ: миграция односторонняя по смыслу (text -> uuid), downgrade возвращает только
тип text без обратного переноса имён узлов. Перед применением — бэкап БД.
"""

from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""

-- ---------------------------------------------------------------------------
-- 0. Единый журнал (идемпотентно; 0068 создаёт его в штатном порядке).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS roy_audit_log (
    seq        bigserial PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    actor_kind text NOT NULL,
    actor_id   uuid,
    action     text NOT NULL,
    target     text NOT NULL DEFAULT '',
    payload    jsonb NOT NULL DEFAULT '{}'::jsonb,
    prev_hash  text NOT NULL,
    hash       text NOT NULL UNIQUE,
    owner_id   uuid,
    CONSTRAINT ck_roy_audit_actor CHECK (actor_kind IN ('owner', 'operator', 'node', 'system'))
);
CREATE INDEX IF NOT EXISTS ix_roy_audit_log_at ON roy_audit_log (at);
CREATE INDEX IF NOT EXISTS ix_roy_audit_log_action ON roy_audit_log (action);
GRANT SELECT, INSERT ON roy_audit_log TO swarmdeck_runtime;
GRANT USAGE, SELECT ON SEQUENCE roy_audit_log_seq_seq TO swarmdeck_runtime;

-- ---------------------------------------------------------------------------
-- 1. Перенос истории `audit_log` -> `roy_audit_log` с пересчётом hash-chain.
--
-- Формат канонического JSON повторяет `swarmdeck/roy_control/audit.py::_canonical`:
--   {"action":...,"actor_id":...,"actor_kind":...,"at":...,"payload":...,"prev_hash":...,"target":...}
-- (ключи отсортированы, без пробелов; строки экранируются как в json.dumps(ensure_ascii=False)).
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION pg_temp.roy_canonical_jsonb(value jsonb)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
AS $fn$
DECLARE
    result text := '';
    key    text;
    val    jsonb;
    item   jsonb;
BEGIN
    IF value IS NULL THEN
        RETURN 'null';
    END IF;
    CASE jsonb_typeof(value)
        WHEN 'object' THEN
            FOR key, val IN
                SELECT e.key, e.value FROM jsonb_each(value) AS e(key, value)
                ORDER BY e.key COLLATE "C"
            LOOP
                IF result <> '' THEN
                    result := result || ',';
                END IF;
                result := result || to_jsonb(key)::text || ':' || pg_temp.roy_canonical_jsonb(val);
            END LOOP;
            RETURN '{' || result || '}';
        WHEN 'array' THEN
            FOR item IN SELECT e.value FROM jsonb_array_elements(value) AS e(value) LOOP
                IF result <> '' THEN
                    result := result || ',';
                END IF;
                result := result || pg_temp.roy_canonical_jsonb(item);
            END LOOP;
            RETURN '[' || result || ']';
        ELSE
            RETURN value::text;
    END CASE;
END
$fn$;

CREATE OR REPLACE FUNCTION pg_temp.roy_iso_ts(ts timestamptz)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
AS $fn$
BEGIN
    -- datetime.isoformat(): микросекунды только если они ненулевые, смещение UTC — +00:00.
    IF ts = date_trunc('second', ts) THEN
        RETURN to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS') || '+00:00';
    END IF;
    RETURN to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US') || '+00:00';
END
$fn$;

DO $migrate$
DECLARE
    rec      record;
    prev     text;
    at_iso   text;
    target   text;
    payload  jsonb;
    body     text;
    digest   text;
BEGIN
    IF to_regclass('public.audit_log') IS NULL THEN
        RETURN;
    END IF;
    -- уже совместимое view — повторный запуск, переносить нечего
    IF (SELECT relkind FROM pg_class WHERE oid = 'public.audit_log'::regclass) = 'v' THEN
        RETURN;
    END IF;

    SELECT r.hash INTO prev FROM roy_audit_log r ORDER BY r.seq DESC LIMIT 1;
    prev := COALESCE(prev, repeat('0', 64));

    FOR rec IN
        SELECT * FROM audit_log ORDER BY occurred_at ASC, audit_id ASC
    LOOP
        -- идемпотентность: старая запись уже перенесена (audit_id лежит в payload)
        IF EXISTS (
            SELECT 1 FROM roy_audit_log r
            WHERE r.payload->>'audit_id' = rec.audit_id::text
        ) THEN
            CONTINUE;
        END IF;

        at_iso := pg_temp.roy_iso_ts(rec.occurred_at);
        target := rec.entity_type || ':' || rec.entity_id::text;
        payload := jsonb_build_object(
            'audit_id', rec.audit_id::text,
            'actor_id', rec.actor_id::text,
            'entity_type', rec.entity_type,
            'entity_id', rec.entity_id::text,
            'before_state', rec.before_state,
            'after_state', rec.after_state,
            'revision', rec.revision,
            'occurred_at', at_iso,
            'legacy_source', 'audit_log',
            'legacy_hash', rec.hash,
            'legacy_prev_hash', rec.prev_hash
        );
        body := '{"action":' || to_jsonb(rec.action)::text
             || ',"actor_id":' || to_jsonb(rec.actor_id::text)::text
             || ',"actor_kind":"owner"'
             || ',"at":' || to_jsonb(at_iso)::text
             || ',"payload":' || pg_temp.roy_canonical_jsonb(payload)
             || ',"prev_hash":' || to_jsonb(prev)::text
             || ',"target":' || to_jsonb(target)::text
             || '}';
        digest := encode(sha256(convert_to(body, 'UTF8')), 'hex');

        INSERT INTO roy_audit_log
            (at, actor_kind, actor_id, action, target, payload, prev_hash, hash)
        VALUES
            (rec.occurred_at, 'owner', rec.actor_id, rec.action, target, payload, prev, digest);

        prev := digest;
    END LOOP;
END
$migrate$;

CREATE UNIQUE INDEX IF NOT EXISTS ux_roy_audit_legacy_id
    ON roy_audit_log ((payload->>'audit_id'))
    WHERE payload ? 'audit_id';

-- B21: единый журнал тоже append-only (UPDATE/DELETE/TRUNCATE запрещены всем ролям).
CREATE OR REPLACE FUNCTION dontdo_append_only() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'dontdo B21: таблица % допускает только добавление (% запрещён)',
    TG_TABLE_NAME, TG_OP USING ERRCODE = 'integrity_constraint_violation';
END
$fn$;

DO $append_only$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'roy_audit_log_no_update_delete' AND tgrelid = 'roy_audit_log'::regclass
    ) THEN
        EXECUTE 'CREATE TRIGGER roy_audit_log_no_update_delete '
             || 'BEFORE UPDATE OR DELETE ON roy_audit_log '
             || 'FOR EACH ROW EXECUTE FUNCTION dontdo_append_only()';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'roy_audit_log_no_truncate' AND tgrelid = 'roy_audit_log'::regclass
    ) THEN
        EXECUTE 'CREATE TRIGGER roy_audit_log_no_truncate '
             || 'BEFORE TRUNCATE ON roy_audit_log '
             || 'FOR EACH STATEMENT EXECUTE FUNCTION dontdo_append_only()';
    END IF;
END
$append_only$;

-- Закрываем старую таблицу: переименовываем и оставляем read-only view с прежним именем.
DO $close$
BEGIN
    IF to_regclass('public.audit_log') IS NOT NULL
       AND (SELECT relkind FROM pg_class WHERE oid = 'public.audit_log'::regclass) = 'r' THEN
        EXECUTE 'ALTER TABLE audit_log RENAME TO audit_log_legacy';
    END IF;
    IF to_regclass('public.audit_log_legacy') IS NOT NULL THEN
        EXECUTE 'REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON audit_log_legacy FROM swarmdeck_runtime';
        EXECUTE 'COMMENT ON TABLE audit_log_legacy IS '
             || quote_literal('a14-audit: история перенесена в roy_audit_log; таблица закрыта только для чтения');
    END IF;
END
$close$;

CREATE OR REPLACE VIEW audit_log AS
SELECT
    CASE
        WHEN payload->>'audit_id' ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
            THEN (payload->>'audit_id')::uuid
        ELSE md5('swarmdeck/roy/audit/' || seq::text)::uuid
    END AS audit_id,
    COALESCE(actor_id, '00000000-0000-0000-0000-000000000000'::uuid) AS actor_id,
    action,
    COALESCE(payload->>'entity_type', 'roy_audit') AS entity_type,
    CASE
        WHEN payload->>'entity_id' ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
            THEN (payload->>'entity_id')::uuid
        ELSE '00000000-0000-0000-0000-000000000000'::uuid
    END AS entity_id,
    COALESCE(payload->'before_state', '{}'::jsonb) AS before_state,
    COALESCE(payload->'after_state', '{}'::jsonb) AS after_state,
    CASE
        WHEN payload->>'revision' ~ '^[0-9]+$' THEN (payload->>'revision')::bigint
        ELSE seq
    END AS revision,
    at AS occurred_at,
    hash,
    prev_hash
FROM roy_audit_log;

COMMENT ON VIEW audit_log IS
    'a14-audit: только чтение. Единый журнал — roy_audit_log; view сохраняет старую форму для панели.';
GRANT SELECT ON audit_log TO swarmdeck_runtime;

-- ---------------------------------------------------------------------------
-- 2. `agent_registry.node_id`: text (имя узла) -> uuid + FK на roy_nodes.
-- Имена (`chi1`, `lon1`) резолвятся через roy_nodes.name. Неизвестное имя получает
-- выключенный placeholder-узел с тем же именем, чтобы история агентов не потерялась.
-- ---------------------------------------------------------------------------
DO $nodes$
DECLARE
    rec    record;
    mapped uuid;
BEGIN
    IF to_regclass('public.agent_registry') IS NULL THEN
        RETURN;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'agent_registry'
          AND column_name = 'node_id' AND data_type = 'text'
    ) THEN
        RETURN;  -- уже uuid (повторный запуск)
    END IF;

    CREATE TEMP TABLE IF NOT EXISTS _a14_node_map (
        old_name text PRIMARY KEY,
        new_id   uuid NOT NULL
    ) ON COMMIT DROP;
    TRUNCATE _a14_node_map;

    FOR rec IN
        SELECT DISTINCT btrim(node_id) AS old_name
        FROM agent_registry
        WHERE node_id IS NOT NULL AND btrim(node_id) <> ''
    LOOP
        mapped := NULL;
        BEGIN
            mapped := rec.old_name::uuid;
        EXCEPTION WHEN invalid_text_representation THEN
            mapped := NULL;
        END;
        IF mapped IS NOT NULL THEN
            IF NOT EXISTS (SELECT 1 FROM roy_nodes n WHERE n.node_id = mapped) THEN
                mapped := NULL;
            END IF;
        END IF;
        IF mapped IS NULL THEN
            SELECT n.node_id INTO mapped FROM roy_nodes n WHERE n.name = rec.old_name;
        END IF;
        IF mapped IS NULL THEN
            mapped := md5('swarmdeck/agent-registry/node/' || rec.old_name)::uuid;
            INSERT INTO roy_nodes
                (node_id, name, host, api_base, roles, max_agents, enabled,
                 token_hash, approval_state)
            VALUES
                (mapped, rec.old_name, '', '', '{}', 1, false, '', 'pending')
            ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name
            RETURNING node_id INTO mapped;
        END IF;
        INSERT INTO _a14_node_map (old_name, new_id) VALUES (rec.old_name, mapped)
        ON CONFLICT (old_name) DO NOTHING;
    END LOOP;

    UPDATE agent_registry ar
    SET node_id = m.new_id::text
    FROM _a14_node_map m
    WHERE ar.node_id = m.old_name;

    UPDATE agent_registry
    SET node_id = NULL
    WHERE node_id IS NOT NULL AND btrim(node_id) = '';

    ALTER TABLE agent_registry ALTER COLUMN node_id TYPE uuid USING node_id::uuid;
END
$nodes$;

DO $fk$
BEGIN
    IF to_regclass('public.agent_registry') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE agent_registry DROP CONSTRAINT IF EXISTS fk_agent_registry_node';
        EXECUTE 'ALTER TABLE agent_registry ADD CONSTRAINT fk_agent_registry_node '
             || 'FOREIGN KEY (node_id) REFERENCES roy_nodes (node_id) ON DELETE SET NULL';
    END IF;
END
$fk$;

CREATE INDEX IF NOT EXISTS ix_agent_registry_node ON agent_registry (node_id);
COMMENT ON COLUMN agent_registry.node_id IS
    'a14-audit: uuid узла roy_nodes; join по node_id без cast. NULL — узел не указан.';

"""

DOWNGRADE_SQL = r"""
ALTER TABLE agent_registry DROP CONSTRAINT IF EXISTS fk_agent_registry_node;
ALTER TABLE agent_registry ALTER COLUMN node_id TYPE text USING node_id::text;
CREATE INDEX IF NOT EXISTS ix_agent_registry_node ON agent_registry (node_id, status);
COMMENT ON COLUMN agent_registry.node_id IS NULL;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
