"""C14 готовность сети и C12 ресурсные lease'ы.

`host_context` — то, что ожидается от хоста сейчас (boot, поколение сети, политика); `network_readiness` —
неизменяемые записи проверяющего (состояние выводит сервис из фактов). `resource_leases` — допуск по потолкам
пула: суммы живых lease'ов считаются под блокировкой `resource_profile`; освобождение — только по подтверждению.
"""

from alembic import op
from swarmdeck.db import ddl

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

_STATEMENTS = [
    """
CREATE TABLE host_context (
    id                 smallint PRIMARY KEY DEFAULT 1,
    revision           bigint NOT NULL DEFAULT 1,
    environment        text NOT NULL DEFAULT 'unset',
    boot_id            uuid,
    network_generation bigint NOT NULL DEFAULT 0,
    policy_digest      text,
    docker_backend     text,
    required_flows     jsonb NOT NULL DEFAULT '[]',
    readiness_ttl_ms   integer NOT NULL DEFAULT 30000,
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_host_context_singleton CHECK (id = 1),
    CONSTRAINT ck_host_context_revision CHECK (revision >= 1),
    CONSTRAINT ck_host_context_environment CHECK (environment ~ '^[a-z][a-z0-9_]{1,40}$'),
    CONSTRAINT ck_host_context_generation CHECK (network_generation >= 0),
    CONSTRAINT ck_host_context_digest CHECK (policy_digest IS NULL OR policy_digest ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT ck_host_context_backend CHECK (docker_backend IS NULL OR docker_backend IN ('iptables', 'nftables')),
    CONSTRAINT ck_host_context_flows CHECK (jsonb_typeof(required_flows) = 'array'),
    CONSTRAINT ck_host_context_ttl CHECK (readiness_ttl_ms BETWEEN 1000 AND 300000)
)""",
    "INSERT INTO host_context (id) VALUES (1)",
    """
CREATE TABLE network_readiness (
    readiness_id              uuid PRIMARY KEY,
    seq                       bigint GENERATED ALWAYS AS IDENTITY,
    flows_digest              text NOT NULL,
    environment               text NOT NULL,
    boot_id                   uuid NOT NULL,
    restore_epoch             bigint NOT NULL,
    network_generation        bigint NOT NULL,
    policy_digest             text NOT NULL,
    docker_backend            text NOT NULL,
    resource_profile_revision bigint NOT NULL,
    ipv4                      text NOT NULL,
    ipv6                      text NOT NULL,
    flow_results              jsonb NOT NULL,
    verified_at               timestamptz NOT NULL,
    expires_at                timestamptz NOT NULL,
    state                     text NOT NULL,
    limitations               text[] NOT NULL DEFAULT '{}',
    CONSTRAINT ck_network_readiness_epochs CHECK (restore_epoch >= 0 AND network_generation >= 0
        AND resource_profile_revision >= 0),
    CONSTRAINT ck_network_readiness_digest CHECK (policy_digest ~ '^sha256:[0-9a-f]{64}$'
        AND flows_digest ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT ck_network_readiness_backend CHECK (docker_backend IN ('iptables', 'nftables')),
    CONSTRAINT ck_network_readiness_ipv4 CHECK (ipv4 IN ('verified', 'failed')),
    CONSTRAINT ck_network_readiness_ipv6 CHECK (ipv6 IN ('verified', 'disabled_verified', 'failed')),
    CONSTRAINT ck_network_readiness_state CHECK (state IN ('ready', 'not_ready')),
    CONSTRAINT ck_network_readiness_flows CHECK (jsonb_typeof(flow_results) = 'array'),
    CONSTRAINT ck_network_readiness_expiry CHECK (expires_at > verified_at)
)""",
    "CREATE INDEX ix_network_readiness_verified ON network_readiness (verified_at DESC, seq DESC)",
    """
CREATE FUNCTION swarmdeck_require_revision_bump() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  -- любое изменение конфигурации обязано поднять revision: иначе привязанные к ней доказательства остались бы «свежими»
  IF (to_jsonb(NEW) - 'revision' - 'updated_at') IS DISTINCT FROM (to_jsonb(OLD) - 'revision' - 'updated_at')
     AND NEW.revision <= OLD.revision THEN
    RAISE EXCEPTION 'swarmdeck: изменение % требует роста revision', TG_TABLE_NAME
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END
$fn$""",
    """
CREATE FUNCTION swarmdeck_immutable_row() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'swarmdeck: запись % неизменяема', TG_TABLE_NAME USING ERRCODE = 'integrity_constraint_violation';
END
$fn$""",
    "CREATE TRIGGER network_readiness_immutable BEFORE UPDATE ON network_readiness "
    "FOR EACH ROW EXECUTE FUNCTION swarmdeck_immutable_row()",
    """
CREATE TABLE resource_profile (
    id                        smallint PRIMARY KEY DEFAULT 1,
    revision                  bigint NOT NULL DEFAULT 1,
    configured                boolean NOT NULL DEFAULT false,
    ram_bytes                 bigint NOT NULL DEFAULT 0,
    cpu_millicores            bigint NOT NULL DEFAULT 0,
    pids                      bigint NOT NULL DEFAULT 0,
    disk_bytes                bigint NOT NULL DEFAULT 0,
    inodes                    bigint NOT NULL DEFAULT 0,
    executor_ram_bytes        bigint NOT NULL DEFAULT 0,
    executor_cpu_millicores   bigint NOT NULL DEFAULT 0,
    executor_pids             bigint NOT NULL DEFAULT 0,
    executor_disk_bytes       bigint NOT NULL DEFAULT 0,
    executor_inodes           bigint NOT NULL DEFAULT 0,
    metrics_max_age_ms        integer NOT NULL DEFAULT 5000,
    lease_ttl_ms              integer NOT NULL DEFAULT 120000,
    updated_at                timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_resource_profile_singleton CHECK (id = 1),
    CONSTRAINT ck_resource_profile_revision CHECK (revision >= 1),
    CONSTRAINT ck_resource_profile_caps CHECK (ram_bytes >= 0 AND cpu_millicores >= 0 AND pids >= 0
        AND disk_bytes >= 0 AND inodes >= 0),
    CONSTRAINT ck_resource_profile_executor CHECK (executor_ram_bytes >= 0 AND executor_cpu_millicores >= 0
        AND executor_pids >= 0 AND executor_disk_bytes >= 0 AND executor_inodes >= 0),
    CONSTRAINT ck_resource_profile_age CHECK (metrics_max_age_ms BETWEEN 100 AND 600000),
    CONSTRAINT ck_resource_profile_ttl CHECK (lease_ttl_ms BETWEEN 1000 AND 3600000)
)""",
    "INSERT INTO resource_profile (id) VALUES (1)",
    """
CREATE TABLE resource_metrics (
    id                  smallint PRIMARY KEY DEFAULT 1,
    measured_at         timestamptz,
    ram_free_bytes      bigint,
    cpu_free_millicores bigint,
    pids_free           bigint,
    disk_free_bytes     bigint,
    inodes_free         bigint,
    CONSTRAINT ck_resource_metrics_singleton CHECK (id = 1),
    CONSTRAINT ck_resource_metrics_values CHECK (COALESCE(ram_free_bytes, 0) >= 0
        AND COALESCE(cpu_free_millicores, 0) >= 0 AND COALESCE(pids_free, 0) >= 0
        AND COALESCE(disk_free_bytes, 0) >= 0 AND COALESCE(inodes_free, 0) >= 0)
)""",
    "INSERT INTO resource_metrics (id) VALUES (1)",
    """
CREATE TABLE resource_shared_bases (
    shared_base_ref uuid PRIMARY KEY,
    ram_bytes       bigint NOT NULL DEFAULT 0,
    disk_bytes      bigint NOT NULL DEFAULT 0,
    inodes          bigint NOT NULL DEFAULT 0,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_resource_shared_bases_values CHECK (ram_bytes >= 0 AND disk_bytes >= 0 AND inodes >= 0)
)""",
    """
CREATE TABLE resource_leases (
    resource_lease_id uuid PRIMARY KEY,
    revision          bigint NOT NULL DEFAULT 1,
    task_id           uuid REFERENCES tasks (id),
    run_id            uuid REFERENCES agent_runs (run_id),
    kind              text NOT NULL,
    profile_revision  bigint NOT NULL,
    state             text NOT NULL,
    ram_bytes         bigint NOT NULL,
    cpu_millicores    bigint NOT NULL,
    pids              bigint NOT NULL,
    disk_bytes        bigint NOT NULL,
    inodes            bigint NOT NULL,
    shared_base_ref   uuid REFERENCES resource_shared_bases (shared_base_ref),
    physical_ref      text,
    expires_at        timestamptz NOT NULL,
    measured_at       timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    released_at       timestamptz,
    release_ack_id    uuid,
    CONSTRAINT ck_resource_leases_revision CHECK (revision >= 1),
    CONSTRAINT ck_resource_leases_kind CHECK (kind IN
        ('executor', 'browser_process', 'browser_context', 'display_vnc', 'service_job')),
    CONSTRAINT ck_resource_leases_state CHECK (state IN
        ('reserved', 'active', 'releasing', 'released', 'orphaned')),
    CONSTRAINT ck_resource_leases_amounts CHECK (ram_bytes >= 0 AND cpu_millicores >= 0 AND pids >= 0
        AND disk_bytes >= 0 AND inodes >= 0),
    CONSTRAINT ck_resource_leases_released CHECK (
        (state = 'released') = (released_at IS NOT NULL AND release_ack_id IS NOT NULL)),
    CONSTRAINT ck_resource_leases_physical CHECK (state <> 'active' OR physical_ref IS NOT NULL)
)""",
    "CREATE INDEX ix_resource_leases_live ON resource_leases (state) WHERE state <> 'released'",
    "CREATE INDEX ix_resource_leases_run ON resource_leases (run_id) WHERE run_id IS NOT NULL",
    "CREATE UNIQUE INDEX ux_resource_leases_executor ON resource_leases (run_id) "
    "WHERE kind = 'executor' AND state <> 'released'",
    """
CREATE FUNCTION swarmdeck_resource_lease_guard() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF NEW.resource_lease_id <> OLD.resource_lease_id OR NEW.kind <> OLD.kind
     OR NEW.ram_bytes <> OLD.ram_bytes OR NEW.cpu_millicores <> OLD.cpu_millicores
     OR NEW.pids <> OLD.pids OR NEW.disk_bytes <> OLD.disk_bytes OR NEW.inodes <> OLD.inodes
     OR NEW.task_id IS DISTINCT FROM OLD.task_id OR NEW.run_id IS DISTINCT FROM OLD.run_id
     OR NEW.shared_base_ref IS DISTINCT FROM OLD.shared_base_ref THEN
    RAISE EXCEPTION 'swarmdeck: объём и принадлежность resource_lease не меняются'
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF NEW.state <> OLD.state AND NOT (
       (OLD.state = 'reserved' AND NEW.state IN ('active', 'releasing', 'orphaned'))
    OR (OLD.state = 'active' AND NEW.state IN ('releasing', 'orphaned'))
    OR (OLD.state = 'orphaned' AND NEW.state = 'releasing')
    OR (OLD.state = 'releasing' AND NEW.state = 'released')) THEN
    RAISE EXCEPTION 'swarmdeck: недопустимый переход resource_lease % -> %', OLD.state, NEW.state
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF OLD.state = 'released' THEN
    RAISE EXCEPTION 'swarmdeck: освобождённый resource_lease неизменяем'
      USING ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END
$fn$""",
    "CREATE TRIGGER resource_leases_guard BEFORE UPDATE ON resource_leases "
    "FOR EACH ROW EXECUTE FUNCTION swarmdeck_resource_lease_guard()",
]


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)
    for table in ("host_context", "resource_profile", "resource_leases"):
        ddl.monotonic(op, table, "revision")
    for table in ("host_context", "resource_profile"):
        op.execute(
            f"CREATE TRIGGER {table}_revision_bump BEFORE UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION swarmdeck_require_revision_bump()"
        )
    ddl.grant_runtime(op, "host_context", "SELECT", "UPDATE")
    ddl.grant_runtime(op, "network_readiness", "SELECT", "INSERT")
    ddl.grant_retention(op, "network_readiness", "SELECT", "DELETE")
    ddl.grant_runtime(op, "resource_profile", "SELECT", "UPDATE")
    ddl.grant_runtime(op, "resource_metrics", "SELECT", "UPDATE")
    ddl.grant_runtime(op, "resource_shared_bases", "SELECT", "INSERT")
    ddl.grant_runtime(op, "resource_leases", "SELECT", "INSERT", "UPDATE")
