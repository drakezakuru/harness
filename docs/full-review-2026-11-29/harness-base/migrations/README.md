# A14 integration migrations

All files here are **artifacts**. The task forbids adding files to
`backend/alembic/versions`, so the owner must place them there (or apply the
SQL by hand after a backup).  Every agent independently used revision `0070`
with `down_revision = "0069"`; that would create six heads.  Apply in the order
below, renumbering the revision id/down_revision as shown.

Current alembic head in this checkout: `0069_roy_integration`.

| # | Artifact | Replaces agent revision | Needs previous | Changes |
|---|---|---|---|---|
| 1 | `0070_applier_role.sql` | `0070_applier_role.py` | 0069 | `tasks.ck_tasks_role` += `applier` |
| 2 | `0071_audit_and_node_id.sql` | `0070_audit_and_node_id.sql` | 0069 | `roy_audit_log` idempotent create, `agent_registry.node_id` text→uuid + FK/index, `audit_log` view, grants |
| 3 | `0072_artifacts_retention.sql` | `0070_artifacts_retention.py` | 0069 | column-level `GRANT`s for `swarmdeck_retention` |
| 4 | `0073_roy_nodes_slots_draining.sql` | `0070_roy_nodes_slots_draining.py` | 0069 | `roy_nodes.active_slots`, `roy_nodes.draining` + backfill |
| 5 | `0074_roy_node_secrets.sql` | `0070_roy_node_secrets.sql` | 0069 | `roy_node_secrets` table, `roy_node_metrics.cpu_count` |
| 6 | `0075_roy_model_prices.sql` | `0070_roy_model_prices.sql` | 0069 | `roy_model_prices` table |

No migration is needed by: a14-audit HTTP wiring, a14-cost-ui, a14-dashboard,
a14-kpi, a14-merge-core, a14-models, a14-paths, a14-plan-dag, a14-queue,
a14-report, a14-selfreview, a14-wave-conflicts, a14-worker, a14-git-copy.

## Alembic wrapper pattern

For each artifact create `backend/alembic/versions/<rev>_<name>.py` with the
unique revision/down_revision from the table, and:

```python
from pathlib import Path
from alembic import op

revision = "0073"          # unique per row above
down_revision = "0072"     # previous row; first row keeps "0069"

def upgrade() -> None:
    sql = (Path(__file__).resolve().parents[3] / "migrations" / "0073_roy_nodes_slots_draining.sql").read_text(
        encoding="utf-8"
    )
    sql = sql.replace("BEGIN;\n", "", 1).rsplit("COMMIT;", 1)[0]
    op.execute(sql)


def downgrade() -> None:
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS draining")
    op.execute("ALTER TABLE roy_nodes DROP COLUMN IF EXISTS active_slots")
```

The `BEGIN;`/`COMMIT;` removal is required because alembic already runs the
migration in a transaction.  Keep the `.sql` files next to the repo (not inside
`backend/alembic/versions`).

## Manual order (psql)

```bash
export DSN=...   # value from a 600 file, never echo it
for f in \
  0070_applier_role.sql \
  0071_audit_and_node_id.sql \
  0072_artifacts_retention.sql \
  0073_roy_nodes_slots_draining.sql \
  0074_roy_node_secrets.sql \
  0075_roy_model_prices.sql
do
  psql "$DSN" -v ON_ERROR_STOP=1 -f "migrations/$f"
done
```

After that run `backend/scripts/generate_grants.py` so
`backend/swarmdeck/db/grants/runtime.py` and `retention.py` are regenerated.

## Important

- `0071` rewrites `agent_registry.node_id` from text names to uuid and creates
  missing `roy_nodes` rows. It is one-way; take a backup first.
- `0072` needs the login role `swarmdeck_retention` to exist.
- `0071` includes `BEGIN;`/`COMMIT;`; strip them when running through alembic.
- None of these SQL files were executed against a live database by the
  integrator (forbidden). They are syntax-reviewed only.