"""0085: общий журнал harness-событий (B3) и раздельные доказательства доставки/применения steer.

`harness_streams`: по строке на корень дерева задач; `last_id` — счётчик курсора, увеличивается под замком строки, поэтому
курсор монотонен в порядке COMMIT (параллельные писатели выстраиваются в очередь; потерянных «поздних» событий нет).
`harness_events`: проекция событий runtime/сервера в общий `journal_entries`; уникальный источник (run_id, source, source_seq)
даёт дедупликацию повторной проекции, `stream_id` — персистентный курсор переподключения. Неизменяема (триггер).
`harness_override_evidence`: delivered и applied (оба — на точный запуск: PK override+фаза+run) — отдельно от `task_overrides.consumed_at`.
Неизменяема (триггер). Права runtime: streams SELECT/INSERT/UPDATE, остальные SELECT/INSERT.

Откат: таблицы удаляются только пустые — строки означают журнал и доказательства пользовательской работы.
"""

from alembic import op

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
CREATE TABLE harness_streams (
    root_task_id  uuid PRIMARY KEY REFERENCES tasks (id),
    owner_id      uuid NOT NULL,
    last_id       bigint NOT NULL DEFAULT 0,
    low_watermark bigint NOT NULL DEFAULT 0,
    CONSTRAINT ck_harness_streams_marks CHECK (low_watermark >= 0 AND last_id >= low_watermark)
);

CREATE TABLE harness_events (
    root_task_id uuid NOT NULL REFERENCES harness_streams (root_task_id),
    stream_id    bigint NOT NULL,
    event_id     uuid NOT NULL UNIQUE,
    task_id      uuid NOT NULL REFERENCES tasks (id),
    run_id       uuid NOT NULL REFERENCES agent_runs (run_id),
    source       text NOT NULL,
    source_seq   bigint NOT NULL,
    session_id   uuid NOT NULL REFERENCES session_runs (session_id),
    entry_id     uuid NOT NULL REFERENCES journal_entries (entry_id),
    kind         text NOT NULL,
    occurred_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (root_task_id, stream_id),
    CONSTRAINT uq_harness_events_source UNIQUE (run_id, source, source_seq),
    CONSTRAINT ck_harness_events_source CHECK (source IN ('runtime', 'server')),
    CONSTRAINT ck_harness_events_seq CHECK (source_seq >= 1 AND stream_id >= 1)
);
CREATE INDEX ix_harness_events_task ON harness_events (task_id, stream_id);

CREATE TABLE harness_override_evidence (
    override_id uuid NOT NULL REFERENCES task_overrides (id),
    phase       text NOT NULL,
    task_id     uuid NOT NULL REFERENCES tasks (id),
    run_id      uuid NOT NULL REFERENCES agent_runs (run_id),
    attempt_no  integer NOT NULL,
    run_epoch   bigint NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (override_id, phase, run_id),
    CONSTRAINT ck_harness_override_evidence_phase CHECK (phase IN ('delivered', 'applied'))
);
CREATE UNIQUE INDEX uq_harness_override_applied ON harness_override_evidence (override_id) WHERE phase = 'applied';
CREATE INDEX ix_harness_override_evidence_task ON harness_override_evidence (task_id);

CREATE FUNCTION swarmdeck_harness_control_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'harness control records are immutable';
END
$fn$;
CREATE TRIGGER harness_events_guard BEFORE UPDATE OR DELETE ON harness_events
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_control_guard();
CREATE TRIGGER harness_override_evidence_guard BEFORE UPDATE OR DELETE ON harness_override_evidence
    FOR EACH ROW EXECUTE FUNCTION swarmdeck_harness_control_guard();

GRANT SELECT, INSERT, UPDATE ON harness_streams TO swarmdeck_runtime;
GRANT SELECT, INSERT ON harness_events, harness_override_evidence TO swarmdeck_runtime;
"""

DOWNGRADE_SQL = r"""
DROP TABLE IF EXISTS harness_override_evidence CASCADE;
DROP TABLE IF EXISTS harness_events CASCADE;
DROP TABLE IF EXISTS harness_streams CASCADE;
DROP FUNCTION IF EXISTS swarmdeck_harness_control_guard();
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("harness_events", "harness_override_evidence"):
        if bind.exec_driver_sql(f"SELECT EXISTS (SELECT 1 FROM {table})").scalar():
            raise RuntimeError(f"{table} содержит строки: откат 0085 удалил бы журнал и доказательства применения")
    op.execute(DOWNGRADE_SQL)
