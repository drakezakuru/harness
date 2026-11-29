"""Версионированное хранилище наборов скиллов: proposal -> review -> apply -> rollback.

Хранилище файловое (атомарная замена JSON), без БД: скиллы — конфигурация
агентов, а не транзакционные данные. Каждое применение и каждый откат
добавляют ревизию с полным снимком каталога, поэтому откат обратим и
аудируем. Все операции идемпотентны и защищены `RLock`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from .conflicts import detect_conflicts, resolve_conflicts
from .models import SkillConflict, SkillContext, SkillSet

Decision = Literal["approve", "reject"]
ConflictPolicy = Literal["raise", "skip"]


class ChangeKind(StrEnum):
    ADD = "add"
    UPDATE = "update"
    REMOVE = "remove"
    DISABLE = "disable"
    ENABLE = "enable"


class SkillChange(BaseModel):
    """Одна правка каталога. `expected_version` — оптимистичная блокировка."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ChangeKind
    slug: str
    skill: SkillSet | None = None
    expected_version: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> SkillChange:
        needs_skill = self.kind in (ChangeKind.ADD, ChangeKind.UPDATE)
        if needs_skill and self.skill is None:
            raise ValueError("skill is required for add/update")
        if not needs_skill and self.skill is not None:
            raise ValueError("skill must be omitted for remove/disable/enable")
        if self.skill is not None and self.skill.slug != self.slug:
            raise ValueError("change.slug must equal skill.slug")
        if self.kind in (ChangeKind.REMOVE, ChangeKind.DISABLE, ChangeKind.ENABLE):
            if self.expected_version is None:
                raise ValueError("expected_version is required for this change")
        return self

    def digest(self) -> str:
        payload = {
            "kind": self.kind.value,
            "slug": self.slug,
            "skill": self.skill.canonical() if self.skill is not None else None,
            "expected_version": self.expected_version,
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class Proposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    change: SkillChange
    author: str
    status: Literal["pending", "approved", "rejected", "applied"]
    reviewer: str | None = None
    revision: str | None = None
    created_at: str
    reviewed_at: str | None = None


class Revision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    parent: str | None
    kind: Literal["apply", "rollback"]
    change: SkillChange | None
    catalog: dict[str, SkillSet]
    conflicts: tuple[SkillConflict, ...]
    digest: str
    created_at: str


class StoreState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposals: list[Proposal] = []
    history: list[Revision] = []
    current: str | None = None


class CatalogSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    revision: str | None
    digest: str
    catalog: dict[str, SkillSet]

    def visible(self, context: SkillContext) -> list[SkillSet]:
        return sorted(
            (skill for skill in self.catalog.values() if skill.is_visible(context)),
            key=lambda item: item.slug,
        )

    def conflicts(self, context: SkillContext) -> list[SkillConflict]:
        return detect_conflicts(self.visible(context))


class SkillStoreError(RuntimeError):
    """Базовая ошибка хранилища скиллов."""


class ProposalNotFound(SkillStoreError):
    pass


class ReviewRequired(SkillStoreError):
    pass


class ProposalAlreadyReviewed(SkillStoreError):
    pass


class SlugExists(SkillStoreError):
    pass


class SlugMissing(SkillStoreError):
    pass


class VersionConflict(SkillStoreError):
    pass


class NoRevision(SkillStoreError):
    pass


class SkillConflictError(SkillStoreError):
    def __init__(self, conflicts: list[SkillConflict]) -> None:
        self.conflicts = conflicts
        pairs = ", ".join(f"{item.first}/{item.second}:{item.reason}" for item in conflicts)
        super().__init__(f"skill conflicts: {pairs}")


def _catalog_digest(catalog: dict[str, SkillSet]) -> str:
    payload = {slug: skill.canonical() for slug, skill in catalog.items()}
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class SkillStore:
    """Процедурное хранилище с review-гейтом и откатом на ревизию."""

    def __init__(self, root: Path, *, clock: Callable[[], str] | None = None) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._path = self._root / "skills-store.json"
        self._clock = clock or (lambda: datetime.now(UTC).isoformat())
        self._lock = threading.RLock()
        self._state = self._load()

    def _load(self) -> StoreState:
        if not self._path.exists():
            return StoreState()
        try:
            raw = self._path.read_text(encoding="utf-8")
            return StoreState.model_validate_json(raw)
        except Exception as exc:
            raise SkillStoreError("skills store file is corrupt") from exc

    def _save(self, state: StoreState) -> None:
        blob = state.model_dump_json(indent=2).encode("utf-8")
        handle = tempfile.NamedTemporaryFile(
            mode="wb", dir=self._root, prefix=".skills-", suffix=".tmp", delete=False
        )
        target = Path(handle.name)
        try:
            with handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(target, self._path)
            dir_fd = os.open(self._root, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if target.exists():
                target.unlink()

    def _current_revision(self) -> Revision | None:
        if self._state.current is None:
            return None
        return next((item for item in self._state.history if item.id == self._state.current), None)

    @staticmethod
    def _make_revision(
        revision_id: str,
        parent: str | None,
        kind: Literal["apply", "rollback"],
        change: SkillChange | None,
        catalog: dict[str, SkillSet],
        created_at: str,
    ) -> Revision:
        return Revision(
            id=revision_id,
            parent=parent,
            kind=kind,
            change=change,
            catalog=dict(catalog),
            conflicts=tuple(detect_conflicts(catalog.values())),
            digest=_catalog_digest(catalog),
            created_at=created_at,
        )

    def propose(self, change: SkillChange, author: str) -> Proposal:
        proposal_id = hashlib.sha256(f"{change.digest()}|{author}".encode()).hexdigest()[:16]
        with self._lock:
            for existing in self._state.proposals:
                if existing.id == proposal_id:
                    return existing
            proposal = Proposal(
                id=proposal_id,
                change=change,
                author=author,
                status="pending",
                created_at=self._clock(),
            )
            self._state.proposals.append(proposal)
            self._save(self._state)
            return proposal

    def review(self, proposal_id: str, decision: Decision, reviewer: str) -> Proposal:
        expected = "approved" if decision == "approve" else "rejected"
        with self._lock:
            proposal = self._find(proposal_id)
            if proposal.status == expected and proposal.reviewer == reviewer:
                return proposal
            if proposal.status != "pending":
                raise ProposalAlreadyReviewed(f"proposal {proposal_id} is {proposal.status}")
            updated = proposal.model_copy(
                update={"status": expected, "reviewer": reviewer, "reviewed_at": self._clock()}
            )
            self._replace_proposal(updated)
            self._save(self._state)
            return updated

    def apply(self, proposal_id: str) -> Revision:
        with self._lock:
            proposal = self._find(proposal_id)
            if proposal.status == "applied" and proposal.revision is not None:
                applied = next(item for item in self._state.history if item.id == proposal.revision)
                return applied
            if proposal.status != "approved":
                raise ReviewRequired(f"proposal {proposal_id} is {proposal.status}, not approved")
            current = self._current_revision()
            catalog = dict(current.catalog) if current is not None else {}
            self._apply_change(catalog, proposal.change)
            revision_id = f"r{len(self._state.history) + 1:04d}"
            revision = self._make_revision(
                revision_id,
                current.id if current is not None else None,
                "apply",
                proposal.change,
                catalog,
                self._clock(),
            )
            self._state.history.append(revision)
            self._state.current = revision.id
            applied_proposal = proposal.model_copy(update={"status": "applied", "revision": revision.id})
            self._replace_proposal(applied_proposal)
            self._save(self._state)
            return revision

    def rollback(self, revision_id: str | None = None) -> Revision:
        with self._lock:
            current = self._current_revision()
            if current is None:
                raise NoRevision("nothing to roll back")
            if revision_id is None and current.parent is None:
                catalog: dict[str, SkillSet] = {}
            else:
                target_id = current.parent if revision_id is None else revision_id
                target = next((item for item in self._state.history if item.id == target_id), None)
                if target is None:
                    raise NoRevision(f"revision {target_id} not found")
                if target.id == current.id:
                    return current
                catalog = copy.deepcopy(target.catalog)
            revision_id = f"r{len(self._state.history) + 1:04d}"
            revision = self._make_revision(
                revision_id,
                current.id,
                "rollback",
                None,
                catalog,
                self._clock(),
            )
            self._state.history.append(revision)
            self._state.current = revision.id
            self._save(self._state)
            return revision

    def snapshot(self) -> CatalogSnapshot:
        with self._lock:
            current = self._current_revision()
            if current is None:
                return CatalogSnapshot(revision=None, digest=_catalog_digest({}), catalog={})
            return CatalogSnapshot(
                revision=current.id, digest=current.digest, catalog=dict(current.catalog)
            )

    def select(self, context: SkillContext, *, on_conflict: ConflictPolicy = "raise") -> list[SkillSet]:
        visible = self.snapshot().visible(context)
        conflicts = detect_conflicts(visible)
        if not conflicts:
            return visible
        if on_conflict == "raise":
            raise SkillConflictError(conflicts)
        resolved = resolve_conflicts(visible)
        if detect_conflicts(resolved):
            raise SkillConflictError(conflicts)
        return resolved

    def render_instructions(
        self, context: SkillContext, *, on_conflict: ConflictPolicy = "raise"
    ) -> str:
        """Готовый текст-инструкция для агента, детерминированный по порядку."""
        selected = self.select(context, on_conflict=on_conflict)
        snapshot = self.snapshot()
        header = f"# swarmdeck skills (revision {snapshot.revision or 'none'})"
        blocks = [header]
        for skill in selected:
            origin = f" [{skill.origin}]" if skill.origin else ""
            blocks.append(f"## {skill.slug} v{skill.version}{origin}\n\n{skill.instructions.rstrip()}")
        return "\n\n".join(blocks) + "\n"

    def _find(self, proposal_id: str) -> Proposal:
        proposal = next((item for item in self._state.proposals if item.id == proposal_id), None)
        if proposal is None:
            raise ProposalNotFound(f"proposal {proposal_id} not found")
        return proposal

    def _replace_proposal(self, proposal: Proposal) -> None:
        self._state.proposals = [proposal if item.id == proposal.id else item for item in self._state.proposals]

    @staticmethod
    def _apply_change(catalog: dict[str, SkillSet], change: SkillChange) -> None:
        existing = catalog.get(change.slug)
        if change.kind == ChangeKind.ADD:
            if existing is not None:
                raise SlugExists(f"skill {change.slug} already exists")
            assert change.skill is not None
            catalog[change.slug] = change.skill
            return
        if existing is None:
            raise SlugMissing(f"skill {change.slug} does not exist")
        if change.expected_version is not None and existing.version != change.expected_version:
            raise VersionConflict(f"skill {change.slug} is at {existing.version}")
        if change.kind == ChangeKind.UPDATE:
            assert change.skill is not None
            catalog[change.slug] = change.skill
        elif change.kind == ChangeKind.REMOVE:
            catalog.pop(change.slug)
        elif change.kind == ChangeKind.DISABLE:
            catalog[change.slug] = existing.model_copy(update={"disabled": True})
        elif change.kind == ChangeKind.ENABLE:
            catalog[change.slug] = existing.model_copy(update={"disabled": False})
