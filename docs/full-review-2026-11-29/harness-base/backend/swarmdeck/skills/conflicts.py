"""Детерминированное обнаружение конфликтов между наборами скиллов.

Конфликт — это ситуация, когда одному и тому же контексту соответствуют две
разные инструкции. Правила:

1. Явное объявление `conflicts_with` (симметрично).
2. Пересекающиеся скоупы при разных fingerprint инструкций.

Результат не зависит от порядка входных наборов: пары отсортированы, причины
стабильны, дубликаты убраны.
"""

from __future__ import annotations

from collections.abc import Iterable

from .models import SkillConflict, SkillSet


def _reason(left: SkillSet, right: SkillSet) -> str | None:
    explicitly = left.slug in right.conflicts_with or right.slug in left.conflicts_with
    overlapping = left.applies.shares_constraint(right.applies)
    if not (explicitly or overlapping):
        return None
    if left.instructions == right.instructions:
        return None
    if explicitly and not overlapping:
        return "declared_conflict"
    if explicitly and overlapping:
        return "declared_and_scope_overlap"
    return "scope_overlap"


def detect_conflicts(skill_sets: Iterable[SkillSet]) -> list[SkillConflict]:
    ordered = sorted(skill_sets, key=lambda item: (item.slug, item.version, item.fingerprint()))
    conflicts: dict[tuple[str, str, str], SkillConflict] = {}
    for index, left in enumerate(ordered):
        for right in ordered[index + 1 :]:
            reason = _reason(left, right)
            if reason is None:
                continue
            conflict = SkillConflict.make(left, right, reason)
            conflicts[(conflict.first, conflict.second, conflict.reason)] = conflict
    return sorted(conflicts.values(), key=lambda item: (item.first, item.second, item.reason))


def conflicting_slugs(skill_sets: Iterable[SkillSet]) -> frozenset[str]:
    slugs: set[str] = set()
    for conflict in detect_conflicts(skill_sets):
        slugs.add(conflict.first)
        slugs.add(conflict.second)
    return frozenset(slugs)


def resolve_conflicts(skill_sets: Iterable[SkillSet]) -> list[SkillSet]:
    """Детерминированно убирает конфликтующие наборы.

    Побеждает более высокая версия; при равенстве — меньший slug. Победитель
    тоже удаляется, если он конфликтует с кем-то ещё (fail-closed): нельзя
    тихо выбрать одну из двух противоречащих инструкций.
    """
    items = list(skill_sets)
    losers: set[str] = set()
    for conflict in detect_conflicts(items):
        by_slug = {item.slug: item for item in items}
        left = by_slug[conflict.first]
        right = by_slug[conflict.second]
        ranked = sorted(
            (left, right),
            key=lambda item: (-item.version_key[0], -item.version_key[1], -item.version_key[2], item.slug),
        )
        losers.add(ranked[1].slug)
    return sorted((item for item in items if item.slug not in losers), key=lambda item: item.slug)
