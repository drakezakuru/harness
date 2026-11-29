"""Снимок фактических прав роли из PostgreSQL — для генератора и теста расхождений."""

from __future__ import annotations

import psycopg

from swarmdeck.db.grants._model import RoleGrants

TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
COLUMN_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "REFERENCES")
SEQUENCE_PRIVILEGES = ("USAGE", "SELECT", "UPDATE")

_RELATIONS = "c.relkind IN ('r', 'p', 'v', 'm', 'f')"


def _group(rows) -> dict[str, frozenset[str]]:
    grouped: dict[str, set[str]] = {}
    for name, privilege in rows:
        grouped.setdefault(name, set()).add(privilege)
    return {name: frozenset(privileges) for name, privileges in grouped.items()}


def snapshot(conn: psycopg.Connection, role: str) -> RoleGrants:
    """Права роли на таблицы, колонки и последовательности в схеме `public`.

    Колоночные права возвращаются только там, где нет права на всю таблицу, — иначе
    `has_table_privilege` уже покрывает колонку и матрица сравнивала бы одно и то же дважды.
    """
    tables = _group(conn.execute(
        "SELECT c.relname, p.privilege FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN unnest(%s::text[]) AS p(privilege) "
        f"WHERE n.nspname = 'public' AND {_RELATIONS} "
        "AND has_table_privilege(%s, c.oid, p.privilege)",
        (list(TABLE_PRIVILEGES), role),
    ).fetchall())

    column_rows = conn.execute(
        "SELECT c.relname, a.attname, p.privilege FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid "
        "CROSS JOIN unnest(%s::text[]) AS p(privilege) "
        f"WHERE n.nspname = 'public' AND {_RELATIONS} "
        "AND a.attnum > 0 AND NOT a.attisdropped "
        "AND has_column_privilege(%s, c.oid, a.attnum, p.privilege) "
        "AND NOT has_table_privilege(%s, c.oid, p.privilege)",
        (list(COLUMN_PRIVILEGES), role, role),
    ).fetchall()
    columns: dict[tuple[str, str], set[str]] = {}
    for table, column, privilege in column_rows:
        columns.setdefault((table, privilege), set()).add(column)

    sequences = _group(conn.execute(
        "SELECT c.relname, p.privilege FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN unnest(%s::text[]) AS p(privilege) "
        "WHERE n.nspname = 'public' AND c.relkind = 'S' "
        "AND has_sequence_privilege(%s, c.oid, p.privilege)",
        (list(SEQUENCE_PRIVILEGES), role),
    ).fetchall())

    return RoleGrants(
        tables=tables,
        columns={key: frozenset(names) for key, names in columns.items()},
        sequences=sequences,
    )