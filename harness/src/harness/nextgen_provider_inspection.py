"""Read-only, bounded inspection of an existing NextGen provider run.

This module has no admission, provider, credential, or store-construction edge.
Databases are opened through descriptor-pinned ``mode=ro`` SQLite connections;
missing paths are never initialized.  Only validated record fields reach the
small canonical report.  In particular, transport completion is not model
verification and an absent allocation receipt is unknown, not zero usage.
"""
from __future__ import annotations

import base64
import binascii
import errno
import hashlib
import math
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .model import validate_provider_call_receipt
from .atomic_write import file_identity
from .nextgen_transport_failure import (
    MAX_ATTEMPT_ORDINAL, MAX_OBSERVED_AT_UNIX_S, MAX_RECORD_BYTES, MAX_RETRY_AFTER_SECONDS,
    _KINDS, _read_private_transport_failure, _record_path, _validate_persisted_record,
)
from .nextgen_policy import NextGenPolicy, PinnedStateDirectory, PolicyError, RootBinding
from .nextgen_program_store import (
    COMPOSITION_VERSION,
    ComponentEvidence,
    ComponentObservation,
    GenerationExecution,
    GenerationNonpass,
    GenerationReview,
    ReviewStepReservation,
    read_composition_file,
)
from .nextgen_provider_runtime import (
    ProviderComposition,
    read_provider_call_admissions,
)
from .nextgen_review_artifact import ReviewArtifact
from .nextgen_review_models import BudgetObservation, PipelineResult, canonical
from .nextgen_store import find_generation_result
from .nextgen_work import (
    SCHEMA_VERSION,
    AttemptLease,
    AttemptRecord,
    AttemptStatus,
    OutboxDelivery,
    Phase,
    ProcessIdentity,
    ReviewTransmission,
    ReviewVerdict,
    TaskRecord,
    TaskStatus,
    WaitKind,
    WorkError,
    canonical_json,
    digest_json,
    load_json_object,
)

INSPECTION_FORMAT = "nextgen.provider-inspection.v1"
RECOVERY_FORMAT = "nextgen.provider-recovery.v1"
RECOVERY_MAX_BYTES = 40 * 1024
ROLES = ("builder", "technical", "client")
COUNTERS = (
    "reserved_attempts", "transport_started", "transport_completed",
    "transport_incomplete", "blocked_attempts",
)
OUTCOMES = ("planned", "reserved", "candidate_pending", "accepted", "nonpass", "unknown")
_RESULT_FIELDS = {
    "format", "request_id", "status", "reason", "budget", "artifact_path",
    "candidate_sha", "builder_provider_identity", "builder_model_identity",
    "diagnostic_path", "execution_result_path",
}
_ACTIVE_ATTEMPTS = {
    AttemptStatus.PREPARED, AttemptStatus.IMPLEMENTING, AttemptStatus.VERIFYING,
    AttemptStatus.WHOLE_BODY_REVIEW, AttemptStatus.TAIL_REREVIEW, AttemptStatus.RETRY_WAIT,
}
_RECEIPT_SUFFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\.json\Z").fullmatch
_STABLE_FAILURE_CODES = frozenset({
    "adapter_failed", "provider_call_limit", "review_cancelled",
    "attempt_evidence_unreadable", "builder_budget_exhausted", "builder_failed",
    "builder_ended_modelerror", "builder_output_exceeded", "builder_timeout",
    "cancelled", "cancelled_before_start", "executor_deadline_exceeded",
    "foreign_candidate_path", "generation_deadline_expired", "journal_evidence_exceeded",
    "journal_evidence_unreadable", "missing_sha", "owned_cleanup_failed", "profile_unavailable",
    "program.nonpass", "program.unknown", "recovery.candidate_unadmitted", "review.inconclusive",
    "review.rejected", "review.repair_required", "review.verification_required",
    "source_dirty", "termination_unconfirmed",
})
_DETERMINISTIC_NONPASS_CODES = frozenset({"review.rejected"})
_EXPIRED_NONPASS_REASON = "generation_deadline_expired"
_MAX_DATABASE_BYTES = 64 * 1024 * 1024
_MAX_RECORDS = 256
_MAX_EVIDENCE_FILES = 256


class ProviderInspectionError(WorkError):
    """Stable inspection refusal; never contains raw stored diagnostics."""


def _fail(code: str = "provider:inspection_invalid") -> None:
    raise ProviderInspectionError(code)


def _object(raw: str | bytes, code: str = "provider:inspection_invalid") -> dict[str, Any]:
    try:
        return load_json_object(raw)
    except (ValueError, TypeError, WorkError) as exc:
        raise ProviderInspectionError(code) from exc


def _one(rows: list[Any], code: str = "provider:state_lineage") -> Any:
    if len(rows) != 1:
        _fail(code)
    return rows[0]


def _state_error(exc: BaseException, missing_code: str) -> ProviderInspectionError:
    """Map only known path failures to bounded public codes."""
    detail = str(exc) if isinstance(exc, PolicyError) else ""
    if detail in {"state:missing", "state:database_missing", "state:parent_missing"}:
        return ProviderInspectionError(missing_code)
    if isinstance(exc, sqlite3.Error):
        return ProviderInspectionError("provider:state_invalid")
    if isinstance(exc, OSError) and exc.errno == errno.ELOOP:
        return ProviderInspectionError("provider:private_state_required")
    if "replaced" in detail or detail in {"state:changed", "state:close_incomplete"} \
            or not isinstance(exc, PolicyError):
        return ProviderInspectionError("provider:state_changed")
    return ProviderInspectionError("provider:private_state_required")


@contextmanager
def _readonly_database(directory: Path, *, missing_code: str) -> Iterator[sqlite3.Connection]:
    """Use the reviewed read-only pinned path; preserve primary and close errors.

    ``PinnedStateDirectory`` owns parent/database/sidecar validation and checks
    the live pathname before and after connection use.  It also closes SQLite in
    a ``finally`` even when that verification fails.  This wrapper additionally
    guarantees that root cleanup follows a connection-close failure without
    replacing an earlier typed inspection failure.
    """
    root: PinnedStateDirectory | None = None
    connection: sqlite3.Connection | None = None
    failure: BaseException | None = None
    close_failure: ProviderInspectionError | None = None
    try:
        try:
            root = PinnedStateDirectory(directory, readonly=True)
            info = root.stat("state.sqlite3")
            if not 0 < info.st_size <= _MAX_DATABASE_BYTES:
                _fail("provider:inspection_bounds")
            connection = root.connect()
            yield connection
        except ProviderInspectionError as exc:
            failure = exc
            raise
        except PolicyError as exc:
            failure = exc
            raise _state_error(exc, missing_code) from exc
        except (OSError, sqlite3.Error) as exc:
            failure = exc
            raise _state_error(exc, missing_code) from exc
        except BaseException as exc:
            failure = exc
            raise
    finally:
        if root is not None and connection is not None:
            try:
                root.close_connection(connection)
            except (PolicyError, OSError, sqlite3.Error) as exc:
                close_failure = _state_error(exc, missing_code)
        if root is not None:
            try:
                root.close()
            except (PolicyError, OSError) as exc:
                close_failure = close_failure or _state_error(exc, missing_code)
        if close_failure is not None:
            if failure is None:
                raise close_failure
            # Descriptors were still drained.  Keep the original typed refusal;
            # never leak an OS/provider message while noting cleanup failed.
            failure.add_note(close_failure.args[0])


def _schema(conn: sqlite3.Connection, table: str, version: int) -> None:
    try:
        actual_version = conn.execute("PRAGMA user_version").fetchone()[0]
        found = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,),
        ).fetchone()[0]
        check = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
    except (sqlite3.Error, TypeError, IndexError) as exc:
        raise ProviderInspectionError("provider:state_invalid") from exc
    if actual_version != version or found != 1 or check != "ok":
        _fail("provider:state_invalid")


def _task_from_row(row: sqlite3.Row, intake_json: str) -> TaskRecord:
    try:
        task = TaskRecord.from_row({**dict(row), "intent_json": intake_json})
        intent = _object(intake_json, "provider:state_lineage")
        if task.intent.to_dict() != type(task.intent).from_dict(intent).to_dict() \
                or row["payload_hash"] != task.intent.intent_digest:
            _fail("provider:state_lineage")
        return task
    except ProviderInspectionError:
        raise
    except (ValueError, TypeError, KeyError, WorkError) as exc:
        raise ProviderInspectionError("provider:state_lineage") from exc


def _attempt_from_row(row: sqlite3.Row) -> AttemptRecord:
    try:
        values = dict(row)
        values.update(_object(row["claim_json"], "provider:state_lineage"))
        for name in ("status", "ended_wall_seconds", "result_json", "review_json", "phase", "worker_json"):
            values[name] = row[name]
        attempt = AttemptRecord.from_row(values)
        if ((attempt.lease_epoch, attempt.run_id, attempt.run_epoch, attempt.task_id) != (
                row["lease_epoch"], row["run_id"], row["run_epoch"], row["task_id"])
                or row["active"] != (attempt.status in _ACTIVE_ATTEMPTS)
                or attempt.task_revision < 1):
            _fail("provider:state_lineage")
        return attempt
    except ProviderInspectionError:
        raise
    except (ValueError, TypeError, KeyError, WorkError) as exc:
        raise ProviderInspectionError("provider:state_lineage") from exc


def _outbox_from_row(row: sqlite3.Row) -> OutboxDelivery:
    try:
        if row["idempotency_key"] != "nextgen:" + row["delivery_id"]:
            _fail("provider:state_lineage")
        return OutboxDelivery(
            delivery_id=row["delivery_id"], task_id=row["task_id"], attempt_id=row["attempt_id"],
            kind=row["kind"], payload=_object(row["payload_json"], "provider:state_lineage"),
            payload_digest=row["payload_digest"], status=row["status"],
            send_attempts=row["send_attempts"], not_before_wall_seconds=row["not_before_wall_seconds"],
            reason=row["reason"],
        )
    except ProviderInspectionError:
        raise
    except (ValueError, TypeError, KeyError, WorkError) as exc:
        raise ProviderInspectionError("provider:state_lineage") from exc


def _read_main_state(state: Path, composition: ProviderComposition, binding: RootBinding):
    with _readonly_database(state, missing_code="provider:state_missing") as conn:
        _schema(conn, "programs", SCHEMA_VERSION)
        program = _one(conn.execute("SELECT * FROM programs LIMIT 2").fetchall())
        intakes = conn.execute("SELECT * FROM intake LIMIT 2").fetchall()
        tasks = conn.execute("SELECT * FROM tasks LIMIT 2").fetchall()
        if len(intakes) != 1 or len(tasks) != 1:
            _fail("provider:state_lineage")
        intake, task_row = intakes[0], tasks[0]
        if intake["task_id"] != task_row["task_id"]:
            _fail("provider:state_lineage")
        task = _task_from_row(task_row, intake["intent_json"])
        stored_binding = RootBinding.from_dict(_object(program["binding_json"], "provider:state_lineage"))
        policy = NextGenPolicy.from_dict(_object(program["policy_json"], "provider:state_lineage"))
        try:
            composition.validate_intent(binding, task.intent)
            policy.validate_intent(task.intent)
        except (ValueError, TypeError, WorkError) as exc:
            raise ProviderInspectionError("provider:state_lineage") from exc
        if stored_binding != binding or program["program_id"] != composition.program_id \
                or program["base_sha"] != composition.base_sha \
                or program["config_digest"] != composition.config_digest \
                or task.task_id != composition.task_id or intake["program_id"] != composition.program_id \
                or intake["intent_digest"] != task.intent.intent_digest \
                or policy.grant != task.intent.grant or policy.max_pending_candidates != 1:
            _fail("provider:state_lineage")
        rows = conn.execute("SELECT * FROM attempts ORDER BY number LIMIT 2").fetchall()
        if len(rows) > 1 or any(row["task_id"] != task.task_id for row in rows):
            _fail("provider:state_lineage")
        attempt = _attempt_from_row(rows[0]) if rows else None
        if (attempt is None) != (task.attempts == 0) or attempt is not None and task.attempts != 1:
            _fail("provider:state_lineage")
        if attempt is not None and (task.active_attempt_id is not None) != bool(rows[0]["active"]):
            _fail("provider:state_lineage")
        outbox_rows = conn.execute("SELECT * FROM outbox ORDER BY delivery_id LIMIT 2").fetchall()
        if len(outbox_rows) > 1:
            _fail("provider:state_lineage")
        outbox = _outbox_from_row(outbox_rows[0]) if outbox_rows else None
        if outbox is not None and (outbox.task_id != task.task_id or attempt is None
                                   or outbox.attempt_id != attempt.attempt_id):
            _fail("provider:state_lineage")
        registered: list[tuple[ProcessIdentity, str, str]] = []
        if attempt is not None:
            process_rows = conn.execute(
                "SELECT identity_json,component,correlation_id FROM component_processes "
                "WHERE attempt_id=? ORDER BY rowid LIMIT 257", (attempt.attempt_id,),
            ).fetchall()
            if len(process_rows) > _MAX_RECORDS:
                _fail("provider:inspection_bounds")
            for proc_row in process_rows:
                try:
                    identity = ProcessIdentity.from_dict(
                        _object(proc_row["identity_json"], "provider:state_lineage"))
                except ProviderInspectionError:
                    raise
                except (WorkError, ValueError, TypeError, KeyError) as exc:
                    raise ProviderInspectionError("provider:state_lineage") from exc
                if not isinstance(proc_row["component"], str) \
                        or not isinstance(proc_row["correlation_id"], str):
                    _fail("provider:state_lineage")
                registered.append((identity, proc_row["component"], proc_row["correlation_id"]))
        return {
            "program_status": program["status"], "task": task, "attempt": attempt,
            "attempt_row": None if not rows else dict(rows[0]), "outbox": outbox,
            "registered_processes": registered,
        }


def _schema_versions_exact(value: Any) -> bool:
    """Every stored ``schema_version`` must be a real integer, never a bool."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "schema_version" and type(item) is not int:
                return False
            if not _schema_versions_exact(item):
                return False
    elif isinstance(value, list):
        return all(_schema_versions_exact(item) for item in value)
    return True


def _read_records(state: Path, attempt: AttemptRecord | None) -> list[dict[str, Any]]:
    directory = state / "composition"
    if not directory.exists():
        if attempt is not None:
            _fail("provider:composition_missing")
        return []
    with _readonly_database(directory, missing_code="provider:composition_missing") as conn:
        _schema(conn, "records", COMPOSITION_VERSION)
        count = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        if type(count) is not int or count > _MAX_RECORDS:
            _fail("provider:inspection_bounds")
        rows = conn.execute("SELECT * FROM records ORDER BY sequence").fetchall()
        result = []
        previous = "0" * 64
        last_sequence = 0
        for row in rows:
            raw = row["record_json"]
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > 2 * 1024 * 1024 \
                    or row["previous_digest"] != previous \
                    or row["record_digest"] != hashlib.sha256(raw.encode("utf-8")).hexdigest() \
                    or row["sequence"] != last_sequence + 1:
                _fail("provider:composition_lineage")
            value = _object(raw, "provider:composition_lineage")
            if canonical_json(value) != raw:
                _fail("provider:composition_lineage")
            if set(value) != {"schema_version", "lease", "kind", "record"} \
                    or type(value["schema_version"]) is not int \
                    or value["schema_version"] != COMPOSITION_VERSION or value["kind"] != row["kind"] \
                    or row["kind"] not in {"claimed", "process", "candidate", "review_reserved",
                                           "reviewed", "nonpass", "interrupted"} \
                    or not _schema_versions_exact(value):
                _fail("provider:composition_lineage")
            lease_value = value["lease"]
            try:
                lease = AttemptLease(**lease_value)
            except (WorkError, ValueError, TypeError) as exc:
                raise ProviderInspectionError("provider:composition_lineage") from exc
            if attempt is None or (lease.task_id, lease.attempt_id) != (attempt.task_id, attempt.attempt_id) \
                    or row["attempt_id"] != attempt.attempt_id:
                _fail("provider:composition_lineage")
            result.append({"sequence": row["sequence"], "kind": row["kind"],
                           "record_digest": row["record_digest"], "lease": lease,
                           "record": value["record"]})
            previous = row["record_digest"]
            last_sequence = row["sequence"]
        return result


def _typed_records(records: list[dict[str, Any]], task: TaskRecord,
                   attempt: AttemptRecord | None = None,
                   expected_generation_id: str | None = None):
    # Two-argument calls preserve the reviewer/owner helper contract: full attempt
    # lineage checks apply when the caller supplies the inspected attempt context.
    candidates = []
    reviews = []
    nonpasses = []
    reservations = []
    observations = []
    evidence = []
    for item in records:
        raw = item["record"]
        kind = item["kind"]
        if kind == "candidate":
            try:
                execution = GenerationExecution.from_dict(raw)
            except (WorkError, ValueError, TypeError) as exc:
                raise ProviderInspectionError("provider:composition_lineage") from exc
            original = item["lease"]
            if not execution.candidate.same_lineage(original, task.intent.intent_digest, task.intent.parent_base_sha):
                _fail("provider:composition_lineage")
            if attempt is not None or expected_generation_id is not None:
                if attempt is None or expected_generation_id is None \
                        or (original.run_id, original.run_epoch, original.attempt_id,
                            original.epoch, original.task_id) != (
                            attempt.run_id, attempt.run_epoch, attempt.attempt_id,
                            attempt.lease_epoch, attempt.task_id) \
                        or (execution.candidate.run_id, execution.candidate.run_epoch,
                            execution.candidate.attempt_id, execution.candidate.lease_epoch,
                            execution.candidate.task_id, execution.candidate.generation_id) != (
                            attempt.run_id, attempt.run_epoch, attempt.attempt_id,
                            attempt.lease_epoch, attempt.task_id, expected_generation_id):
                    _fail("provider:composition_lineage")
            candidates.append(execution)
        elif kind == "reviewed":
            try:
                reviews.append(GenerationReview.from_dict(raw))
            except (WorkError, ValueError, TypeError) as exc:
                raise ProviderInspectionError("provider:composition_lineage") from exc
        elif kind == "nonpass":
            try:
                nonpass = GenerationNonpass.from_dict(raw)
            except (WorkError, ValueError, TypeError) as exc:
                raise ProviderInspectionError("provider:composition_lineage") from exc
            lease = item["lease"]
            if attempt is None or expected_generation_id is None:
                expected = digest_json({
                    "run_id": lease.run_id, "run_epoch": lease.run_epoch,
                    "attempt_id": lease.attempt_id, "lease_epoch": lease.epoch,
                    "task_id": lease.task_id, "intent_digest": task.intent.intent_digest,
                    "parent_base_sha": task.intent.parent_base_sha,
                })
                if nonpass.generation_id != expected:
                    _fail("provider:composition_lineage")
            elif nonpass.generation_id != expected_generation_id \
                    or (lease.run_id, lease.run_epoch, lease.attempt_id,
                        lease.epoch, lease.task_id) != (
                        attempt.run_id, attempt.run_epoch, attempt.attempt_id,
                        attempt.lease_epoch, attempt.task_id) \
                    or nonpass.reason == _EXPIRED_NONPASS_REASON \
                    and lease.task_revision != attempt.task_revision:
                _fail("provider:composition_lineage")
            nonpasses.append(nonpass)
        elif kind == "review_reserved":
            try:
                reservations.append(ReviewStepReservation.from_dict(raw))
            except (WorkError, ValueError, TypeError) as exc:
                raise ProviderInspectionError("provider:composition_lineage") from exc
        elif kind == "process":
            try:
                if set(raw) == set(ComponentObservation.__dataclass_fields__):
                    observations.append(ComponentObservation.from_dict(raw))
                else:
                    evidence.append(ComponentEvidence.from_dict(raw))
            except (WorkError, ValueError, TypeError) as exc:
                raise ProviderInspectionError("provider:composition_lineage") from exc
    if len(candidates) > 1 or len(reviews) > 1 or len(nonpasses) > 1 \
            or candidates and nonpasses or reviews and not candidates:
        _fail("provider:composition_lineage")
    execution = candidates[0] if candidates else None
    review = reviews[0] if reviews else None
    if review is not None and execution is not None and review.candidate != execution.candidate:
        _fail("provider:composition_lineage")
    return execution, review, nonpasses[0] if nonpasses else None, reservations, observations, evidence


def _combined_processes(execution: GenerationExecution | None,
                        process_evidence: list[ComponentEvidence]) -> tuple[ComponentEvidence, ...]:
    unique: dict[tuple[Any, ...], ComponentEvidence] = {}
    for item in [*(execution.processes if execution is not None else ()), *process_evidence]:
        observation = item.observation
        key = (observation.component, observation.request_id, observation.identity)
        existing = unique.get(key)
        if existing is not None and existing != item:
            _fail("provider:composition_lineage")
        unique[key] = item
    return tuple(unique[key] for key in sorted(unique, key=lambda value: (
        value[0], value[1], value[2].pid, value[2].start_identity)))


def _validate_execution_result(execution: GenerationExecution, root: Path,
                               composition: ProviderComposition) -> dict[str, Any]:
    result = find_generation_result(execution, root)
    candidate = execution.candidate
    request = "gen-" + candidate.attempt_id
    expected = root / "executor" / request / "results" / (request + ".json")
    if set(result) != _RESULT_FIELDS or result.get("format") != "nextgen.execution-result.v1" \
            or result.get("request_id") != request or result.get("status") != "candidate_ready" \
            or result.get("candidate_sha") != candidate.candidate_sha \
            or result.get("artifact_path") != candidate.artifact_path \
            or result.get("execution_result_path") != str(expected) \
            or Path(execution.result_path) != expected \
            or result.get("builder_provider_identity") != composition.builder_provider_identity \
            or result.get("builder_model_identity") != composition.primary.model:
        _fail("provider:composition_lineage")
    BudgetObservation(**result["budget"])
    return result


def _validate_review_result(review: GenerationReview, candidate, root: Path) -> PipelineResult:
    if not candidate.artifact_path.startswith(str(root) + os.sep):
        _fail("provider:composition_lineage")
    spec = review.pipeline_spec(root / "review")
    expected = root / "review" / spec.request_id / (spec.request_id + ".json")
    if Path(review.result_path) != expected:
        _fail("provider:composition_lineage")
    raw, _digest, _info = read_composition_file(root, expected.relative_to(root))
    value = _object(raw, "provider:composition_lineage")
    if raw.rstrip(b"\n") != canonical(value) \
            or hashlib.sha256(raw.rstrip(b"\n")).hexdigest() != review.result_sha256:
        _fail("provider:composition_lineage")
    artifact_path = Path(candidate.artifact_path)
    raw_artifact, _digest, _info = read_composition_file(root, artifact_path.relative_to(root))
    if hashlib.sha256(raw_artifact.rstrip(b"\n")).hexdigest() != review.artifact_sha256:
        _fail("provider:composition_lineage")
    artifact = ReviewArtifact(artifact_path)
    view = artifact.validated_read()
    if view.candidate.candidate_sha != candidate.candidate_sha \
            or view.candidate.parent_sha != candidate.parent_base_sha \
            or (view.input_sha256, view.body_sha256, view.tail_sha256) != (
                candidate.input_sha256, candidate.body_sha256, candidate.tail_sha256):
        _fail("provider:composition_lineage")
    result = PipelineResult.parse(value, artifact=artifact)
    if result.status != review.verdict or result.artifact_ref != candidate.artifact_path \
            or result.request_id != spec.request_id or result.candidate_sha != candidate.candidate_sha \
            or result.input_sha256 != candidate.input_sha256:
        _fail("provider:composition_lineage")
    if review.verdict == "accepted":
        if len(result.attempts) != 1:
            _fail("provider:composition_lineage")
        final = result.attempts[0]
        if final.technical is None or final.client is None \
                or final.technical.session_id != review.technical_session_id \
                or final.client.session_id != review.client_session_id \
                or final.technical.session_id == final.client.session_id:
            _fail("provider:composition_lineage")
    return result


def _read_provider_receipt_snapshot(
    root: Path, relative: Path, role: str,
) -> tuple[dict[str, Any], os.stat_result]:
    raw, _digest, info = read_composition_file(root, relative)
    value = _object(raw, "provider:call_receipt_mismatch")
    if raw.rstrip(b"\n") != canonical(value):
        _fail("provider:call_receipt_mismatch")
    try:
        return validate_provider_call_receipt(value, expected_role=role), info
    except (ValueError, TypeError) as exc:
        raise ProviderInspectionError("provider:call_receipt_mismatch") from exc


def _read_provider_receipt(root: Path, relative: Path, role: str) -> dict[str, Any]:
    return _read_provider_receipt_snapshot(root, relative, role)[0]


def _transport_record_projection(
    raw: bytes, receipt: dict[str, Any], attempt_ordinal: int, *,
    include_recovery_timing: bool = False,
) -> dict[str, Any]:
    if type(raw) is not bytes or len(raw) > MAX_RECORD_BYTES:
        _fail("provider:call_receipt_mismatch")
    value = _object(raw, "provider:call_receipt_mismatch")
    if raw != canonical(value):
        _fail("provider:call_receipt_mismatch")
    try:
        return _validate_persisted_record(
            value, receipt, attempt_ordinal,
            include_recovery_timing=include_recovery_timing,
        )
    except (ValueError, TypeError, OverflowError) as exc:
        raise ProviderInspectionError("provider:call_receipt_mismatch") from exc


def _failed_builder_receipt(
    nonpass: GenerationNonpass, root: Path, attempt: AttemptRecord,
    transport_records: dict[int, dict[str, Any]] | None = None,
    include_recovery_timing: bool = False,
) -> dict[str, Any] | None:
    if not nonpass.result_path:
        return None
    result = find_generation_result(nonpass, root)
    request = "gen-" + attempt.attempt_id
    expected_result = root / "executor" / request / "results" / (request + ".json")
    if set(result) != _RESULT_FIELDS or result.get("format") != "nextgen.execution-result.v1" \
            or result.get("request_id") != request \
            or result.get("status") not in {"rejected", "cancelled", "inconclusive"} \
            or result.get("candidate_sha") or result.get("artifact_path") \
            or Path(nonpass.result_path) != expected_result \
            or result.get("execution_result_path") != str(expected_result):
        _fail("provider:composition_lineage")
    BudgetObservation(**result["budget"])
    diagnostic = result.get("diagnostic_path", "")
    if not diagnostic:
        return None
    expected_evidence = root / "executor" / request / "evidence" / (request + ".json")
    if Path(diagnostic) != expected_evidence:
        # A surviving unconfirmed attempt has no cleaned immutable envelope whose
        # exact receipt role/path can be proven by this read-only observer.
        if Path(diagnostic) == root / "executor" / request:
            return None
        _fail("provider:composition_lineage")
    raw, _digest, _info = read_composition_file(root, expected_evidence.relative_to(root))
    envelope = _object(raw, "provider:call_receipt_mismatch")
    if raw.rstrip(b"\n") != canonical(envelope) \
            or set(envelope) != {"format", "request_id", "execution_state", "candidate_retained", "files"} \
            or envelope["format"] != "nextgen.failed-attempt-evidence.v1" \
            or envelope["request_id"] != request or envelope["execution_state"] != "terminated" \
            or envelope["candidate_retained"] is not False or not isinstance(envelope["files"], list) \
            or len(envelope["files"]) > _MAX_EVIDENCE_FILES:
        _fail("provider:call_receipt_mismatch")
    matches = []
    for entry in envelope["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) \
                or type(entry.get("bytes")) is not int or entry["bytes"] < 0 \
                or entry["bytes"] > 1024 * 1024:
            _fail("provider:call_receipt_mismatch")
        if set(entry) == {"path", "bytes", "omitted_reason"}:
            if not isinstance(entry["omitted_reason"], str):
                _fail("provider:call_receipt_mismatch")
            continue
        encoded_length = 4 * ((entry["bytes"] + 2) // 3)
        if set(entry) != {"path", "bytes", "sha256", "content_base64"} \
                or not isinstance(entry["content_base64"], str) \
                or len(entry["content_base64"]) != encoded_length \
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
            _fail("provider:call_receipt_mismatch")
        if entry["path"] == "runtime/provider-call-receipt.json":
            matches.append(entry)
    if not matches:
        return None
    if len(matches) != 1:
        _fail("provider:call_receipt_mismatch")

    def decode(entry: dict[str, Any], maximum: int) -> bytes:
        if entry["bytes"] > maximum:
            _fail("provider:call_receipt_mismatch")
        try:
            decoded = base64.b64decode(entry["content_base64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ProviderInspectionError("provider:call_receipt_mismatch") from exc
        if len(decoded) != entry["bytes"] \
                or hashlib.sha256(decoded).hexdigest() != entry["sha256"] \
                or base64.b64encode(decoded).decode("ascii") != entry["content_base64"]:
            _fail("provider:call_receipt_mismatch")
        return decoded

    raw_receipt = decode(matches[0], 1024 * 1024)
    receipt = _object(raw_receipt, "provider:call_receipt_mismatch")
    if raw_receipt.rstrip(b"\n") != canonical(receipt):
        _fail("provider:call_receipt_mismatch")
    try:
        receipt = validate_provider_call_receipt(receipt, expected_role="builder")
    except (ValueError, TypeError) as exc:
        raise ProviderInspectionError("provider:call_receipt_mismatch") from exc
    if transport_records is not None:
        # The live attempt has been removed. Recompute names relative to its old
        # attempt root, but decode bytes only from this sealed envelope.
        old_anchor = root / "executor" / request / request / "runtime" / "provider-call-receipt.json"
        old_attempt = old_anchor.parent.parent
        expected: dict[str, int] = {}
        for ordinal in range(1, receipt["reserved_attempts"] + 1):
            relative = _record_path(old_anchor, ordinal).relative_to(old_attempt).as_posix()
            if relative in expected:
                _fail("provider:call_receipt_mismatch")
            expected[relative] = ordinal
        found: set[int] = set()
        for entry in envelope["files"]:
            name = entry["path"]
            if not name.startswith("runtime.transport-failures/"):
                continue
            if name not in expected or set(entry) != {"path", "bytes", "sha256", "content_base64"}:
                _fail("provider:call_receipt_mismatch")
            ordinal = expected[name]
            if ordinal in found:
                _fail("provider:call_receipt_mismatch")
            transport_records[ordinal] = _transport_record_projection(
                decode(entry, MAX_RECORD_BYTES), receipt, ordinal,
                include_recovery_timing=include_recovery_timing,
            )
            found.add(ordinal)
    return receipt


def _require_expired_parent(state: dict[str, Any], attempt: AttemptRecord,
                            task: TaskRecord) -> None:
    """Require the exact durable blocked parent for a reserved expiry repair."""
    attempt_row = state.get("attempt_row")
    outbox = state.get("outbox")
    if (task.status is not TaskStatus.BLOCKED
            or task.reason != "attempt.budget_exhausted"
            or task.active_attempt_id is not None or task.lease_epoch != 0
            or task.wait_kind is not WaitKind.NONE or task.candidate_digest is not None
            or (task.run_id, task.run_epoch) != (attempt.run_id, attempt.run_epoch)
            or attempt.status is not AttemptStatus.BLOCKED
            or attempt.result_json is not None or attempt.review_json is not None
            or type(attempt_row) is not dict or attempt_row.get("pending_json") is not None
            or type(attempt_row.get("active")) is not int or attempt_row.get("active") != 0
            or outbox is not None):
        _fail("provider:composition_lineage")


def _validate_expired_candidate_ready(
    state: dict[str, Any], nonpass: GenerationNonpass, result: dict[str, Any], root: Path,
    attempt: AttemptRecord, task: TaskRecord, composition: ProviderComposition,
    process_evidence: list[ComponentEvidence],
    observations: list[ComponentObservation],
) -> None:
    """Read-only bindings for the exact expired candidate_ready cleanup snapshot.

    The sealed result is never admitted as a candidate or model health.  Only
    the exact reserved nonpass plus its canonical result, validated artifact
    snapshot, and stopped-builder receipt are checked here.
    """
    request = "gen-" + attempt.attempt_id
    expected = root / "executor" / request / "results" / (request + ".json")
    if nonpass.status != "unknown" or nonpass.reason != _EXPIRED_NONPASS_REASON \
            or nonpass.result_path != str(expected) \
            or result.get("execution_result_path") != str(expected):
        _fail("provider:composition_lineage")
    # A candidate_ready result may be read back only as the exact reserved
    # expired terminal cleanup snapshot; an early/surviving review or a
    # tampered parent binding is a lineage conflict, not pending evidence.
    _require_expired_parent(state, attempt, task)
    candidate_sha = result.get("candidate_sha")
    if not isinstance(candidate_sha, str) or re.fullmatch(r"[0-9a-f]{40}", candidate_sha) is None:
        _fail("provider:composition_lineage")
    if not isinstance(result.get("reason"), str) or not 0 < len(result["reason"]) <= 160 \
            or result.get("diagnostic_path") != "":
        _fail("provider:composition_lineage")
    budget = result.get("budget")
    if type(budget) is not dict \
            or set(budget) != set(BudgetObservation.__dataclass_fields__):
        _fail("provider:composition_lineage")
    try:
        observed_budget = BudgetObservation(**budget)
    except (TypeError, ValueError) as exc:
        raise ProviderInspectionError("provider:composition_lineage") from exc
    if any(type(getattr(observed_budget, name)) not in (int, float)
           or not math.isfinite(getattr(observed_budget, name))
           for name in ("allocated_seconds", "remaining_seconds")) \
            or any(type(getattr(observed_budget, name)) is not int
                   for name in ("allocated_cycles", "remaining_cycles",
                                "steps_reported", "remaining_steps")) \
            or type(observed_budget.stop_reason) is not str:
        _fail("provider:composition_lineage")
    if result.get("builder_provider_identity") != composition.builder_provider_identity \
            or result.get("builder_model_identity") != composition.primary.model:
        _fail("provider:composition_lineage")
    artifact_value = result.get("artifact_path")
    if not isinstance(artifact_value, str) or not artifact_value or "\x00" in artifact_value:
        _fail("provider:composition_lineage")
    artifact_path = Path(artifact_value)
    if not artifact_path.is_absolute():
        _fail("provider:composition_lineage")
    try:
        artifact_relative = artifact_path.relative_to(root)
    except ValueError as exc:
        raise ProviderInspectionError("provider:composition_lineage") from exc
    if artifact_path != root / artifact_relative:
        _fail("provider:composition_lineage")
    try:
        raw_before, _digest, _info = read_composition_file(root, artifact_relative)
        view = ReviewArtifact(artifact_path).validated_read()
        raw_after, _digest2, _info2 = read_composition_file(root, artifact_relative)
    except ProviderInspectionError:
        raise
    except (OSError, TypeError, ValueError, KeyError, WorkError, PolicyError) as exc:
        raise ProviderInspectionError("provider:composition_lineage") from exc
    if raw_before != raw_after \
            or view.candidate.request_id != request \
            or view.candidate.candidate_sha != candidate_sha \
            or view.candidate.parent_sha != task.intent.parent_base_sha:
        _fail("provider:composition_lineage")
    if len(nonpass.processes) != 1:
        _fail("provider:composition_lineage")
    builder = nonpass.processes[0]
    if type(builder) is not ComponentEvidence:
        _fail("provider:composition_lineage")
    observation, evidence = builder.observation, builder.evidence
    if observation.component != "builder" \
            or observation.request_id != request \
            or observation.correlation_id != "generation:" + attempt.attempt_id \
            or observation.generation_id != nonpass.generation_id \
            or type(observation.identity.pid) is not int or observation.identity.pid <= 1 \
            or observation.pgid != observation.identity.pid \
            or observation.argv_sha256 != evidence.argv_sha256 \
            or observation.started_wall_seconds != evidence.started_wall_seconds \
            or observation.started_monotonic != evidence.started_monotonic \
            or evidence.identity != observation.identity \
            or evidence.parent_effects != "not-applicable-detached-generation":
        _fail("provider:composition_lineage")
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in (
            observation.started_wall_seconds, observation.started_monotonic,
            evidence.ended_wall_seconds, evidence.ended_monotonic)):
        _fail("provider:composition_lineage")
    if type(evidence.exit_code) is not int or type(evidence.waiter_observed_exit) is not bool \
            or type(evidence.group_reaped) is not bool \
            or evidence.waiter_observed_exit is not True or evidence.group_reaped is not True \
            or evidence.candidate_sha != task.intent.parent_base_sha:
        _fail("provider:composition_lineage")
    registered = state.get("registered_processes")
    if type(registered) is not list:
        _fail("provider:composition_lineage")
    matching = [item for item in registered
                if type(item) is tuple and len(item) == 3
                and item[1] == "builder"
                and item[2] == "generation:" + attempt.attempt_id]
    if len(matching) != 1 or type(matching[0][0]) is not ProcessIdentity \
            or matching[0][0] != observation.identity:
        _fail("provider:composition_lineage")
    if len(process_evidence) != 1 or type(process_evidence[0]) is not ComponentEvidence \
            or process_evidence[0] != builder:
        _fail("provider:composition_lineage")
    if len(observations) != 1 or type(observations[0]) is not ComponentObservation \
            or observations[0] != observation:
        _fail("provider:composition_lineage")


def _validate_nonpass_result(
    state: dict[str, Any], nonpass: GenerationNonpass, root: Path, attempt: AttemptRecord, task: TaskRecord,
    composition: ProviderComposition, process_evidence: list[ComponentEvidence],
    observations: list[ComponentObservation],
) -> bool:
    """Validate an optional sealed nonpass result; return True only on the
    exact reserved unknown expired candidate_ready cleanup snapshot."""
    if nonpass.reason == _EXPIRED_NONPASS_REASON:
        if nonpass.status != "unknown":
            _fail("provider:composition_lineage")
        _require_expired_parent(state, attempt, task)
        if not nonpass.result_path:
            if nonpass.processes or process_evidence or observations:
                _fail("provider:composition_lineage")
            return False
        if not nonpass.processes:
            _fail("provider:composition_lineage")
    elif not nonpass.result_path:
        return False
    request = "gen-" + attempt.attempt_id
    expected = root / "executor" / request / "results" / (request + ".json")
    if nonpass.result_path != str(expected):
        _fail("provider:composition_lineage")
    try:
        raw, _digest, _info = read_composition_file(root, expected.relative_to(root))
        result = _object(raw, "provider:composition_lineage")
        if raw.rstrip(b"\n") != canonical(result) \
                or hashlib.sha256(canonical(result)).hexdigest() != nonpass.result_sha256:
            _fail("provider:composition_lineage")
        if set(result) != _RESULT_FIELDS or result.get("format") != "nextgen.execution-result.v1" \
                or result.get("request_id") != request \
                or result.get("execution_result_path") != str(expected) \
                or result.get("status") not in {
                    "candidate_ready", "rejected", "cancelled", "inconclusive"}:
            _fail("provider:composition_lineage")
        BudgetObservation(**result["budget"])
    except ProviderInspectionError:
        raise
    except (OSError, TypeError, ValueError, KeyError, WorkError, PolicyError) as exc:
        raise ProviderInspectionError("provider:composition_lineage") from exc
    status = result["status"]
    if nonpass.reason == _EXPIRED_NONPASS_REASON and status != "candidate_ready":
        _fail("provider:composition_lineage")
    if status != "candidate_ready":
        return False
    if nonpass.status != "unknown" or nonpass.reason != _EXPIRED_NONPASS_REASON:
        _fail("provider:composition_lineage")
    _validate_expired_candidate_ready(
        state, nonpass, result, root, attempt, task, composition,
        process_evidence, observations)
    return True


def _observed_failed_builder_receipt(
    observations: tuple[ComponentObservation, ...], root: Path, attempt: AttemptRecord,
    *, expected_generation_id: str | None,
    transport_records: dict[int, dict[str, Any]] | None = None,
    include_recovery_timing: bool = False,
) -> dict[str, Any] | None:
    """Bind one orphan observation to exact sealed evidence, without durable writes."""
    request = "gen-" + attempt.attempt_id
    if expected_generation_id is None or len(observations) != 1:
        return None
    observation = observations[0]
    if type(observation) is not ComponentObservation:
        _fail("provider:composition_lineage")
    if observation.component != "builder" or observation.request_id != request \
            or observation.generation_id != expected_generation_id \
            or observation.correlation_id != "generation:" + attempt.attempt_id:
        return None
    expected_result = root / "executor" / request / "results" / (request + ".json")
    raw, _digest, _info = read_composition_file(root, expected_result.relative_to(root))
    result = _object(raw, "provider:composition_lineage")
    statuses = {"rejected": "rejected", "cancelled": "cancelled", "inconclusive": "unknown"}
    if raw.rstrip(b"\n") != canonical(result) or set(result) != _RESULT_FIELDS \
            or result.get("format") != "nextgen.execution-result.v1" \
            or result.get("request_id") != request or result.get("status") not in statuses \
            or any(result.get(name) != "" for name in (
                "candidate_sha", "artifact_path", "builder_provider_identity", "builder_model_identity",
            )) or not isinstance(result.get("reason"), str) \
            or not 0 < len(result["reason"]) <= 160:
        _fail("provider:composition_lineage")
    # A local read-only reference supplies only the digest input required by the
    # existing strict gate. It is never appended as GenerationNonpass evidence.
    observed = GenerationNonpass(
        observation.generation_id, statuses[result["status"]], result["reason"],
        result_path=str(expected_result),
        result_sha256=hashlib.sha256(canonical(result)).hexdigest(),
    )
    return _failed_builder_receipt(
        observed, root, attempt, transport_records=transport_records,
        include_recovery_timing=include_recovery_timing,
    )


def _usage(root: Path, attempt: AttemptRecord | None, candidate, review,
           nonpass: GenerationNonpass | None, execution, processes,
           composition: ProviderComposition, *, include_recovery_timing: bool = False,
           observations: tuple[ComponentObservation, ...] = (),
           expected_generation_id: str | None = None,
           expired_candidate_ready: bool = False) -> tuple[
               dict[str, Any], dict[str, Any] | None, dict[str, dict[str, Any]],
           ]:
    receipts: dict[str, dict[str, Any]] = {}
    sources: dict[str, dict[str, Any]] = {}
    accepted_review: PipelineResult | None = None
    if attempt is None:
        return receipts, None, sources
    request = "gen-" + attempt.attempt_id
    builder_relative = Path("executor") / request / request / "runtime" / "provider-call-receipt.json"
    if (root / builder_relative).is_file():
        receipt, info = _read_provider_receipt_snapshot(root, builder_relative, "builder")
        receipts["builder"] = receipt
        sources["builder"] = {
            "anchor": root / builder_relative, "receipt_identity": file_identity(info), "sealed": {},
        }
    elif nonpass is not None:
        if not expired_candidate_ready:
            sealed: dict[int, dict[str, Any]] = {}
            failed = _failed_builder_receipt(
                nonpass, root, attempt, transport_records=sealed,
                include_recovery_timing=include_recovery_timing,
            )
            if failed is not None:
                receipts["builder"] = failed
                sources["builder"] = {"anchor": None, "receipt_identity": None, "sealed": sealed}
    elif execution is None and review is None and observations:
        sealed = {}
        failed = _observed_failed_builder_receipt(
            observations, root, attempt, expected_generation_id=expected_generation_id,
            transport_records=sealed, include_recovery_timing=include_recovery_timing,
        )
        if failed is not None:
            receipts["builder"] = failed
            sources["builder"] = {"anchor": None, "receipt_identity": None, "sealed": sealed}

    review_sessions: dict[str, str] = {}
    for role in ("technical", "client"):
        identifiers = {
            item.observation.request_id for item in processes
            if item.observation.component == role
        }
        if len(identifiers) > 1:
            _fail("provider:call_receipt_mismatch")
        recorded = getattr(review, role + "_session_id") if review is not None else "unobserved"
        if recorded != "unobserved":
            if identifiers and recorded not in identifiers:
                _fail("provider:call_receipt_mismatch")
            review_sessions[role] = recorded
        elif identifiers:
            # Failed historical reviews often persist ``unobserved`` in their
            # summary. The actual child IDs remain available in typed process
            # lineage; never turn that sentinel into a receipt filename.
            review_sessions[role] = next(iter(identifiers))
    review_root = Path("inputs") / (request + ".json.review.provider-calls")
    expected_names = {
        role: role + "-" + review_sessions[role] + ".json"
        for role in ("technical", "client") if role in review_sessions
    }
    directory = root / review_root
    if directory.exists():
        if not directory.is_dir() or directory.is_symlink():
            _fail("provider:call_receipt_mismatch")
        try:
            entries = sorted(directory.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            raise ProviderInspectionError("provider:call_receipt_mismatch") from exc
        if len(entries) > 32:
            _fail("provider:inspection_bounds")
        present: set[str] = set()
        for path in entries:
            if path.name.endswith(".lineage.json"):
                continue
            role = next((item for item in ROLES[1:] if expected_names.get(item) == path.name), None)
            if role is None or _RECEIPT_SUFFIX(review_sessions[role] + ".json") is None \
                    or not path.is_file():
                _fail("provider:call_receipt_mismatch")
            present.add(path.name)
        for role in ROLES[1:]:
            name = expected_names.get(role)
            if name is None or name not in present:
                continue
            relative = review_root / name
            receipt, info = _read_provider_receipt_snapshot(root, relative, role)
            receipts[role] = receipt
            sources[role] = {
                "anchor": root / relative, "receipt_identity": file_identity(info), "sealed": {},
            }
    elif review is not None:
        _fail("provider:call_receipt_mismatch")
    if review is not None and review.verdict == "accepted" and execution is not None:
        accepted_review = _validate_review_result(review, execution.candidate, root)
        spec = review.pipeline_spec(root / "review")
        try:
            admissions = read_provider_call_admissions(
                root, composition, attempt_id=attempt.attempt_id, candidate=execution.candidate,
                spec=spec,
                review_sessions={"technical": review.technical_session_id, "client": review.client_session_id},
                processes=processes,
            )
        except (ValueError, TypeError, WorkError, OSError) as exc:
            raise ProviderInspectionError("provider:call_receipt_mismatch") from exc
        if tuple(item.role for item in admissions) != ROLES:
            _fail("provider:call_receipt_mismatch")
        admissions_receipts = {item.role: item.receipt for item in admissions}
        if any(receipts.get(role) != admissions_receipts[role] for role in ROLES):
            _fail("provider:call_receipt_mismatch")
        receipts = admissions_receipts
    return receipts, accepted_review, sources


def _transport_observations(
    receipts: dict[str, Any], sources: dict[str, dict[str, Any]], *,
    include_recovery_timing: bool = False,
) -> dict[str, dict[int, dict[str, Any]]]:
    observations: dict[str, dict[int, dict[str, Any]]] = {}
    for role in ROLES:
        receipt = receipts.get(role)
        if receipt is None:
            continue
        source = sources.get(role)
        if source is None or set(source) != {"anchor", "receipt_identity", "sealed"}:
            _fail("provider:call_receipt_mismatch")
        anchor = source["anchor"]
        if anchor is None:
            observations[role] = dict(source["sealed"])
            continue
        records: dict[int, dict[str, Any]] = {}
        for ordinal in range(1, receipt["reserved_attempts"] + 1):
            try:
                raw = _read_private_transport_failure(
                    anchor, ordinal, source["receipt_identity"],
                )
            except (OSError, ValueError, TypeError, WorkError) as exc:
                raise ProviderInspectionError("provider:call_receipt_mismatch") from exc
            if raw is not None:
                if ordinal in records:
                    _fail("provider:call_receipt_mismatch")
                records[ordinal] = _transport_record_projection(
                    raw, receipt, ordinal, include_recovery_timing=include_recovery_timing,
                )
        observations[role] = records
    return observations


def _verified_candidate(state: dict[str, Any], execution, review, accepted_review,
                        receipts: dict[str, Any], outbox: OutboxDelivery | None,
                        composition: ProviderComposition, root: Path,
                        processes, reservations) -> bool:
    if execution is None or review is None or accepted_review is None or outbox is None:
        return False
    task: TaskRecord = state["task"]
    attempt: AttemptRecord | None = state["attempt"]
    candidate = execution.candidate
    if attempt is None or review.verdict != "accepted" or accepted_review.status != "accepted" \
            or task.status is not TaskStatus.REVIEWED or attempt.status is not AttemptStatus.REVIEWED \
            or task.candidate_digest != candidate.candidate_digest or outbox.kind != "candidate":
        return False
    final_verdict = None
    if attempt.review_json is not None:
        try:
            final_verdict = ReviewVerdict.from_dict(_object(attempt.review_json, "provider:composition_lineage"))
        except (ValueError, TypeError, WorkError) as exc:
            raise ProviderInspectionError("provider:composition_lineage") from exc
    expected_tail = digest_json({
        "candidate": candidate.candidate_sha, "input_sha256": candidate.input_sha256,
        "body_sha256": candidate.body_sha256, "tail_sha256": candidate.tail_sha256,
    })
    if final_verdict is not None and (
            final_verdict.status != "accepted"
            or final_verdict.reviewed_candidate_digest != candidate.candidate_digest
            or final_verdict.whole_body_sha256.removeprefix("sha256:") != candidate.input_sha256
            or final_verdict.tail_sha256 != expected_tail
            or final_verdict.reviewer_id in {"", task.intent.owner_id}):
        _fail("provider:composition_lineage")
    correlation = review.review_spec["parent_correlation_id"]
    matching_reservations = [item for item in reservations
                             if item.generation_id == candidate.generation_id
                             and item.correlation_id == correlation
                             and item.request_id == "review:" + attempt.attempt_id + ":" + correlation]
    if len(matching_reservations) != 1:
        _fail("provider:composition_lineage")
    expected_payload = {
        "task_id": task.task_id, "attempt_id": attempt.attempt_id, "status": "reviewed",
        "candidate_ref": candidate.to_dict(), "detached": True,
        "parent_effects": "not-applicable-detached-generation", "fixture": False,
        "integration": "pending-separate-integrator",
    }
    if outbox.payload != expected_payload or outbox.status not in {"pending", "sending", "sent"}:
        return False
    _validate_execution_result(execution, root, composition)
    expected = {"builder": 3 if composition.target_edit is not None else 2,
                "technical": 1, "client": 1}
    for role, count in expected.items():
        receipt = receipts.get(role)
        if receipt is None or receipt["limit"] != count \
                or any(receipt[name] != count for name in (
                    "reserved_attempts", "transport_started", "transport_completed")) \
                or receipt["transport_incomplete"] != 0 or receipt["blocked_attempts"] != 0 \
                or receipt["remaining_allocation"] != 0:
            return False
    if len(processes) != 3 or {item.observation.component for item in processes} != set(ROLES) \
            or len({item.observation.identity for item in processes}) != 3 \
            or any(not item.evidence.waiter_observed_exit or not item.evidence.group_reaped
                   or item.evidence.exit_code != 0 for item in processes):
        return False
    return True


def _candidate_pending_binding(
    state: dict[str, Any], execution: GenerationExecution, review: GenerationReview | None,
) -> bool:
    """Return True only for the exact active REVIEW_WAIT/WHOLE_BODY_REVIEW binding.

    Every other consistent unverified candidate is preserved as historical or
    non-admitted evidence; a partial/tampered binding fails closed instead of
    inventing pending review, acceptance, or model health.
    """
    task: TaskRecord = state["task"]
    attempt: AttemptRecord | None = state["attempt"]
    outbox: OutboxDelivery | None = state["outbox"]
    attempt_row = state.get("attempt_row")
    if attempt is None:
        _fail("provider:composition_lineage")
    candidate = execution.candidate
    if review is not None:
        if review.verdict == "accepted":
            _fail("provider:composition_lineage")
        if outbox is not None or task.active_attempt_id is not None or task.lease_epoch != 0 \
                or task.status not in {TaskStatus.RETRY_WAIT, TaskStatus.BLOCKED} \
                or attempt.status not in {AttemptStatus.REJECTED, AttemptStatus.BLOCKED} \
                or task.candidate_digest != candidate.candidate_digest \
                or attempt.result_json is not None or attempt.review_json is not None:
            _fail("provider:composition_lineage")
        if task.status is TaskStatus.RETRY_WAIT:
            if task.wait_kind is not WaitKind.BACKOFF or attempt.phase is not Phase.REPAIR:
                _fail("provider:composition_lineage")
        elif task.wait_kind is not WaitKind.NONE or attempt.phase is not Phase.WAITING_OWNER:
            _fail("provider:composition_lineage")
        return False
    if outbox is not None:
        _fail("provider:composition_lineage")
    if task.status is TaskStatus.REVIEW_WAIT:
        if (task.wait_kind is not WaitKind.REVIEW
                or task.active_attempt_id != attempt.attempt_id
                or task.lease_epoch != attempt.lease_epoch
                or task.candidate_digest != candidate.candidate_digest
                or attempt.status is not AttemptStatus.WHOLE_BODY_REVIEW
                or attempt.phase is not Phase.WHOLE_BODY_REVIEW
                or attempt.result_json is not None
                or (task.run_id is None) != (task.run_epoch is None)):
            _fail("provider:composition_lineage")
        if attempt.review_json is not None:
            payload = _object(attempt.review_json, "provider:composition_lineage")
            if payload.get("status") != "pending":
                _fail("provider:composition_lineage")
            try:
                transmission = ReviewTransmission.from_dict(payload)
            except (WorkError, ValueError, TypeError) as exc:
                raise ProviderInspectionError("provider:composition_lineage") from exc
            if (transmission.attempt_id, transmission.candidate_digest) != (
                    attempt.attempt_id, candidate.candidate_digest) \
                    or transmission.lease_epoch != attempt.lease_epoch:
                _fail("provider:composition_lineage")
            expected_correlation = digest_json({
                "attempt": transmission.attempt_id,
                "run": transmission.run_id,
                "epoch": transmission.lease_epoch,
                "task": task.task_id,
            })
            if transmission.correlation_id != expected_correlation:
                _fail("provider:composition_lineage")
            allowed_runs = {(attempt.run_id, attempt.run_epoch)}
            if task.run_id is not None:
                allowed_runs.add((task.run_id, task.run_epoch))
            if (transmission.run_id, transmission.run_epoch) not in allowed_runs:
                _fail("provider:composition_lineage")
        return True
    if (task.status is TaskStatus.BLOCKED and attempt.status is AttemptStatus.BLOCKED
            and task.active_attempt_id is None and task.lease_epoch == 0
            and task.candidate_digest is None and task.wait_kind is WaitKind.NONE
            and attempt.result_json is None and attempt.review_json is None
            and type(attempt_row) is dict and attempt_row.get("pending_json") is None):
        if task.reason == _EXPIRED_NONPASS_REASON:
            _fail("provider:composition_lineage")
        return False
    if (task.status is TaskStatus.RUNNING and task.active_attempt_id == attempt.attempt_id
            and task.lease_epoch == attempt.lease_epoch and task.lease_epoch > 0
            and task.wait_kind is WaitKind.NONE and task.candidate_digest is None
            and attempt.status in {AttemptStatus.PREPARED, AttemptStatus.IMPLEMENTING,
                                   AttemptStatus.VERIFYING}
            and attempt.result_json is None and attempt.review_json is None):
        return False
    _fail("provider:composition_lineage")


def _null_usage(role: str, limit: int) -> dict[str, Any]:
    return {
        "planned_limit": limit, "receipt_present": False,
        "reserved_attempts": None, "transport_started": None, "transport_completed": None,
        "transport_incomplete": None, "unknown": None, "blocked_attempts": None,
        "failure_observations": {"availability": "unavailable", "records": []},
    }


def _usage_view(
    composition: ProviderComposition, receipts: dict[str, Any],
    observations: dict[str, dict[int, dict[str, Any]]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    roles = {}
    for role in ROLES:
        view = _null_usage(role, composition.call_entitlement(role).limit)
        receipt = receipts.get(role)
        records = observations.get(role, {})
        if receipt is not None:
            if receipt["limit"] != view["planned_limit"]:
                _fail("provider:call_receipt_mismatch")
            view["receipt_present"] = True
            for name in COUNTERS:
                view[name] = receipt[name]
            view["unknown"] = receipt["transport_incomplete"]
            view["failure_observations"] = {
                "availability": "observed" if records else "not_recorded",
                "records": [{name: records[ordinal][name] for name in (
                    "attempt_ordinal", "kind", "http_status", "retry_after_seconds",
                    "usage_uncertain", "response_field_observed",
                )} for ordinal in sorted(records)],
            }
        elif records:
            _fail("provider:inspection_report")
        roles[role] = view
    total: dict[str, Any] = {"planned_limit": sum(view["planned_limit"] for view in roles.values()),
                             "receipts_present": len(receipts)}
    for name in (*COUNTERS, "unknown"):
        total[name] = sum(roles[role][name] for role in ROLES) \
            if all(roles[role][name] is not None for role in ROLES) else None
    return roles, total


def _outcome_counts(attempt, execution, review, nonpass, reservations, receipts, model_verified,
                    candidate_pending: bool = False):
    result = {role: {name: 0 for name in OUTCOMES} for role in ROLES}
    if model_verified:
        for role in ROLES:
            result[role]["accepted"] = 1
        return result
    if attempt is None:
        for role in ROLES:
            result[role]["planned"] = 1
        return result
    if execution is not None:
        # A historical failed review remains a visible builder candidate outcome;
        # an orphan candidate is only pending on the exact active review binding,
        # never merely because a sidecar record exists beside a blocked parent.
        if candidate_pending or review is not None:
            result["builder"]["candidate_pending"] = 1
        else:
            result["builder"]["unknown"] = 1
        for role in ("technical", "client"):
            if review is not None and review.verdict != "accepted" or role in receipts or reservations:
                result[role]["nonpass" if review is not None else "unknown"] = 1
            else:
                result[role]["planned"] = 1
        return result
    result["builder"]["nonpass" if nonpass is not None and nonpass.status in {"rejected", "cancelled"}
                      else "unknown"] = 1
    for role in ("technical", "client"):
        result[role]["planned"] = 1
    return result


def _failure(state, execution, review, nonpass,
             candidate_pending: bool = False) -> dict[str, Any] | None:
    """Expose only a stable code and honest kind; legacy 503/Retry-After is lost.

    The generic executor intentionally maps detailed provider exceptions to
    ``adapter_failed``/similar codes.  Re-inventing status or wait metadata from
    those records would be false evidence.  Raw reasons, exception bodies,
    provider stderr and object representations are never copied to this report.
    """
    if state["task"].status is TaskStatus.REVIEWED and review is not None and review.verdict == "accepted":
        return None
    code = ""
    if nonpass is not None:
        code = nonpass.reason
    elif review is not None and review.verdict != "accepted":
        code = review.reason
    elif state["task"].reason:
        code = state["task"].reason
    if not code and state["attempt"] is not None \
            and (execution is None or not candidate_pending):
        return {"kind": "unknown", "code": "unknown", "retry_after_s": None}
    if not code:
        return None
    bounded = code if isinstance(code, str) and code in _STABLE_FAILURE_CODES else "unknown"
    kind = "provider_call_limit" if bounded == "provider_call_limit" else "unknown"
    return {"kind": kind, "code": bounded, "retry_after_s": None}


def _validate_failure_observations(report: dict[str, Any]) -> None:
    record_fields = {
        "attempt_ordinal", "kind", "http_status", "retry_after_seconds",
        "usage_uncertain", "response_field_observed",
    }
    usage = report["usage"]
    if set(usage) != {"roles", "total"} or set(usage["roles"]) != set(ROLES):
        _fail("provider:inspection_report")
    usage_fields = {
        "planned_limit", "receipt_present", "reserved_attempts", "transport_started",
        "transport_completed", "transport_incomplete", "unknown", "blocked_attempts",
        "failure_observations",
    }
    for role in ROLES:
        view = usage["roles"][role]
        if set(view) != usage_fields or type(view["receipt_present"]) is not bool:
            _fail("provider:inspection_report")
        projection = view["failure_observations"]
        if set(projection) != {"availability", "records"} \
                or projection["availability"] not in {"observed", "not_recorded", "unavailable"} \
                or type(projection["records"]) is not list \
                or len(projection["records"]) > view["planned_limit"]:
            _fail("provider:inspection_report")
        records = projection["records"]
        expected_availability = "unavailable" if not view["receipt_present"] \
            else "observed" if records else "not_recorded"
        if projection["availability"] != expected_availability \
                or not view["receipt_present"] and records:
            _fail("provider:inspection_report")
        previous = 0
        for record in records:
            retry = record["retry_after_seconds"] if set(record) == record_fields else None
            if set(record) != record_fields \
                    or type(record["attempt_ordinal"]) is not int \
                    or not previous < record["attempt_ordinal"] <= min(
                        MAX_ATTEMPT_ORDINAL, view["reserved_attempts"],
                    ) \
                    or type(record["kind"]) is not str or record["kind"] not in _KINDS | {"unknown"} \
                    or record["http_status"] is not None and (
                        type(record["http_status"]) is not int
                        or not 100 <= record["http_status"] <= 599
                    ) \
                    or retry is not None and (
                        type(retry) is not float or not math.isfinite(retry)
                        or not 0.0 <= retry <= MAX_RETRY_AFTER_SECONDS
                    ) \
                    or type(record["usage_uncertain"]) is not bool \
                    or record["response_field_observed"] is not None \
                    and type(record["response_field_observed"]) is not bool:
                _fail("provider:inspection_report")
            previous = record["attempt_ordinal"]


def _validate_report(report: dict[str, Any]) -> dict[str, Any]:
    root_keys = {
        "format", "read_only", "state_present", "mode", "planned_limits", "task_status",
        "attempt_status", "queued", "reaped", "candidate", "outbox", "model_verified",
        "usage", "outcome_counts_by_role", "failure",
    }
    if set(report) != root_keys or report["format"] != INSPECTION_FORMAT \
            or report["read_only"] is not True or report["state_present"] is not True \
            or type(report["model_verified"]) is not bool:
        _fail("provider:inspection_report")
    encoded = canonical(report)
    if len(encoded) > 32768 or _object(encoded, "provider:inspection_report") != report:
        _fail("provider:inspection_report")
    if report["model_verified"] and (
            not report["candidate"]["accepted"] or not report["outbox"]["accepted"]
            or any(report["outcome_counts_by_role"][role]["accepted"] != 1 for role in ROLES)):
        _fail("provider:inspection_report")
    _validate_failure_observations(report)
    return report


def _boolean_object(value: object, fields: set[str]) -> bool:
    return type(value) is dict and set(value) == fields and all(
        type(value[field]) is bool for field in fields
    )


def _exhausted_budget(source: dict[str, Any]) -> bool:
    """Recognize the actual full reservation boundary plus a denial count."""
    return source["receipt_present"] \
        and source["reserved_attempts"] == source["planned_limit"] \
        and source["blocked_attempts"] > 0


def _validate_recovery_source(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Check the typed fields used by the advisory projection, without I/O."""
    if type(report.get("mode")) is not str \
            or report["mode"] not in {"offline-loopback", "live-ack-not-consumed"} \
            or type(report["queued"]) is not bool \
            or report["queued"] != (report["task_status"] == "queued") \
            or report["reaped"] is not None and type(report["reaped"]) is not bool:
        _fail("provider:recovery_source_invalid")
    statuses = {status.value for status in TaskStatus}
    attempts = {status.value for status in AttemptStatus}
    if report["task_status"] not in statuses \
            or type(report["task_status"]) is not str \
            or report["attempt_status"] is not None and (
                type(report["attempt_status"]) is not str
                or report["attempt_status"] not in attempts
            ):
        _fail("provider:recovery_source_invalid")
    candidate = report["candidate"]
    outbox = report["outbox"]
    if not _boolean_object(candidate, {"present", "accepted", "pending"}) \
            or not _boolean_object(outbox, {"present", "accepted", "pending", "unknown"}) \
            or candidate["accepted"] != (candidate["accepted"] and report["model_verified"]) \
            or outbox["accepted"] != (outbox["accepted"] and report["model_verified"]) \
            or any(candidate[name] and not candidate["present"]
                   for name in ("accepted", "pending")) \
            or any(outbox[name] and not outbox["present"]
                   for name in ("accepted", "pending", "unknown")) \
            or candidate["pending"] and (
                report["task_status"] != TaskStatus.REVIEW_WAIT.value
                or report["attempt_status"] != AttemptStatus.WHOLE_BODY_REVIEW.value) \
            or report["task_status"] == TaskStatus.REVIEW_WAIT.value \
            and candidate["present"] and not candidate["pending"] \
            or candidate["accepted"] and (
                report["task_status"] != TaskStatus.REVIEWED.value
                or report["attempt_status"] != AttemptStatus.REVIEWED.value):
        _fail("provider:recovery_source_invalid")
    limits = report["planned_limits"]
    if type(limits) is not dict \
            or set(limits) != {"seconds", "steps", "cycles", "provider_calls_by_role"} \
            or type(limits["seconds"]) not in (int, float) \
            or not math.isfinite(limits["seconds"]) or not 0 < limits["seconds"] <= 3600 \
            or any(type(limits[name]) is not int or not 1 <= limits[name] <= 100_000
                   for name in ("steps", "cycles")) \
            or type(limits["provider_calls_by_role"]) is not dict \
            or set(limits["provider_calls_by_role"]) != set(ROLES):
        _fail("provider:recovery_source_invalid")
    sources: dict[str, dict[str, Any]] = {}
    outcome_roles = report["outcome_counts_by_role"]
    if type(outcome_roles) is not dict or set(outcome_roles) != set(ROLES):
        _fail("provider:recovery_source_invalid")
    for role in ROLES:
        limit = limits["provider_calls_by_role"][role]
        view = report["usage"]["roles"][role]
        if type(limit) is not int or not 1 <= limit <= MAX_ATTEMPT_ORDINAL \
                or view["planned_limit"] != limit \
                or view["unknown"] != view["transport_incomplete"]:
            _fail("provider:recovery_source_invalid")
        for name in COUNTERS:
            value = view[name]
            if value is not None and (
                    type(value) is not int
                    or not 0 <= value <= (1_000_000 if name == "blocked_attempts" else limit)
            ) or value is None and view["receipt_present"] \
                    or value is not None and not view["receipt_present"]:
                _fail("provider:recovery_source_invalid")
        if view["receipt_present"] and (
                not 1 <= view["reserved_attempts"] <= limit
                or view["transport_started"] > view["reserved_attempts"]
                or view["transport_completed"] > view["transport_started"]
                or view["transport_incomplete"] != view["transport_started"] - view["transport_completed"]
        ):
            _fail("provider:recovery_source_invalid")
        counts = report["outcome_counts_by_role"].get(role)
        if type(counts) is not dict or set(counts) != set(OUTCOMES) \
                or any(type(counts[name]) is not int or counts[name] not in (0, 1) for name in OUTCOMES) \
                or sum(counts.values()) != 1:
            _fail("provider:recovery_source_invalid")
        outlook = dict(view)
        outlook["outcomes"] = counts
        sources[role] = outlook
    total = report["usage"]["total"]
    if type(total) is not dict or set(total) != {"planned_limit", "receipts_present", *COUNTERS, "unknown"} \
            or type(total["receipts_present"]) is not int \
            or total["receipts_present"] != sum(
                source["receipt_present"] for source in sources.values()) \
            or type(total["planned_limit"]) is not int \
            or total["planned_limit"] != sum(source["planned_limit"] for source in sources.values()):
        _fail("provider:recovery_source_invalid")
    for name in (*COUNTERS, "unknown"):
        expected = sum(source[name] for source in sources.values()) \
            if all(source[name] is not None for source in sources.values()) else None
        if total[name] != expected or total[name] is not None and type(total[name]) is not int:
            _fail("provider:recovery_source_invalid")
    failure = report["failure"]
    if failure is not None and (
            type(failure) is not dict or set(failure) != {"kind", "code", "retry_after_s"}
            or failure["kind"] not in {"unknown", "provider_call_limit"}
            or type(failure["kind"]) is not str
            or type(failure["code"]) is not str
            or failure["code"] not in _STABLE_FAILURE_CODES | {"unknown"}
            or failure["retry_after_s"] is not None
            or ((failure["kind"] == "provider_call_limit")
                != (failure["code"] == "provider_call_limit"))
    ):
        _fail("provider:recovery_source_invalid")
    if failure is not None and failure["kind"] == "provider_call_limit" and not any(
            _exhausted_budget(source) for source in sources.values()
    ):
        # A root exhaustion claim without the exact bounded counter proof is an
        # inconsistency, not an unavailable permission hint or a nominal zero.
        _fail("provider:recovery_source_invalid")
    if report["model_verified"] and (
            failure is not None or report["reaped"] is not True
            or report["task_status"] != TaskStatus.REVIEWED.value
            or report["attempt_status"] != AttemptStatus.REVIEWED.value
            or not candidate["present"] or candidate["pending"] or not outbox["present"] \
            or outbox["unknown"] or any(source["outcomes"]["accepted"] != 1 for source in sources.values())
            or any(not source["receipt_present"]
                   or any(source[name] != source["planned_limit"] for name in (
                       "reserved_attempts", "transport_started", "transport_completed",
                   )) or source["transport_incomplete"] != 0 or source["blocked_attempts"] != 0
                   for source in sources.values())
    ):
        _fail("provider:recovery_source_invalid")
    return sources


_PUBLIC_FAILURE_FIELDS = {
    "attempt_ordinal", "kind", "http_status", "retry_after_seconds",
    "usage_uncertain", "response_field_observed",
}
_RECOVERY_FAILURE_FIELDS = _PUBLIC_FAILURE_FIELDS | {
    "observed_at_unix_s", "retry_after_hint_only", "retry_eligibility",
}
_CONFIGURATION_REFS = frozenset({"access_denied", "quota_exhausted", "not_found", "http_error"})
_RETRY_HINT_STATES = frozenset({
    "available", "observation-time-unavailable", "operator-clock-unavailable",
    "retry-hint-unavailable", "deadline-out-of-bounds", "operator-clock-before-observation",
})


def _recovery_records(report: dict[str, Any], observations: object) -> dict[str, list[dict[str, Any]]]:
    """Bind optional validated timing records to the already validated public report."""
    if observations is not None and (
            type(observations) is not dict or set(observations) != set(ROLES)
    ):
        _fail("provider:recovery_observations_invalid")
    result: dict[str, list[dict[str, Any]]] = {}
    for role in ROLES:
        public = report["usage"]["roles"][role]["failure_observations"]["records"]
        # Omitting private timing observations still keeps every public
        # observation, with its timing/eligibility explicitly unavailable.
        supplied = public if observations is None else observations[role]
        if type(supplied) is not list or len(supplied) != len(public):
            _fail("provider:recovery_observations_invalid")
        records = []
        for source, enriched in zip(public, supplied):
            if observations is None:
                enriched = {
                    **source, "observed_at_unix_s": None,
                    "retry_after_hint_only": None, "retry_eligibility": "unavailable",
                }
            if type(enriched) is not dict or set(enriched) != _RECOVERY_FAILURE_FIELDS \
                    or any(enriched[name] != source[name] for name in _PUBLIC_FAILURE_FIELDS):
                _fail("provider:recovery_observations_invalid")
            observed = enriched["observed_at_unix_s"]
            hint = enriched["retry_after_hint_only"]
            eligibility = enriched["retry_eligibility"]
            if observations is not None and (
                    observed is not None and (
                        type(observed) is not int or not 0 <= observed <= MAX_OBSERVED_AT_UNIX_S
                    ) or type(hint) is not bool
                    or hint != (enriched["retry_after_seconds"] is not None)
                    or type(eligibility) is not str
                    or eligibility not in {
                        "owner_reconcile_and_new_ack_required",
                        "configuration_refusal_no_retry", "no_automatic_retry",
                    }
                    or source["usage_uncertain"] and eligibility != "owner_reconcile_and_new_ack_required"
                    or not source["usage_uncertain"] and eligibility == "owner_reconcile_and_new_ack_required"
                    or not source["usage_uncertain"] and source["kind"] in _CONFIGURATION_REFS
                    and eligibility != "configuration_refusal_no_retry"
            ):
                _fail("provider:recovery_observations_invalid")
            records.append(dict(enriched))
        result[role] = records
    return result


def _retry_hint(record: dict[str, Any], as_of_unix_s: int | None) -> dict[str, Any]:
    retry = record["retry_after_seconds"]
    observed = record["observed_at_unix_s"]
    hint_only = record["retry_after_hint_only"]
    not_before = None
    elapsed = None
    if retry is None:
        timing = "retry-hint-unavailable"
    elif observed is None:
        timing = "observation-time-unavailable"
    elif as_of_unix_s is None:
        timing = "operator-clock-unavailable"
    elif as_of_unix_s < observed:
        # A past operator epoch is unavailable data, not a negative deadline.
        timing = "operator-clock-before-observation"
    else:
        # The operator is authoritative only for this comparison. Ceiling avoids
        # making a fractional hint elapsed before its whole-second boundary.
        deadline = observed + math.ceil(retry)
        if deadline <= MAX_OBSERVED_AT_UNIX_S:
            not_before = deadline
            elapsed = as_of_unix_s >= deadline
            timing = "available"
        else:
            timing = "deadline-out-of-bounds"
    assert timing in _RETRY_HINT_STATES
    return {
        "attempt_ordinal": record["attempt_ordinal"],
        "kind": record["kind"],
        "http_status": record["http_status"],
        "usage_uncertain": record["usage_uncertain"],
        "response_field_observed": record["response_field_observed"],
        "retry_after_seconds": retry,
        "retry_after_hint_only": hint_only,
        "retry_eligibility": record["retry_eligibility"],
        "observed_at_unix_s": observed,
        "not_before_unix_s": not_before,
        "timing_status": timing,
        "elapsed": elapsed,
    }


def project_recovery_checklist(report: dict[str, Any], *, recovery_observations: object = None,
                               as_of_unix_s: object = None) -> dict[str, Any]:
    """Project an owner-only checklist; never inspect a path or obtain the time.

    ``as_of_unix_s`` is caller-supplied, untrusted-for-authorization clock input.
    It affects only retry-hint arithmetic. Neither elapsed hints nor any source
    field can admit an attempt, consume an ACK, or change the source report.
    """
    try:
        if type(as_of_unix_s) is not int and as_of_unix_s is not None \
                or as_of_unix_s is not None and not 0 <= as_of_unix_s <= MAX_OBSERVED_AT_UNIX_S:
            _fail("provider:recovery_clock_invalid")
        source_bytes = canonical(report)
        _validate_report(report)
        sources = _validate_recovery_source(report)
        observations = _recovery_records(report, recovery_observations)
        records_by_role = {
            role: [_retry_hint(record, as_of_unix_s) for record in observations[role]]
            for role in ROLES
        }
        all_records = [record for role in ROLES for record in observations[role]]
        uncertain = any(record["usage_uncertain"] for record in all_records)
        next_attempt_evidence = any(
            record["retry_eligibility"] == "owner_reconcile_and_new_ack_required"
            for record in all_records
        )
        failure = report["failure"]
        budget_limit = failure is not None and failure["kind"] == "provider_call_limit" \
            and any(_exhausted_budget(sources[role]) for role in ROLES)
        legacy_incomplete = any(
            sources[role]["receipt_present"] and sources[role]["transport_incomplete"] > 0
            for role in ROLES
        )
        specific_reissue = next_attempt_evidence or budget_limit
        # Unconfirmed legacy transport and a proven budget denial both require
        # reconciliation before any later owner decision or permission metadata.
        reconcile = uncertain or legacy_incomplete or budget_limit
        accepted = report["model_verified"] and report["candidate"]["present"] \
            and report["candidate"]["accepted"] and not report["candidate"]["pending"] \
            and report["outbox"]["present"] and report["outbox"]["accepted"] \
            and report["reaped"] is True \
            and report["task_status"] == TaskStatus.REVIEWED.value \
            and report["attempt_status"] == AttemptStatus.REVIEWED.value \
            and all(sources[role]["outcomes"]["accepted"] == 1 for role in ROLES)
        nonpass_evidence = any(sources[role]["outcomes"]["nonpass"] == 1 for role in ROLES)
        nonpass = nonpass_evidence and failure is not None \
            and failure["code"] in _DETERMINISTIC_NONPASS_CODES
        pending = report["candidate"]["pending"] or report["outbox"]["unknown"] \
            or report["task_status"] in {
                TaskStatus.QUEUED.value, TaskStatus.RUNNING.value, TaskStatus.REVIEW_WAIT.value,
                TaskStatus.RETRY_WAIT.value, TaskStatus.PAUSED.value,
            }
        if reconcile:
            decision, reason = "manual-reconcile", "validated-usage-requires-reconciliation"
        elif nonpass:
            decision, reason = "stop-integration-decision", "deterministic-nonpass"
        elif accepted:
            decision, reason = "review", "candidate-ready-for-owner-integration-review"
        elif pending and not nonpass_evidence and not any(
                sources[role]["outcomes"]["unknown"] for role in ROLES
        ):
            decision, reason = "inspection", "pending-owner-inspection"
        else:
            decision, reason = "unknown-not-ready", "incomplete-or-unavailable-evidence"
        checkpoints = []
        for ordinal, role in enumerate(ROLES):
            source = sources[role]
            outcomes = source["outcomes"]
            outcome = next(name for name in OUTCOMES if outcomes[name] == 1)
            if any(record["usage_uncertain"] for record in observations[role]) \
                    or source["receipt_present"] and source["transport_incomplete"] > 0 \
                    or budget_limit and _exhausted_budget(source):
                role_decision = "manual-reconcile"
            elif outcome == "accepted" and accepted:
                role_decision = "review"
            elif outcome == "nonpass":
                role_decision = "stop-integration-decision" if nonpass else "unknown-not-ready"
            elif outcome in {"planned", "reserved", "candidate_pending"}:
                role_decision = "inspection"
            else:
                role_decision = "unknown-not-ready"
            checkpoints.append({
                "role": role,
                "role_ordinal": ordinal,
                "outcome": outcome,
                "decision": role_decision,
                "receipt_present": source["receipt_present"],
                **{name: source[name] for name in COUNTERS},
                "failure_records": records_by_role[role],
            })
        envelope = {
            "format": RECOVERY_FORMAT,
            "read_only": True,
            "execution": "none",
            "owner_decision_required": True,
            "operator_as_of_unix_s": as_of_unix_s,
            "source_report_sha256": hashlib.sha256(source_bytes).hexdigest(),
            "report": _object(source_bytes, "provider:recovery_source_invalid"),
            "recovery_checklist": {
                "advisory": True,
                "decision": decision,
                "reason": reason,
                "manual_reconcile_required": reconcile,
                "permission": {
                    "specific_reissue_required": specific_reissue,
                    "after_reconcile": (
                        "reissue-specific-permission-required" if specific_reissue else "none"
                    ),
                    "metadata_only": True,
                    "availability": "not-evaluated",
                    "live_ack_consumed_by_inspection": False,
                },
                "checkpoints": checkpoints,
            },
        }
        encoded = canonical(envelope)
        if len(encoded) > RECOVERY_MAX_BYTES or _object(encoded) != envelope:
            _fail("provider:recovery_bounds")
        return envelope
    except ProviderInspectionError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        _fail("provider:recovery_invalid")


def inspect_provider_state(composition: ProviderComposition, binding: RootBinding,
                           state: Path, *, recovery: bool = False,
                           as_of_unix_s: int | None = None) -> dict[str, Any]:
    """Inspect exactly one existing provider lineage without mutating any input."""
    if type(composition) is not ProviderComposition or type(binding) is not RootBinding \
            or not isinstance(state, Path):
        _fail("provider:inspection_arguments")
    if type(recovery) is not bool or as_of_unix_s is not None and not recovery:
        _fail("provider:recovery_arguments")
    if recovery and (type(as_of_unix_s) is not int and as_of_unix_s is not None
                     or as_of_unix_s is not None
                     and not 0 <= as_of_unix_s <= MAX_OBSERVED_AT_UNIX_S):
        _fail("provider:recovery_clock_invalid")
    try:
        current = _read_main_state(state, composition, binding)
        inspected_attempt: AttemptRecord | None = current["attempt"]
        inspected_task: TaskRecord = current["task"]
        expected_generation_id = None if inspected_attempt is None else digest_json({
            "run_id": inspected_attempt.run_id, "run_epoch": inspected_attempt.run_epoch,
            "attempt_id": inspected_attempt.attempt_id, "lease_epoch": inspected_attempt.lease_epoch,
            "task_id": inspected_attempt.task_id, "intent_digest": inspected_task.intent.intent_digest,
            "parent_base_sha": inspected_task.intent.parent_base_sha,
        })
        records = _read_records(state, current["attempt"])
        execution, review, nonpass, reservations, observations, process_evidence = _typed_records(
            records, inspected_task, inspected_attempt, expected_generation_id)
        if inspected_task.status is TaskStatus.REVIEW_WAIT and execution is None:
            # Active review wait must bind one detached candidate record; a
            # nonpass-only or legacy sidecar beside REVIEW_WAIT is inconsistent.
            _fail("provider:composition_lineage")
        processes = _combined_processes(execution, process_evidence)
        root = state / "composition"
        expired_candidate_ready = False
        if nonpass is not None:
            expired_candidate_ready = _validate_nonpass_result(
                current, nonpass, root, inspected_attempt, inspected_task, composition,
                process_evidence, observations,
            )
        builder_observations = tuple(item for item in observations if item.component == "builder")
        receipts, accepted_review, sources = _usage(
            root, current["attempt"], execution.candidate if execution is not None else None,
            review, nonpass, execution, processes, composition,
            include_recovery_timing=recovery, observations=builder_observations,
            expected_generation_id=expected_generation_id,
            expired_candidate_ready=expired_candidate_ready,
        )
        transport_observations = _transport_observations(
            receipts, sources, include_recovery_timing=recovery,
        )
        model_verified = _verified_candidate(
            current, execution, review, accepted_review, receipts, current["outbox"],
            composition, root, processes, reservations,
        )
        if model_verified:
            admissions = read_provider_call_admissions(
                root, composition, attempt_id=current["attempt"].attempt_id,
                candidate=execution.candidate, spec=review.pipeline_spec(root / "review"),
                review_sessions={"technical": review.technical_session_id, "client": review.client_session_id},
                processes=processes,
            )
            if len(admissions) != 3:
                _fail("provider:call_receipt_mismatch")
        roles, total = _usage_view(composition, receipts, transport_observations)
        outbox = current["outbox"]
        task: TaskRecord = current["task"]
        attempt: AttemptRecord | None = current["attempt"]
        candidate_pending = False
        if execution is not None and not model_verified:
            candidate_pending = _candidate_pending_binding(current, execution, review)
        candidate_present = execution is not None
        candidate_accepted = candidate_present and model_verified
        outbox_accepted = outbox is not None and candidate_accepted and outbox.kind == "candidate" \
            and outbox.payload.get("candidate_ref") == execution.candidate.to_dict()
        all_observations = list(observations)
        known_observations = {item.observation for item in processes}
        if any(item not in known_observations for item in all_observations):
            # An observed process with no outcome is explicitly unconfirmed, not reaped.
            reaped = False
        elif not processes:
            reaped = None
        else:
            reaped = all(item.evidence.waiter_observed_exit and item.evidence.group_reaped for item in processes)
        outcomes = _outcome_counts(
            attempt, execution, review, nonpass, reservations, receipts, model_verified,
            candidate_pending,
        )
        report = {
            "format": INSPECTION_FORMAT,
            "read_only": True,
            "state_present": True,
            "mode": "offline-loopback" if composition.offline else "live-ack-not-consumed",
            "planned_limits": {
                "seconds": composition.seconds, "steps": composition.budget.steps,
                "cycles": composition.budget.cycles,
                "provider_calls_by_role": {role: composition.call_entitlement(role).limit for role in ROLES},
            },
            "task_status": task.status.value,
            "attempt_status": None if attempt is None else attempt.status.value,
            "queued": task.status is TaskStatus.QUEUED,
            "reaped": reaped,
            "candidate": {
                "present": candidate_present, "accepted": candidate_accepted,
                "pending": candidate_pending,
            },
            "outbox": {
                "present": outbox is not None, "accepted": outbox_accepted,
                "pending": outbox is not None and outbox.status in {"pending", "sending", "unknown"},
                "unknown": outbox is not None and outbox.status == "unknown",
            },
            "model_verified": model_verified,
            "usage": {"roles": roles, "total": total},
            "outcome_counts_by_role": outcomes,
            "failure": _failure(current, execution, review, nonpass, candidate_pending),
        }
        _validate_report(report)
        if not recovery:
            return report
        enriched = {
            role: [transport_observations.get(role, {})[record["attempt_ordinal"]]
                   for record in report["usage"]["roles"][role]["failure_observations"]["records"]]
            for role in ROLES
        }
        return project_recovery_checklist(
            report, recovery_observations=enriched, as_of_unix_s=as_of_unix_s,
        )
    except ProviderInspectionError:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError,
            OverflowError, PolicyError, WorkError) as exc:
        raise ProviderInspectionError("provider:inspection_invalid") from exc


__all__ = [
    "INSPECTION_FORMAT", "RECOVERY_FORMAT", "ProviderInspectionError",
    "inspect_provider_state", "project_recovery_checklist",
]
