"""Offline foreground operator commands for explicitly scoped curated memory.

The operator supplies every scope and mutation field.  This module deliberately
has no configuration discovery, source-file access, provider integration, or
automatic projection.  Only exact-target recall emits curated fact text;
evidence, raw provenance, and private paths never appear in output.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from typing import Any

from .nextgen_curated_memory import (
    MAX_DOCUMENT_BYTES,
    MAX_FACT_BYTES,
    MAX_QUOTE_BYTES,
    MAX_REVISION,
    Available,
    Conflict,
    FactBasis,
    FactDraft,
    FactProvenance,
    MemoryHead,
    MemoryUnavailable,
    MissingEmpty,
    MutationContext,
    MutationReceipt,
    PresentEmpty,
    ProjectedFact,
    RecallActive,
    RecallExpired,
    TrustedSourceEvidence,
    WriteUnknown,
    open_scope,
)

_FORMAT = "sqwidix.nextgen-curated-memory.operator.v1"
_MAX_OUTPUT_BYTES = 8192
_MAX_HEAD_TOKEN_CHARS = 192
_DECIMAL_RE = re.compile(r"[0-9]{1,19}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_CANDIDATE_RE = re.compile(r"[0-9a-f]{40}\Z")
_FACT_ID_RE = re.compile(r"fact-[0-9a-f]{64}\Z")
_TIMESTAMP_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z\Z")
_INVALID_REQUEST_REASONS = frozenset({
    "invalid_approval_ref",
    "invalid_basis",
    "invalid_context",
    "invalid_digest",
    "invalid_draft",
    "invalid_fact",
    "invalid_fact_id",
    "invalid_head",
    "invalid_mutation_id",
    "invalid_operator_context",
    "invalid_provenance",
    "invalid_quote",
    "invalid_source_ref",
    "invalid_timestamp",
    "noncanonical_unicode",
    "quote_digest_mismatch",
    "quote_not_in_evidence",
    "source_digest_mismatch",
    "source_evidence_limit",
    "source_evidence_not_utf8",
    "source_evidence_required",
    "unsafe_unicode",
    "value_too_large",
})

_EXIT_INVALID = 2
_EXIT_CONFLICT = 3
_EXIT_UNAVAILABLE = 4
_EXIT_UNKNOWN = 5
_EXIT_SERIALIZATION = 65
_EXIT_INTERNAL = 70
_EXIT_IO = 74


class _InvalidRequest(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _OutputError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's default message can contain the rejected argument values.
        raise _InvalidRequest("invalid_arguments")


def _common(command: argparse.ArgumentParser) -> None:
    command.add_argument("--root", required=True)
    command.add_argument("--workspace", required=True)
    command.add_argument("--user", required=True)
    command.add_argument("--profile", required=True)


def _mutation_context(command: argparse.ArgumentParser) -> None:
    command.add_argument("--approval-ref", required=True)
    command.add_argument("--mutation-id", required=True)
    command.add_argument("--operator-ref", required=True)
    command.add_argument("--projection-ref", required=True)
    command.add_argument(
        "--head-token",
        help="exact earlier head token; omit for the newly loaded head",
    )


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="sqwidix.nextgen_curated_memory_cli",
        description="Explicit offline curated-memory operator commands",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status")
    _common(status)
    put = commands.add_parser("put")
    _common(put)
    put.add_argument("--text", required=True)
    put.add_argument("--quote", required=True)
    put.add_argument("--candidate-sha", required=True)
    put.add_argument("--input-sha256", required=True)
    put.add_argument("--expires-at")
    _mutation_context(put)
    forget = commands.add_parser("forget")
    _common(forget)
    forget.add_argument("--fact-id", required=True)
    _mutation_context(forget)
    recall = commands.add_parser("recall")
    _common(recall)
    recall.add_argument("--fact-id", required=True)
    recall.add_argument("--as-of", required=True)
    recall.add_argument("--head-token")
    return parser


def _result_status(value: Any, expected: str) -> str:
    status = value.status
    if type(status) is not str or status != expected:
        raise _OutputError("unsafe_result_status")
    return expected


def _safe_reason(value: Any) -> str:
    if not isinstance(value, str):
        return "untyped_error"
    reason = re.sub(r"[^a-z0-9_.:-]+", ".", value.lower()).strip(".")[:96]
    return reason or "untyped_error"


def _safe_digest(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise _OutputError("unsafe_result_digest")
    return value


def _encode_head(head: MemoryHead) -> str:
    if not isinstance(head, MemoryHead) or type(head.revision) is not int:
        raise _OutputError("unsafe_result_head")
    if head.revision == 0:
        if head.raw_sha256 is not None or head.identity is not None:
            raise _OutputError("unsafe_result_head")
        return "h1:0"
    if not 1 <= head.revision <= MAX_REVISION or head.identity is None:
        raise _OutputError("unsafe_result_head")
    if len(head.identity) != 3 or any(type(item) is not int or item < 0 for item in head.identity):
        raise _OutputError("unsafe_result_head")
    digest = _safe_digest(head.raw_sha256)
    device, inode, ctime_ns = head.identity
    token = f"h1:{head.revision}:{digest}:{device}:{inode}:{ctime_ns}"
    if len(token) > _MAX_HEAD_TOKEN_CHARS:
        raise _OutputError("unsafe_result_head")
    return token


def _head_number(value: str) -> int:
    if _DECIMAL_RE.fullmatch(value) is None:
        raise _InvalidRequest("invalid_head_token")
    return int(value)


def _decode_head(token: str) -> MemoryHead:
    if not isinstance(token, str) or len(token) > _MAX_HEAD_TOKEN_CHARS:
        raise _InvalidRequest("invalid_head_token")
    if token == "h1:0":
        return MemoryHead(0, None, None)
    parts = token.split(":")
    if len(parts) != 6 or parts[0] != "h1" or _SHA256_RE.fullmatch(parts[2]) is None:
        raise _InvalidRequest("invalid_head_token")
    revision = _head_number(parts[1])
    identity = tuple(_head_number(part) for part in parts[3:])
    if not 1 <= revision <= MAX_REVISION:
        raise _InvalidRequest("invalid_head_token")
    return MemoryHead(revision, parts[2], identity)


def _state_summary(loaded: MissingEmpty | PresentEmpty | Available) -> dict[str, Any]:
    if isinstance(loaded, MissingEmpty):
        status = _result_status(loaded, "missing_empty")
    elif isinstance(loaded, PresentEmpty):
        status = _result_status(loaded, "present_empty")
    elif isinstance(loaded, Available):
        status = _result_status(loaded, "available")
    else:
        raise _OutputError("unsafe_result_state")
    return {
        "active_fact_count": len(loaded.facts),
        "active_fact_ids": [fact.fact_id for fact in loaded.facts],
        "head_token": _encode_head(loaded.head),
        "raw_sha256": _safe_digest(loaded.head.raw_sha256),
        "record_count": len(loaded.records),
        "revision": loaded.head.revision,
        "status": status,
        "tombstone_count": sum(record.tombstone is not None for record in loaded.records),
    }


def _unavailable_summary(
    failure: MemoryUnavailable,
    *,
    mutation: bool,
    input_validated: bool = False,
) -> tuple[dict[str, Any], int]:
    if not isinstance(failure, MemoryUnavailable):
        raise _OutputError("unsafe_result_failure")
    status = _result_status(failure, "memory_unavailable")
    reason = _safe_reason(failure.reason)
    invalid_input = mutation or (input_validated and failure.raw_sha256 is None)
    invalid = invalid_input and reason in _INVALID_REQUEST_REASONS
    summary: dict[str, Any] = {
        "head_token": None if failure.head is None else _encode_head(failure.head),
        "raw_sha256": _safe_digest(failure.raw_sha256),
        "reason": reason,
        "revision": None if failure.head is None else failure.head.revision,
        "status": "invalid_request" if invalid else status,
    }
    if invalid:
        summary["kernel_status"] = status
    if failure.error_type is not None:
        summary["error_type"] = _safe_reason(failure.error_type)
    return summary, _EXIT_INVALID if invalid else _EXIT_UNAVAILABLE


def _observation(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, MemoryUnavailable):
        summary, _code = _unavailable_summary(value, mutation=False)
        return summary
    return _state_summary(value)


def _receipt_summary(receipt: MutationReceipt) -> dict[str, Any]:
    return {
        "base_sha256": _safe_digest(receipt.base_sha256),
        "fact_id": receipt.fact_id,
        "mutation_id": receipt.mutation_id,
        "operation": receipt.operation,
        "receipt_id": receipt.receipt_id,
        "request_sha256": _safe_digest(receipt.request_sha256),
        "result_sha256": _safe_digest(receipt.result_sha256),
        "revision": receipt.revision,
    }


def _argument_utf8(value: str, *, reason: str, limit: int) -> bytes:
    try:
        encoded = value.encode("utf-8")
    except UnicodeError as exc:
        raise _InvalidRequest(reason) from exc
    if not encoded:
        raise _InvalidRequest(reason)
    if len(encoded) > limit:
        raise _InvalidRequest("value_too_large")
    return encoded


def _read_evidence(stream: Any) -> bytes:
    source = stream.read(MAX_DOCUMENT_BYTES + 1)
    if not isinstance(source, bytes):
        raise _InvalidRequest("binary_stdin_required")
    if not source:
        raise _InvalidRequest("source_evidence_required")
    if len(source) > MAX_DOCUMENT_BYTES:
        raise _InvalidRequest("source_evidence_limit")
    try:
        source.decode("utf-8")
    except UnicodeError as exc:
        raise _InvalidRequest("source_evidence_not_utf8") from exc
    return source


def _require_empty_stdin(stream: Any) -> None:
    trailing = stream.read1(1)
    if not isinstance(trailing, bytes):
        raise _InvalidRequest("binary_stdin_required")
    if trailing:
        raise _InvalidRequest("unexpected_stdin")


def _open(arguments: argparse.Namespace):
    return open_scope(
        arguments.root,
        arguments.workspace,
        arguments.user,
        arguments.profile,
    )


def _context(arguments: argparse.Namespace) -> MutationContext:
    return MutationContext(
        arguments.operator_ref,
        arguments.projection_ref,
        False,
    )


def _safe_timestamp(value: Any) -> str:
    if type(value) is not str or _TIMESTAMP_RE.fullmatch(value) is None:
        raise _OutputError("unsafe_result_timestamp")
    return value


def _safe_fact_id(value: Any) -> str:
    if type(value) is not str or _FACT_ID_RE.fullmatch(value) is None:
        raise _OutputError("unsafe_result_fact_id")
    return value


def _safe_revision(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= MAX_REVISION:
        raise _OutputError("unsafe_result_revision")
    return value


def _safe_fact_text(value: Any) -> str:
    if type(value) is not str or not value:
        raise _OutputError("unsafe_result_fact_text")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError as exc:
        raise _OutputError("unsafe_result_fact_text") from exc
    if len(encoded) > MAX_FACT_BYTES:
        raise _OutputError("unsafe_result_fact_text")
    return value


def _recall_summary(result: RecallActive | RecallExpired) -> dict[str, Any]:
    raw_sha256 = _safe_digest(result.head.raw_sha256)
    scope_sha256 = _safe_digest(result.scope_sha256)
    if raw_sha256 is None or scope_sha256 is None:
        raise _OutputError("unsafe_recall_binding")
    common: dict[str, Any] = {
        "as_of": _safe_timestamp(result.as_of),
        "command": "recall",
        "disposition": "advisory",
        "format": _FORMAT,
        "head_token": _encode_head(result.head),
        "mode": "read_only",
        "owner_action_required": True,
        "raw_sha256": raw_sha256,
        "revision": result.head.revision,
        "scope_sha256": scope_sha256,
    }
    if isinstance(result, RecallActive):
        _result_status(result, "recall_active")
        fact = result.fact
        if not isinstance(fact, ProjectedFact) or not isinstance(fact.basis, FactBasis):
            raise _OutputError("unsafe_result_fact")
        if type(fact.basis.candidate_sha) is not str \
                or _CANDIDATE_RE.fullmatch(fact.basis.candidate_sha) is None:
            raise _OutputError("unsafe_result_basis")
        created_revision = _safe_revision(fact.created_revision)
        updated_revision = _safe_revision(fact.updated_revision)
        expires_at = None if result.expires_at is None else _safe_timestamp(result.expires_at)
        common.update({
            "created_revision": created_revision,
            "expires_at": expires_at,
            "fact": {
                "basis": {
                    "candidate_sha": fact.basis.candidate_sha,
                    "input_sha256": _safe_digest(fact.basis.input_sha256),
                },
                "text": _safe_fact_text(fact.text),
            },
            "fact_id": _safe_fact_id(fact.fact_id),
            "status": "recall_active",
            "updated_revision": updated_revision,
        })
    elif isinstance(result, RecallExpired):
        _result_status(result, "recall_expired")
        created_revision = _safe_revision(result.created_revision)
        updated_revision = _safe_revision(result.updated_revision)
        common.update({
            "created_revision": created_revision,
            "expires_at": _safe_timestamp(result.expires_at),
            "fact_id": _safe_fact_id(result.fact_id),
            "status": "recall_expired",
            "updated_revision": updated_revision,
        })
    else:
        raise _OutputError("unsafe_recall_result")
    if common["updated_revision"] < common["created_revision"] \
            or common["updated_revision"] > result.head.revision:
        raise _OutputError("unsafe_result_revision")
    return common


def _recall_outcome(result: Any) -> tuple[dict[str, Any], int]:
    if isinstance(result, MemoryUnavailable):
        summary, code = _unavailable_summary(result, mutation=False, input_validated=True)
        return {
            "command": "recall",
            "disposition": "advisory",
            "format": _FORMAT,
            "mode": "read_only",
            "owner_action_required": True,
            **summary,
        }, code
    if not isinstance(result, (RecallActive, RecallExpired)):
        raise _OutputError("unsafe_recall_result")
    return _recall_summary(result), 0


def _mutation_outcome(
    command: str,
    result: Any,
    loaded: MissingEmpty | PresentEmpty | Available,
    base_head: MemoryHead,
) -> tuple[dict[str, Any], int]:
    common: dict[str, Any] = {
        "command": command,
        "format": _FORMAT,
        "posted_to_provider": False,
    }
    if isinstance(result, MutationReceipt):
        status = _result_status(result, "acknowledged")
        replay = (
            result.revision == loaded.head.revision
            and result.result_sha256 == loaded.head.raw_sha256
        )
        return {
            **common,
            "base_head_token": _encode_head(base_head),
            "disposition": "replay" if replay else "written",
            "receipt": _receipt_summary(result),
            "status": status,
        }, 0
    if isinstance(result, Conflict):
        status = _result_status(result, "conflict")
        return {
            **common,
            "current": _observation(result.current),
            "mutation_id": result.mutation_id,
            "reason": _safe_reason(result.reason),
            "request_sha256": _safe_digest(result.request_sha256),
            "status": status,
        }, _EXIT_CONFLICT
    if isinstance(result, WriteUnknown):
        status = _result_status(result, "write_unknown")
        return {
            **common,
            "acknowledged": False,
            "error_type": None if result.error_type is None else _safe_reason(result.error_type),
            "mutation_id": result.mutation_id,
            "observation": _observation(result.observation),
            "reason": _safe_reason(result.reason),
            "request_sha256": _safe_digest(result.request_sha256),
            "retry_performed": False,
            "status": status,
        }, _EXIT_UNKNOWN
    if isinstance(result, MemoryUnavailable):
        summary, code = _unavailable_summary(result, mutation=True)
        return {**common, **summary}, code
    raise _OutputError("unsafe_mutation_result")


def _dispatch(arguments: argparse.Namespace, stream: Any) -> tuple[dict[str, Any], int]:
    command = arguments.command
    if command == "status":
        _require_empty_stdin(stream)
        loaded = _open(arguments).load()
        if isinstance(loaded, MemoryUnavailable):
            summary, code = _unavailable_summary(loaded, mutation=False)
            return {"command": command, "format": _FORMAT, **summary}, code
        if not isinstance(loaded, (MissingEmpty, PresentEmpty, Available)):
            raise _OutputError("unsafe_load_result")
        return {"command": command, "format": _FORMAT, **_state_summary(loaded)}, 0

    if command == "recall":
        _require_empty_stdin(stream)
        selected_head = None if arguments.head_token is None else _decode_head(arguments.head_token)
        result = _open(arguments).recall(
            arguments.fact_id,
            as_of=arguments.as_of,
            head=selected_head,
        )
        return _recall_outcome(result)

    if command == "put":
        source = _read_evidence(stream)
        _argument_utf8(arguments.text, reason="invalid_fact", limit=MAX_FACT_BYTES)
        quote_bytes = _argument_utf8(arguments.quote, reason="invalid_quote", limit=MAX_QUOTE_BYTES)
        if quote_bytes not in source:
            raise _InvalidRequest("quote_not_in_evidence")
    elif command == "forget":
        _require_empty_stdin(stream)
        source = None
    else:
        raise _InvalidRequest("invalid_command")

    base_head = None if arguments.head_token is None else _decode_head(arguments.head_token)
    handle = _open(arguments)
    loaded = handle.load()
    if isinstance(loaded, MemoryUnavailable):
        summary, code = _unavailable_summary(loaded, mutation=False)
        return {
            "command": command,
            "format": _FORMAT,
            "posted_to_provider": False,
            **summary,
        }, code
    if not isinstance(loaded, (MissingEmpty, PresentEmpty, Available)):
        raise _OutputError("unsafe_load_result")
    selected_head = loaded.head if base_head is None else base_head
    if command == "put":
        assert source is not None
        draft = FactDraft(
            arguments.text,
            FactBasis(arguments.candidate_sha, arguments.input_sha256),
            FactProvenance(
                "operator_input",
                "stdin",
                arguments.quote,
                hashlib.sha256(source).hexdigest(),
                hashlib.sha256(quote_bytes).hexdigest(),
            ),
            expires_at=arguments.expires_at,
        )
        result = handle.put_fact(
            selected_head,
            draft,
            evidence=TrustedSourceEvidence(source),
            approval_ref=arguments.approval_ref,
            mutation_id=arguments.mutation_id,
            context=_context(arguments),
        )
    else:
        result = handle.forget(
            selected_head,
            arguments.fact_id,
            approval_ref=arguments.approval_ref,
            mutation_id=arguments.mutation_id,
            context=_context(arguments),
        )
    return _mutation_outcome(command, result, loaded, selected_head)


def _emit(stream: Any, payload: dict[str, Any]) -> None:
    try:
        rendered = json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ) + "\n"
        encoded = rendered.encode("ascii")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise _OutputError("serialization_failed") from exc
    if len(encoded) > _MAX_OUTPUT_BYTES:
        raise _OutputError("output_bound_exceeded")
    stream.write(rendered)
    stream.flush()


def _fallback(stream: Any, status: str, reason: str, code: int) -> int:
    payload = {
        "command": "unknown",
        "format": _FORMAT,
        "reason": reason,
        "status": status,
    }
    try:
        _emit(stream, payload)
    except Exception:
        # A failed output stream cannot receive an error report.  Keep interrupt
        # and interpreter-exit behavior natural and never print a stack trace.
        pass
    return code


def main(
    argv: list[str] | None = None,
    *,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
) -> int:
    input_stream = sys.stdin.buffer if stdin is None else stdin
    output_stream = sys.stdout if stdout is None else stdout
    error_stream = sys.stderr if stderr is None else stderr
    try:
        arguments = _parser().parse_args(sys.argv[1:] if argv is None else argv)
        payload, code = _dispatch(arguments, input_stream)
        _emit(output_stream, payload)
        return code
    except _InvalidRequest as exc:
        return _fallback(error_stream, "invalid_request", _safe_reason(exc.reason), _EXIT_INVALID)
    except _OutputError:
        return _fallback(error_stream, "serialization_error", "output_serialization_failed", _EXIT_SERIALIZATION)
    except OSError:
        return _fallback(error_stream, "io_error", "local_io_failed", _EXIT_IO)
    except Exception:
        return _fallback(error_stream, "internal_error", "unexpected_error", _EXIT_INTERNAL)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main"]
