"""Модель ожидаемых прав роли: таблицы, колоночные права, последовательности."""

from __future__ import annotations

from dataclasses import dataclass, field

TableGrants = dict[str, frozenset[str]]
ColumnGrants = dict[tuple[str, str], frozenset[str]]
SequenceGrants = dict[str, frozenset[str]]


@dataclass(frozen=True)
class RoleGrants:
    tables: TableGrants = field(default_factory=dict)
    columns: ColumnGrants = field(default_factory=dict)
    sequences: SequenceGrants = field(default_factory=dict)

    def merged(self, other: RoleGrants) -> RoleGrants:
        """Объединяет объявления: подмодули одного пакета складываются, а не перекрывают друг друга."""
        return RoleGrants(
            tables=_union(self.tables, other.tables),
            columns=_union(self.columns, other.columns),
            sequences=_union(self.sequences, other.sequences),
        )


def _union(left, right):
    merged = {key: set(value) for key, value in left.items()}
    for key, value in right.items():
        merged.setdefault(key, set()).update(value)
    return {key: frozenset(value) for key, value in merged.items()}