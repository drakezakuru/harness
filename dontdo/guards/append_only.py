"""B21: журналы только на добавление. UPDATE/DELETE/TRUNCATE отклоняются триггером для всех ролей.

Коррекция журнала — новой записью. Список таблиц — единственное место, где он задан;
миграции берут его отсюда, тест «так нельзя» проверяет каждую таблицу на живой БД.
"""

from __future__ import annotations

FUNCTION_NAME = "dontdo_append_only"

APPEND_ONLY_TABLES = frozenset(
    {
        "agent_checkpoints",
        "audit_log",
        "credential_audit",
        "credential_checks",
        "credential_ingestion_receipts",
        "journal_entries",
        "prompt_bundles",
        "prompt_versions",
        "roy_audit_log",
        "usage_event_keys",
        "usage_events",
        "verification_observations",
        "telegram_draft_versions",
        "telegram_reviews",
        "telegram_reconciliations",
    }
)

_FUNCTION = f"""
CREATE OR REPLACE FUNCTION {FUNCTION_NAME}() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION 'dontdo B21: таблица % допускает только добавление (% запрещён)',
    TG_TABLE_NAME, TG_OP USING ERRCODE = 'integrity_constraint_violation';
END
$fn$;
"""


def install_sql(table: str) -> list[str]:
    """SQL установки защиты на таблицу; неизвестная таблица — ошибка, список правится здесь."""
    if table not in APPEND_ONLY_TABLES:
        raise ValueError(f"{table}: нет в APPEND_ONLY_TABLES (dontdo/guards/append_only.py)")
    return [
        _FUNCTION,
        f"CREATE TRIGGER {table}_no_update_delete BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {FUNCTION_NAME}()",
        f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {FUNCTION_NAME}()",
    ]
