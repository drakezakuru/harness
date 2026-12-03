"""Structured cycle stage tracker (`ENG-02`, `PROTOCOL.md §8`).

No fabricated stages are ever invented when none were started by the engine.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Literal

StageStatus = Literal["pending", "running", "done", "failed", "partial", "aborted", "skipped"]


@dataclass
class StageRecord:
    id: str
    index: int
    total: int | None
    title: str
    status: StageStatus = "running"
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StageRecord:
        total_raw = data.get("total")
        return cls(
            id=str(data["id"]),
            index=int(data["index"]),
            total=int(total_raw) if total_raw is not None else None,
            title=str(data["title"]),
            status=str(data.get("status") or "running"),  # type: ignore[arg-type]
            summary=str(data.get("summary") or ""),
        )


class StageTracker:
    """Thread-safe lifecycle tracker emitting `stage.started` / `stage.finished` protocol events."""

    def __init__(self, emitter: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._emitter = emitter
        self._stages: list[StageRecord] = []
        self._active_id: str | None = None

    def stage_start(self, stage_id: str, title: str, *, total: int | None = None) -> StageRecord:
        sid = stage_id.strip()
        if not sid:
            raise ValueError("stage_id required")
        with self._lock:
            existing = next((s for s in self._stages if s.id == sid), None)
            if existing is not None:
                existing.status = "running"
                if total is not None:
                    existing.total = int(total)
                rec = existing
            else:
                rec = StageRecord(
                    id=sid,
                    index=len(self._stages) + 1,
                    total=int(total) if total is not None else None,
                    title=title,
                    status="running",
                )
                self._stages.append(rec)
            self._active_id = rec.id
            payload = {
                "stage_id": rec.id,
                "index": rec.index,
                "total": rec.total,
                "title": rec.title,
            }
        if self._emitter is not None:
            self._emitter("stage.started", payload)
        return rec

    def stage_finish(
        self,
        stage_id: str,
        *,
        status: Literal["done", "failed", "partial", "aborted", "skipped"] = "done",
        summary: str = "",
    ) -> StageRecord:
        if status not in ("done", "failed", "partial", "aborted", "skipped"):
            raise ValueError(f"invalid terminal stage status: {status!r}")
        with self._lock:
            rec = next((s for s in self._stages if s.id == stage_id), None)
            if rec is None:
                raise KeyError(f"unknown stage_id: {stage_id!r}")
            rec.status = status
            rec.summary = summary
            if self._active_id == stage_id:
                self._active_id = None
            payload = {
                "stage_id": rec.id,
                "status": rec.status,
                "summary": rec.summary,
            }
        if self._emitter is not None:
            self._emitter("stage.finished", payload)
        return rec

    @property
    def active_stage(self) -> StageRecord | None:
        with self._lock:
            if self._active_id is None:
                return None
            return next((s for s in self._stages if s.id == self._active_id), None)

    def snapshot(self) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        with self._lock:
            active = next((s.to_dict() for s in self._stages if s.id == self._active_id), None)
            return active, [s.to_dict() for s in self._stages]

    def restore(self, active: dict[str, Any] | None, stages: list[dict[str, Any]] | None) -> None:
        with self._lock:
            self._stages = [StageRecord.from_dict(item) for item in (stages or []) if isinstance(item, dict) and "id" in item]
            self._active_id = str(active["id"]) if isinstance(active, dict) and active.get("id") else None
