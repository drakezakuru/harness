-- Слоты узла и draining (P17/P18). Ручное применение вместо alembic-миграции.
-- Основной путь: migrations/0070_roy_nodes_slots_draining.py -> backend/alembic/versions/.
ALTER TABLE roy_nodes
    ADD COLUMN IF NOT EXISTS active_slots integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS draining boolean NOT NULL DEFAULT false;

UPDATE roy_nodes AS n
SET active_slots = COALESCE((
    SELECT count(*)
    FROM roy_job_specs AS s
    JOIN tasks AS t ON t.id = s.task_id
    WHERE s.claimed_by_node_id = n.node_id
      AND t.state IN ('starting', 'running')
), 0);