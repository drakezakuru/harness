"""DDL-помощники для миграций: права ролей, монотонные счётчики, append-only (правило — в dontdo)."""

from __future__ import annotations

from typing import Any

from dontdo.guards.append_only import install_sql
from swarmdeck.db.roles import RETENTION, RUNTIME

_MONOTONIC_FN = """
CREATE OR REPLACE FUNCTION swarmdeck_monotonic() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE col text;
BEGIN
  FOREACH col IN ARRAY TG_ARGV LOOP
    IF (to_jsonb(NEW) ->> col)::numeric < (to_jsonb(OLD) ->> col)::numeric THEN
      RAISE EXCEPTION 'swarmdeck: счётчик % не может уменьшаться', col
        USING ERRCODE = 'check_violation';
    END IF;
  END LOOP;
  RETURN NEW;
END
$fn$;
"""


def create_monotonic_function(op: Any) -> None:
    op.execute(_MONOTONIC_FN)


def monotonic(op: Any, table: str, *columns: str) -> None:
    """Эпохи и revision только растут (fencing не должен откатываться даже вручную)."""
    args = ", ".join(f"'{c}'" for c in columns)
    op.execute(
        f"CREATE TRIGGER {table}_monotonic BEFORE UPDATE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION swarmdeck_monotonic({args})"
    )


def grant_runtime(op: Any, table: str, *privileges: str) -> None:
    op.execute(f"GRANT {', '.join(privileges)} ON {table} TO {RUNTIME}")


def grant_retention(op: Any, table: str, *privileges: str) -> None:
    op.execute(f"GRANT {', '.join(privileges)} ON {table} TO {RETENTION}")


def append_only(op: Any, table: str) -> None:
    for statement in install_sql(table):
        op.execute(statement)
