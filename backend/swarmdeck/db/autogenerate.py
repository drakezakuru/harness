"""Сравнение моделей со схемой для `alembic check` без косметических различий.

Схема в проекте создаётся миграциями с явным SQL (`op.execute(...)`), а не автогенерацией
из моделей. Поэтому имена индексов, ограничений и комментарии в базе из моделей не
выводятся: `alembic check` сравнивает их **по имени** и на каждом прогоне выдаёт сотни
операций, которые ничего не значат (`remove_index`, `remove_constraint`, `modify_comment`).

Здесь остаются только различия, которые значат для кода:

* состав таблиц и колонок;
* тип, размер и nullable колонок (`compare_type` в `env.py`);
* уникальность — по **набору колонок**, а не по имени ограничения;
* внешние ключи — по **(локальные колонки, целевая таблица, целевые колонки)**.

Правила:

* объект, который есть только в базе, — норма: индексы и ограничения объявляет миграция,
  модель описывает лишь те, на которые опирается код (`ON CONFLICT`, `unique=True`);
* объект из модели сравнивается с базой по составу: если в базе есть такой же по составу,
  различие только в имени и операцию выдавать не нужно.

Комментарии к объектам — документация в базе, модели их не объявляют (`comment=` в
`swarmdeck/core/models/` нет ни одного). Их сравнение отключается на уровне плагинов
автогенерации (Alembic >= 1.18), а не через `include_object`: у комментариев нет своего
вызова в этом хуке.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

# Плагины сравнения, которые нужны: схемы, таблицы, типы, ограничения, умолчания.
# Отсутствует `alembic.autogenerate.comments` — сравнение комментариев выключено.
AUTOGENERATE_PLUGINS: tuple[str, ...] = (
    "alembic.autogenerate.schemas",
    "alembic.autogenerate.tables",
    "alembic.autogenerate.types",
    "alembic.autogenerate.constraints",
    "alembic.autogenerate.defaults",
)

# Типы объектов, которые модель объявляет выборочно: сравниваем по составу, не по имени.
SIGNATURE_TYPES: frozenset[str] = frozenset(
    {"index", "unique_constraint", "foreign_key_constraint"}
)

# Имя опции с плагинами: поддержано не всеми версиями Alembic.
PLUGIN_OPTION = "autogenerate_plugins"
_MIN_ALEMBIC_WITH_PLUGINS = (1, 18)


def supports_autogenerate_plugins(version: str | None = None) -> bool:
    """Есть ли в Alembic механизм плагинов сравнения (`autogenerate_plugins`, >= 1.18)."""
    if version is None:
        import alembic

        version = alembic.__version__
    parts = []
    for chunk in version.split(".")[:2]:
        digits = "".join(char for char in chunk if char.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) >= _MIN_ALEMBIC_WITH_PLUGINS


def comparer_opts(
    connection: Any,
    *,
    plugin_support: bool | None = None,
    include_filter: Callable[[Any, str | None, str, bool, Any], bool] | None = None,
) -> dict[str, Any]:
    """Опции для `context.configure(...)`/`MigrationContext.configure(...)`.

    `compare_type=True` — расхождение типов это баг модели, его надо видеть.
    `compare_server_default` не включается: в моделях есть `FetchedValue()`
    (`network_readiness.seq`), на котором сравнение умолчаний в Alembic падает с
    `AssertionError`, — а умолчания задаёт миграция, не модель.
    """
    if plugin_support is None:
        plugin_support = supports_autogenerate_plugins()
    opts: dict[str, Any] = {
        "compare_type": True,
        "include_object": include_filter or build_filter(connection),
    }
    if plugin_support:
        opts[PLUGIN_OPTION] = list(AUTOGENERATE_PLUGINS)
    return opts


def _signature(obj: Any, type_: str) -> tuple[Any, ...] | None:
    """Состав объекта метадаты: то, что значит для кода. Имя в него не входит."""
    if type_ == "unique_constraint":
        return (tuple(column.name for column in obj.columns),)
    if type_ == "index":
        names = tuple(getattr(column, "name", None) for column in obj.columns)
        # Колонки-выражения приходят без имени: сравнить по составу нечего.
        return None if not names or None in names else names
    if type_ == "foreign_key_constraint":
        # `obj.columns` — все колонки таблицы; реальные ссылки лежат в `elements`.
        try:
            return (
                tuple(element.parent.name for element in obj.elements),
                obj.elements[0].column.table.name,
                tuple(element.column.name for element in obj.elements),
            )
        except Exception:  # noqa: BLE001 — неразрешённая ссылка: пусть различие видно
            return None
    return None


def reflected_signatures(
    tables: Iterable[str],
    unique_constraints_of: Callable[[str], Iterable[dict[str, Any]]],
    indexes_of: Callable[[str], Iterable[dict[str, Any]]],
    foreign_keys_of: Callable[[str], Iterable[dict[str, Any]]],
) -> dict[tuple[str, str], set[tuple[Any, ...]]]:
    """Составы объектов базы: `{(тип, таблица): {состав, ...}}`.

    Источники передаются функциями, чтобы правило сравнения можно было проверить без БД.
    """
    found: dict[tuple[str, str], set[tuple[Any, ...]]] = defaultdict(set)
    for table in tables:
        for unique in unique_constraints_of(table):
            columns = tuple(unique.get("column_names") or ())
            if columns and None not in columns:
                found[("unique_constraint", table)].add((columns,))
        for index in indexes_of(table):
            raw = tuple(index.get("column_names") or ())
            # Индекс с колонкой-выражением: состав не восстановить.
            if raw and all(isinstance(name, str) for name in raw):
                found[("index", table)].add(raw)
        for foreign in foreign_keys_of(table):
            local = tuple(foreign.get("constrained_columns") or ())
            remote = tuple(foreign.get("referred_columns") or ())
            referred = foreign.get("referred_table")
            if local and remote and referred:
                found[("foreign_key_constraint", table)].add((local, referred, remote))
    return found


def build_filter(
    connection: Any,
    *,
    tables: Iterable[str] | None = None,
    unique_constraints_of: Callable[[str], Iterable[dict[str, Any]]] | None = None,
    indexes_of: Callable[[str], Iterable[dict[str, Any]]] | None = None,
    foreign_keys_of: Callable[[str], Iterable[dict[str, Any]]] | None = None,
) -> Callable[[Any, str | None, str, bool, Any], bool]:
    """`include_object` для `MigrationContext.configure`.

    Снимок базы строится один раз, при первом вызове хука. Это существенно: хук нужен
    только автогенерации, а `alembic upgrade` его не вызывает. Если построить снимок
    заранее (`inspect` в момент `configure`), соединение окажется внутри транзакции,
    Alembic сочтёт её внешней и не закоммитит миграции — они молча откатятся.

    Источники можно подменить — так правило проверяется без PostgreSQL.
    """
    sources = (unique_constraints_of, indexes_of, foreign_keys_of)
    present: dict[tuple[str, str], set[tuple[Any, ...]]] | None = None

    def signatures() -> dict[tuple[str, str], set[tuple[Any, ...]]]:
        nonlocal present
        if present is None:
            nonlocal_tables = tables
            unique_of, indexes, foreign_of = sources
            if any(source is None for source in sources):
                from sqlalchemy import inspect

                inspector = inspect(connection)
                unique_of = inspector.get_unique_constraints
                indexes = inspector.get_indexes
                foreign_of = inspector.get_foreign_keys
                nonlocal_tables = inspector.get_table_names()
            present = reflected_signatures(
                nonlocal_tables or (), unique_of, indexes, foreign_of
            )
        return present

    def include(
        obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
    ) -> bool:
        if type_ not in SIGNATURE_TYPES:
            # Таблицы и колонки сравниваются всегда: это и есть структура.
            return True
        if reflected:
            # Объект есть в базе, модель его не объявляет — так и задумано.
            return False
        if compare_to is not None:
            return True
        signature = _signature(obj, type_)
        if signature is None:
            # Состав не восстановить — не скрываем, пусть различие будет видно.
            return True
        table = getattr(getattr(obj, "table", None), "name", None)
        return signature not in signatures().get((type_, table), set())

    return include
