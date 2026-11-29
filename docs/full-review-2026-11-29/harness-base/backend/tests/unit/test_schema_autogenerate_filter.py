"""`swarmdeck.db.autogenerate`: какие расхождения моделей и схемы видны, а какие — косметика.

Миграции пишут схему явным SQL, поэтому имена индексов и ограничений в базе из моделей не
выводятся. Здесь проверяется правило фильтра без PostgreSQL: состав объектов подменяется
функциями-источниками.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from swarmdeck.db import autogenerate


def _column(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name)


def _on_table(obj: SimpleNamespace, table: str) -> SimpleNamespace:
    obj.table = SimpleNamespace(name=table)
    return obj


def _unique(*columns: str) -> SimpleNamespace:
    return _on_table(SimpleNamespace(columns=[_column(name) for name in columns]), "local_table")


def _index(*columns: str) -> SimpleNamespace:
    return _on_table(SimpleNamespace(columns=[_column(name) for name in columns]), "local_table")


def _foreign(
    local: tuple[str, ...], referred: str, remote: tuple[str, ...]
) -> SimpleNamespace:
    elements = [
        SimpleNamespace(
            parent=_column(name), column=SimpleNamespace(name=name, table=SimpleNamespace(name=referred))
        )
        for name in local
    ]
    for element, name in zip(elements, remote, strict=True):
        element.column = SimpleNamespace(name=name, table=SimpleNamespace(name=referred))
    return _on_table(SimpleNamespace(elements=elements), "local_table")


def _filter(tables: dict[str, dict[str, list]]):
    return autogenerate.build_filter(
        connection=None,
        tables=list(tables),
        unique_constraints_of=lambda table: tables[table].get("unique", []),
        indexes_of=lambda table: tables[table].get("indexes", []),
        foreign_keys_of=lambda table: tables[table].get("foreign", []),
    )


def test_object_present_only_in_database_is_not_reported():
    """Индекс объявлен миграцией: модели его не описывают, и это норма."""
    include = _filter({"local_table": {"indexes": [{"column_names": ["owner_id", "created_at"]}]}})
    assert include(_index("owner_id", "created_at"), None, "index", True, None) is False


def test_identical_index_with_a_different_name_is_cosmetic():
    include = _filter({"local_table": {"indexes": [{"column_names": ["owner_id", "created_at"]}]}})
    assert include(_index("owner_id", "created_at"), "ix_documents_owner", "index", False, None) is False


def test_index_missing_from_database_is_reported():
    include = _filter({"local_table": {"indexes": [{"column_names": ["owner_id"]}]}})
    assert include(_index("owner_id", "created_at"), None, "index", False, None) is True


def test_unique_constraint_is_compared_by_columns_not_by_name():
    """`ON CONFLICT (a, b)` в коде опирается на состав, а имя ограничения не значит."""
    include = _filter(
        {"local_table": {"unique": [{"column_names": ["source", "event_key"]}]}}
    )
    assert include(_unique("source", "event_key"), None, "unique_constraint", False, None) is False
    assert include(_unique("source"), None, "unique_constraint", False, None) is True


def test_foreign_key_is_compared_by_its_actual_references():
    """У FK `obj.columns` — все колонки таблицы; сравнение по ним всегда давало бы различие."""
    include = _filter(
        {"local_table": {"foreign": [
            {"constrained_columns": ["parent_id"], "referred_table": "parent",
             "referred_columns": ["id"]},
        ]}}
    )
    assert include(
        _foreign(("parent_id",), "parent", ("id",)), None, "foreign_key_constraint", False, None
    ) is False
    assert include(
        _foreign(("parent_id",), "parent", ("uuid",)), None, "foreign_key_constraint", False, None
    ) is True


def test_table_and_column_are_always_compared():
    """Структура — не косметика: таблицы и колонки фильтр не скрывает."""
    include = _filter({})
    assert include(SimpleNamespace(), "documents", "table", False, None) is True
    assert include(SimpleNamespace(), "documents", "column", False, None) is True
    assert include(SimpleNamespace(), "documents", "table", True, None) is True


def test_index_with_an_expression_column_is_not_hidden():
    """Состав индекса с выражением не восстановить — молча скрывать его нельзя."""
    include = _filter({"local_table": {"indexes": [{"column_names": [None]}]}})
    assert include(_index(None), None, "index", False, None) is True


def test_type_difference_is_never_filtered():
    """`modify_type` остаётся: это и есть расхождение, которое значит для кода."""
    opts = autogenerate.comparer_opts(
        connection=None, plugin_support=True, include_filter=lambda *args: True
    )
    assert opts["compare_type"] is True


@pytest.mark.parametrize(
    ("version", "expected"),
    [("1.20.0", True), ("1.18.0", True), ("1.17.4", False), ("1.13.0", False)],
)
def test_plugin_support_depends_on_the_alembic_version(version, expected):
    assert autogenerate.supports_autogenerate_plugins(version) is expected


def test_comments_are_excluded_from_autogenerate_plugins():
    """Комментарии в моделях не объявлены вовсе — их сравнение только шумит."""
    assert "alembic.autogenerate.comments" not in autogenerate.AUTOGENERATE_PLUGINS
    assert "alembic.autogenerate.types" in autogenerate.AUTOGENERATE_PLUGINS


def test_plugin_option_is_omitted_when_alembic_is_older():
    """На старом Alembic опция неизвестна: её отсутствие не должно ломать env.py."""
    opts = autogenerate.comparer_opts(
        connection=None, plugin_support=False, include_filter=lambda *args: True
    )
    assert autogenerate.PLUGIN_OPTION not in opts
    assert opts["compare_type"] is True


def test_server_default_comparison_stays_off():
    """В моделях есть `FetchedValue()`, на котором сравнение умолчаний в Alembic падает."""
    opts = autogenerate.comparer_opts(
        connection=None, plugin_support=True, include_filter=lambda *args: True
    )
    assert "compare_server_default" not in opts
