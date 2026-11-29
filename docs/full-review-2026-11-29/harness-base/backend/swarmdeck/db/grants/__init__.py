"""Ожидаемые права ролей PostgreSQL: подмодули объявляют, пакет собирает сам.

Подмодуль объявляет `ROLE`, `TABLES`, `COLUMNS` и `SEQUENCES`. Новый подмодуль
подхватывается без правки этого файла — как роутеры и jobs.

Файлы `runtime.py` и `retention.py` сгенерированы `scripts/generate_grants.py`
из чистой БД после всех миграций; руками их не правят. Тест
`tests/integration/test_grants_declarations.py` падает, если миграции и
декларации разошлись.
"""

from __future__ import annotations

import importlib
import pkgutil

from swarmdeck.db.grants._model import ColumnGrants, RoleGrants, SequenceGrants, TableGrants
from swarmdeck.db.roles import RUNTIME


def _declared() -> dict[str, RoleGrants]:
    found: dict[str, RoleGrants] = {}
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        role = getattr(module, "ROLE", None)
        if not role:
            raise RuntimeError(f"{module.__name__}: не объявлена ROLE")
        declared = RoleGrants(
            tables=dict(getattr(module, "TABLES", {})),
            columns=dict(getattr(module, "COLUMNS", {})),
            sequences=dict(getattr(module, "SEQUENCES", {})),
        )
        found[role] = found[role].merged(declared) if role in found else declared
    return found


_BY_ROLE = _declared()


def for_role(role: str) -> RoleGrants:
    return _BY_ROLE.get(role, RoleGrants())


def tables(role: str) -> TableGrants:
    return for_role(role).tables


def columns(role: str) -> ColumnGrants:
    return for_role(role).columns


def sequences(role: str) -> SequenceGrants:
    return for_role(role).sequences


def delete_allowed(role: str = RUNTIME) -> frozenset[str]:
    """Таблицы, где роли разрешён DELETE: согласованный список выводится из объявлений, а не дублируется."""
    return frozenset(table for table, privileges in tables(role).items() if "DELETE" in privileges)