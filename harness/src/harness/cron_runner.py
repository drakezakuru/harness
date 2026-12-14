# SPDX-License-Identifier: MIT
"""Independent MIT/stdlib cron tick orchestrator (S138-09)."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .cron_schedule import (
    DEFAULT_GRACE_SECONDS,
    DEFAULT_MAX_CATCH_UP,
    CronSpec,
    CronValidationError,
    due_occurrences,
    parse_cron_spec,
)
from .cron_store import (
    CronDeliveryDispatcher,
    CronHistoryEntry,
    CronJob,
    CronStore,
    CronSymlinkError,
    normalize_utc_timestamp,
)
from .safety import redact

TaskRunner = Callable[[dict[str, Any], datetime], tuple[bool, str]]

_ATTEMPTED_STATUSES = frozenset({"completed", "failed"})


@dataclass(frozen=True)
class TickOccurrence:
    """Outcome of a single claimed and processed cron occurrence."""

    job_id: str
    scheduled_at_utc: str
    status: str
    claim_id: str
    summary: str = ""
    error: str | None = None
    seconds: int | None = None
    steps: int | None = None
    delivery_channel: str = "local"
    delivery_ok: bool = True
    receipt_path: str | None = None
    delivery_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "scheduled_at_utc": self.scheduled_at_utc,
            "status": self.status,
            "claim_id": self.claim_id,
            "summary": self.summary,
            "error": self.error,
            "seconds": self.seconds,
            "steps": self.steps,
            "delivery_channel": self.delivery_channel,
            "delivery_ok": self.delivery_ok,
            "receipt_path": self.receipt_path,
            "delivery_error": self.delivery_error,
        }


@dataclass(frozen=True)
class TickReport:
    """Structured summary returned by a single ``run_cron_tick`` pass."""

    scheduler_enabled: bool
    now_utc: str
    executed: tuple[TickOccurrence, ...] = ()
    skipped_disabled: tuple[str, ...] = ()
    skipped_claimed: tuple[tuple[str, str], ...] = ()
    errors: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "scheduler_enabled": self.scheduler_enabled,
            "now_utc": self.now_utc,
            "executed": [item.to_dict() for item in self.executed],
            "skipped_disabled": list(self.skipped_disabled),
            "skipped_claimed": [
                {"job_id": job_id, "scheduled_at_utc": ts}
                for job_id, ts in self.skipped_claimed
            ],
            "errors": [dict(err) for err in self.errors],
        }


def _parse_utc_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise CronValidationError("datetime.naive")
    return value.astimezone(timezone.utc)


def _parse_iso_utc(raw: str) -> datetime:
    normalized = normalize_utc_timestamp(raw)
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    return datetime.fromisoformat(normalized).astimezone(timezone.utc)


def job_to_cron_spec(job: CronJob) -> CronSpec:
    """Convert a persisted ``CronJob`` into a validated ``CronSpec``."""
    budget: dict[str, int] = {}
    if job.seconds is not None:
        budget["seconds"] = job.seconds
    if job.steps is not None:
        budget["steps"] = job.steps
    payload: dict[str, Any] = {
        "enabled": job.enabled,
        "rrule": job.rrule,
        "tzid": job.timezone,
        "budget": budget,
        "catch_up": job.catch_up,
        "delivery": "local" if job.delivery == "both" else job.delivery,
    }
    if job.at is not None:
        payload["at"] = job.at
    return parse_cron_spec(payload)


def _last_attempted_run_utc(entries: list[CronHistoryEntry]) -> datetime | None:
    latest: datetime | None = None
    for entry in entries:
        if entry.status not in _ATTEMPTED_STATUSES:
            continue
        candidate = _parse_iso_utc(entry.scheduled_at_utc)
        if latest is None or candidate > latest:
            latest = candidate
    return latest


def _execute_claimed(
    store: CronStore,
    job: CronJob,
    scheduled_at: datetime,
    claim_id: str,
    dispatcher: CronDeliveryDispatcher,
    task_runner: TaskRunner | None,
) -> TickOccurrence:
    canonical_ts = normalize_utc_timestamp(scheduled_at)
    error: str | None = None
    if task_runner is not None:
        started = time.monotonic()
        try:
            ok, raw_summary = task_runner(job.to_dict(), scheduled_at)
            elapsed = time.monotonic() - started
            summary = redact(str(raw_summary or ""))
            if job.seconds is not None and elapsed > job.seconds:
                status = "failed"
                error = "budget_exceeded: seconds"
            elif bool(ok):
                status = "completed"
            else:
                status = "failed"
                error = summary or "task_runner returned False"
        except Exception as exc:  # noqa: BLE001 — never crash tick loop or leave claim unclosed
            status = "failed"
            summary = ""
            error = redact(f"{type(exc).__name__}: {exc}")
    else:
        status = "completed"
        summary = redact(job.prompt or f"scheduled {job.job_id}")

    delivery = dispatcher.dispatch(
        job.job_id,
        canonical_ts,
        status,
        summary=summary,
        seconds=job.seconds,
        steps=job.steps,
        channel=job.delivery,
        telegram_key_file=job.telegram_key_file,
    )
    delivery_status = "ok" if delivery.ok else f"failed: {delivery.error or 'delivery error'}"

    entry = store.complete_occurrence(
        job.job_id,
        canonical_ts,
        status,
        summary=summary,
        error=error,
        seconds=job.seconds,
        steps=job.steps,
        claim_id=claim_id,
        delivery_status=delivery_status,
    )
    return TickOccurrence(
        job_id=job.job_id,
        scheduled_at_utc=entry.scheduled_at_utc,
        status=entry.status,
        claim_id=claim_id,
        summary=entry.summary,
        error=entry.error,
        seconds=job.seconds,
        steps=job.steps,
        delivery_channel=delivery.channel,
        delivery_ok=delivery.ok,
        receipt_path=str(delivery.receipt_path) if delivery.receipt_path is not None else None,
        delivery_error=delivery.error,
    )


def run_cron_tick(
    store: CronStore,
    *,
    now_utc: datetime | None = None,
    dispatcher: CronDeliveryDispatcher | None = None,
    task_runner: TaskRunner | None = None,
    respect_scheduler_flag: bool = True,
    max_catch_up: int = DEFAULT_MAX_CATCH_UP,
    grace_seconds: int = DEFAULT_GRACE_SECONDS,
    worker_id: str | None = None,
) -> TickReport:
    """Run a single non-blocking cron tick over persisted jobs in ``store``."""
    now = _parse_utc_datetime(now_utc)
    canonical_now = normalize_utc_timestamp(now)
    scheduler_enabled = store.is_scheduler_enabled()

    if respect_scheduler_flag and not scheduler_enabled:
        return TickReport(
            scheduler_enabled=False,
            now_utc=canonical_now,
            executed=(),
            skipped_disabled=(),
            skipped_claimed=(),
            errors=(),
        )

    effective_dispatcher = dispatcher if dispatcher is not None else CronDeliveryDispatcher(store)
    executed: list[TickOccurrence] = []
    skipped_disabled: list[str] = []
    skipped_claimed: list[tuple[str, str]] = []
    errors: list[dict[str, str]] = []

    for job in store.list_jobs():
        if not job.enabled:
            skipped_disabled.append(job.job_id)
            continue

        try:
            spec = job_to_cron_spec(job)
        except CronValidationError as exc:
            errors.append({"job_id": job.job_id, "error": str(exc)})
            continue

        last_run_utc = _last_attempted_run_utc(store.list_history(job.job_id))
        slots = due_occurrences(
            spec,
            last_run_utc,
            now,
            max_catch_up=max_catch_up,
            grace_seconds=grace_seconds,
        )
        for scheduled_at in slots:
            claim = store.claim_occurrence(
                job.job_id,
                scheduled_at,
                worker_id=worker_id,
                respect_enabled=respect_scheduler_flag,
            )
            if not claim.claimed:
                if claim.reason == "already_claimed":
                    skipped_claimed.append((job.job_id, claim.scheduled_at_utc))
                elif claim.reason in {"scheduler_disabled", "job_disabled"}:
                    skipped_disabled.append(job.job_id)
                continue
            try:
                executed.append(
                    _execute_claimed(
                        store,
                        job,
                        scheduled_at,
                        claim.claim_id,
                        effective_dispatcher,
                        task_runner,
                    )
                )
            except CronSymlinkError:
                raise
            except Exception as exc:  # noqa: BLE001 — fail-closed per occurrence
                errors.append({"job_id": job.job_id, "error": redact(f"{type(exc).__name__}: {exc}")})

    return TickReport(
        scheduler_enabled=scheduler_enabled,
        now_utc=canonical_now,
        executed=tuple(executed),
        skipped_disabled=tuple(skipped_disabled),
        skipped_claimed=tuple(skipped_claimed),
        errors=tuple(errors),
    )


__all__ = [
    "TaskRunner",
    "TickOccurrence",
    "TickReport",
    "job_to_cron_spec",
    "run_cron_tick",
]
