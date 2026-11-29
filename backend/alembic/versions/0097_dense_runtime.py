"""0097_dense_runtime: плотный режим — runtime задачи и лёгкие слоты узла (L8-DENSE).

Revision: 0097_dense_runtime
Revises: 0097 (swarm alert delivery)

`roy_job_specs.runtime` — требуемый рантайм задачи: 'process' (тяжёлая, агент отдельным
процессом) или 'in-process' (лёгкая, выполняется внутри процесса воркера).

`roy_nodes.max_light_agents` — объявленная узлом ёмкость лёгких слотов в реестре
(0 — узел не принимает лёгкие задачи), `active_light_slots` — резерв, взятый в claim.
Тяжёлые слоты остаются `max_agents`/`active_slots` и считают только runtime='process'.

Идемпотентно: ADD COLUMN IF NOT EXISTS; backfill пересчитывает оба счётчика по
фактически активным задачам, чтобы после миграции они совпадали с реальностью.
"""

from alembic import op

revision = "0097_dense_runtime"
down_revision = "0097"
branch_labels = None
depends_on = None


UPGRADE_SQL = """
ALTER TABLE roy_job_specs
    ADD COLUMN IF NOT EXISTS runtime text NOT NULL DEFAULT 'process';

ALTER TABLE roy_job_specs DROP CONSTRAINT IF EXISTS ck_roy_job_specs_runtime;
ALTER TABLE roy_job_specs
    ADD CONSTRAINT ck_roy_job_specs_runtime CHECK (runtime IN ('process', 'in-process'));

ALTER TABLE roy_nodes
    ADD COLUMN IF NOT EXISTS max_light_agents integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS active_light_slots integer NOT NULL DEFAULT 0;

ALTER TABLE roy_nodes DROP CONSTRAINT IF EXISTS ck_roy_nodes_max_light_agents;
ALTER TABLE roy_nodes ADD CONSTRAINT ck_roy_nodes_max_light_agents CHECK (max_light_agents >= 0);
ALTER TABLE roy_nodes DROP CONSTRAINT IF EXISTS ck_roy_nodes_active_light_slots;
ALTER TABLE roy_nodes ADD CONSTRAINT ck_roy_nodes_active_light_slots CHECK (active_light_slots >= 0);

UPDATE roy_nodes AS n
SET active_slots = COALESCE((
    SELECT count(*)
    FROM roy_job_specs AS s
    JOIN tasks AS t ON t.id = s.task_id
    WHERE s.claimed_by_node_id = n.node_id
      AND t.state IN ('starting', 'running')
      AND s.runtime = 'process'
), 0),
active_light_slots = COALESCE((
    SELECT count(*)
    FROM roy_job_specs AS s
    JOIN tasks AS t ON t.id = s.task_id
    WHERE s.claimed_by_node_id = n.node_id
      AND t.state IN ('starting', 'running')
      AND s.runtime = 'in-process'
), 0);
"""

DOWNGRADE_SQL = """
ALTER TABLE roy_nodes
    DROP COLUMN IF EXISTS active_light_slots,
    DROP COLUMN IF EXISTS max_light_agents;

ALTER TABLE roy_job_specs DROP CONSTRAINT IF EXISTS ck_roy_job_specs_runtime;
ALTER TABLE roy_job_specs DROP COLUMN IF EXISTS runtime;

UPDATE roy_nodes AS n
SET active_slots = COALESCE((
    SELECT count(*)
    FROM roy_job_specs AS s
    JOIN tasks AS t ON t.id = s.task_id
    WHERE s.claimed_by_node_id = n.node_id
      AND t.state IN ('starting', 'running')
), 0);
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
