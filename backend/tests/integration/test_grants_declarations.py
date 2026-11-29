"""Декларации прав не расходятся с чистой БД после всех миграций (PostgreSQL)."""

import psycopg
import pytest

from swarmdeck.db import grants
from swarmdeck.db.grants._introspect import snapshot
from swarmdeck.db.roles import RETENTION, RUNTIME

pytestmark = pytest.mark.pg


def _diff(kind: str, expected: dict, actual: dict) -> str:
    lines = [f"{kind}: декларация != БД"]
    for key in sorted(set(expected) | set(actual), key=str):
        if expected.get(key) != actual.get(key):
            lines.append(f"  {key}: {sorted(expected.get(key, ()))} != {sorted(actual.get(key, ()))}")
    return "\n".join(lines)


@pytest.mark.parametrize("role", [RUNTIME, RETENTION])
def test_declarations_match_a_clean_database_after_all_migrations(pg_template, role):
    with psycopg.connect(pg_template.sync_conninfo, autocommit=True) as conn:
        actual = snapshot(conn, role)
    expected = grants.for_role(role)
    assert actual.tables == expected.tables, _diff("таблицы", expected.tables, actual.tables)
    assert actual.columns == expected.columns, _diff("колонки", expected.columns, actual.columns)
    assert actual.sequences == expected.sequences, _diff("последовательности", expected.sequences, actual.sequences)