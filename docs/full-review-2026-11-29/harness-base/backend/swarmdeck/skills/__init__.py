"""Hermes-наборы скиллов: YAML, версии, скоупы, review и откат.

Публичный API пакета сгруппирован здесь; внутренняя разбивка:

- `models` — `SkillSet`, `SkillScope`, `SkillContext`, `SkillConflict`;
- `loader` — разбор/сериализация YAML-подмножества;
- `conflicts` — детерминированное обнаружение и разрешение конфликтов;
- `store` — версионированное хранилище с review-гейтом и rollback.
"""

from __future__ import annotations

from .conflicts import conflicting_slugs, detect_conflicts, resolve_conflicts
from .loader import dump_skill_set, iter_skill_sets, load_skill_set, load_skill_sets
from .models import (
    ScopeAxis,
    SkillConflict,
    SkillContext,
    SkillLoadError,
    SkillScope,
    SkillSet,
)
from .store import (
    CatalogSnapshot,
    ChangeKind,
    NoRevision,
    Proposal,
    ProposalAlreadyReviewed,
    ProposalNotFound,
    ReviewRequired,
    Revision,
    SkillChange,
    SkillConflictError,
    SkillStore,
    SkillStoreError,
    SlugExists,
    SlugMissing,
    VersionConflict,
)

__all__ = [
    "CatalogSnapshot",
    "ChangeKind",
    "NoRevision",
    "Proposal",
    "ProposalAlreadyReviewed",
    "ProposalNotFound",
    "ReviewRequired",
    "Revision",
    "ScopeAxis",
    "SkillChange",
    "SkillConflict",
    "SkillConflictError",
    "SkillContext",
    "SkillLoadError",
    "SkillScope",
    "SkillSet",
    "SkillStore",
    "SkillStoreError",
    "SlugExists",
    "SlugMissing",
    "VersionConflict",
    "conflicting_slugs",
    "detect_conflicts",
    "dump_skill_set",
    "iter_skill_sets",
    "load_skill_set",
    "load_skill_sets",
    "resolve_conflicts",
]
