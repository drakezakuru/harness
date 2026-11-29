"""Роли PostgreSQL (DB-01): кто владеет схемой и что может runtime. Идемпотентно."""

from __future__ import annotations

MIGRATOR = "swarmdeck_migrator"
RUNTIME = "swarmdeck_runtime"
RETENTION = "swarmdeck_retention"
BACKUP = "swarmdeck_backup"
ALL_ROLES = (MIGRATOR, RUNTIME, RETENTION, BACKUP)

# NOLOGIN: логин-роли и пароли выдаёт bootstrap сервера (секреты не в коде и не в git).
_ENSURE_ROLES_SQL = """
DO $do$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['swarmdeck_migrator','swarmdeck_runtime','swarmdeck_retention','swarmdeck_backup']
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('CREATE ROLE %I NOLOGIN', r);
    END IF;
  END LOOP;
END
$do$;
GRANT pg_read_all_data TO swarmdeck_backup;
-- pg_dump выключает защиту строк (RLS) и падает на таблице, где она действует, если роль её не обходит; `pg_read_all_data` её не обходит.
-- Атрибуты ролей не наследуются через членство: BYPASSRLS нужен и самой роли (SET ROLE), и логину бэкапа (bootstrap).
ALTER ROLE swarmdeck_backup BYPASSRLS;
"""


def ensure_roles_sql() -> str:
    return _ENSURE_ROLES_SQL


def bootstrap_sql() -> str:
    """Роли + право владельца схемы создавать объекты в `public` (PostgreSQL 15+ этого по умолчанию не даёт). Выполнять
    администратором **в целевой базе**: `python -m swarmdeck.db.roles | psql -d <база>`. Идемпотентно."""
    return _ENSURE_ROLES_SQL + f"GRANT CREATE ON SCHEMA public TO {MIGRATOR};\n"


if __name__ == "__main__":
    print(bootstrap_sql())
