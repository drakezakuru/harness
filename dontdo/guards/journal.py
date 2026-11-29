"""B7/B21/B22/B33: границы доступа, секретов и целостности журнала."""

from __future__ import annotations

from dontdo.guards.base import GuardViolation

MAX_SUMMARY_BYTES = 4096


def assert_summary_size(summary: str) -> None:
    """Не допускает тихого усечения inline summary."""
    if len(summary.encode("utf-8")) > MAX_SUMMARY_BYTES:
        raise GuardViolation("B22", "Сводка журнала слишком велика.", code="payload_too_large")


def assert_truncation_metadata(
    *,
    entries_truncated: bool,
    payload_truncated: bool,
    entry_count: int,
    first_seq: int | None,
    last_seq: int,
    payload_artifact_id: object | None = None,
    payload_digest: str | None = None,
    payload_bytes: int | None = None,
) -> None:
    """Флаги усечения и неизменные границы seq должны согласовываться."""
    if entry_count < 0 or last_seq < 0:
        raise GuardViolation("B22", "Границы журнала некорректны.", code="validation_error")
    if entry_count == 0:
        if entries_truncated or first_seq is not None or last_seq != 0:
            raise GuardViolation("B22", "Границы журнала потеряны.", code="validation_error")
    elif first_seq is None or first_seq < 1 or last_seq < first_seq or last_seq != entry_count:
        raise GuardViolation("B22", "Границы журнала потеряны.", code="validation_error")

    has_payload_metadata = any(
        value is not None for value in (payload_artifact_id, payload_digest, payload_bytes)
    )
    if has_payload_metadata and any(
        value is None for value in (payload_artifact_id, payload_digest, payload_bytes)
    ):
        raise GuardViolation("B22", "Ссылка на payload неполна.", code="validation_error")
    if payload_bytes is not None and payload_bytes < 0:
        raise GuardViolation("B22", "Размер payload некорректен.", code="validation_error")
    if payload_truncated and not has_payload_metadata:
        raise GuardViolation("B22", "Усечение payload не подтверждено.", code="validation_error")


def assert_can_read_session(
    *, owner: bool, actor_run_id: object | None, session_run_id: object | None
) -> None:
    """Агент читает только собственный run; чужой и отсутствующий run неразличимы."""
    if owner:
        return
    if actor_run_id is None or actor_run_id != session_run_id:
        raise GuardViolation("B33", "Сессия не найдена.", code="not_found")
