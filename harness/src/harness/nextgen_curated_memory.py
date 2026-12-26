"""Operator-invoked, scoped curated memory with strict raw-document CAS.

This module is a callable storage kernel, not an entry point.  The caller that
opens a scope is trusted to authenticate its operator, validate candidate/input
history, and read the exact source bytes supplied as evidence.  Hashes,
``approval_ref`` values, and operator labels are provenance only: none is an
approval, signature verification, owner proof, or tool/provider authority.

There is deliberately no path discovery, source-file opening, model/provider
call, automatic learning, migration, cleanup, or global/profile fallback.  A
missing document is empty only in a valid private root and only while this
handle has not previously observed a head.  Every stored document is read
bounded, decoded strictly, semantically validated, and required to replay to
the identical canonical UTF-8 bytes.  Invalid raw bytes are never rewritten.

Fact display text must already be Unicode NFC; it is never silently
normalized.  Exact quotes, paths, identifiers, and hashes use their original
UTF-8 strings (and evidence uses original bytes), so canonically different
ordinary Unicode spellings remain distinct where exactness matters.  NUL,
control, and bidi-control characters are rejected.
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import hashlib
import json
import os
import re
import stat
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, ClassVar, Literal

from .atomic_write import (
    ConflictError,
    WriteReceipt,
    assert_disk_space,
    file_identity,
)
from .port import ToolError
from .tools import untrusted

SCHEMA = "sqwidix-nextgen-curated-memory"
SCHEMA_VERSION = 1
MAX_DOCUMENT_BYTES = 1_048_576
MAX_RECORDS = 64
MAX_FACT_BYTES = 4_096
MAX_QUOTE_BYTES = 4_096
MAX_SOURCE_REF_BYTES = 1_024
MAX_SCOPE_ID_BYTES = 128
MAX_CONTEXT_ID_BYTES = 256
MAX_EVIDENCE_BYTES = 1_048_576
MAX_REVISION = (1 << 63) - 1
_LOCK_NAME = ".curated-memory.lock"
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_WORKSPACE_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CANDIDATE_RE = re.compile(r"[0-9a-f]{40}\Z")
_FACT_ID_RE = re.compile(r"fact-[0-9a-f]{64}\Z")
_TIMESTAMP_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z\Z")
_BIDI_CONTROLS = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2066\u2067\u2068\u2069"
)
_MUTATION_TAG = "sqwidix-nextgen-curated-memory-mutation-v1"
_SCOPE_TAG = "sqwidix-nextgen-curated-memory-scope-v1"
_FACT_TAG = "sqwidix-nextgen-curated-memory-fact-v1"

FileIdentity = tuple[int, int, int]


class _Reject(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _canonical_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bounded_string(
    value: Any,
    limit: int,
    reason: str,
    *,
    display: bool = False,
    outer_whitespace: bool = False,
) -> str:
    if type(value) is not str or not value:
        raise _Reject(reason)
    if outer_whitespace and (value != value.strip() or not value.strip()):
        raise _Reject(reason)
    if display and unicodedata.normalize("NFC", value) != value:
        raise _Reject("noncanonical_unicode")
    for char in value:
        if char == "\x00" or char in _BIDI_CONTROLS or unicodedata.category(char) == "Cc":
            raise _Reject("unsafe_unicode")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError as exc:
        raise _Reject("unsafe_unicode") from exc
    if len(encoded) > limit:
        raise _Reject("value_too_large")
    return value


def _hash_string(value: Any, *, workspace: bool = False) -> str:
    matched = _WORKSPACE_RE.fullmatch(value) if workspace and isinstance(value, str) else None
    if workspace:
        if matched is None:
            raise _Reject("invalid_workspace_identity")
        return value
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise _Reject("invalid_digest")
    return value


def _revision(value: Any, *, allow_zero: bool = False) -> int:
    minimum = 0 if allow_zero else 1
    if type(value) is not int or not minimum <= value <= MAX_REVISION:
        raise _Reject("invalid_revision")
    return value


def _exact_keys(value: Any, keys: set[str], reason: str = "invalid_structure") -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise _Reject(reason)
    return value


def _validate_timestamp(value: Any) -> str:
    if not isinstance(value, str) or _TIMESTAMP_RE.fullmatch(value) is None:
        raise _Reject("invalid_timestamp")
    try:
        _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except (ValueError, OverflowError) as exc:
        raise _Reject("invalid_timestamp") from exc
    return value


def _scope_dict(workspace_id: str, user_id: str, profile_id: str) -> dict[str, str]:
    return {
        "workspace_id": _hash_string(workspace_id, workspace=True),
        "user_id": _bounded_string(user_id, MAX_SCOPE_ID_BYTES, "invalid_scope"),
        "profile_id": _bounded_string(profile_id, MAX_SCOPE_ID_BYTES, "invalid_scope"),
    }


def _scope_digest(scope: dict[str, str]) -> str:
    tagged = {"tag": _SCOPE_TAG, "scope": scope}
    return _sha256(_canonical_bytes(tagged))


def _scope_filename(scope: dict[str, str]) -> str:
    return f"scope-{_scope_digest(scope)}.json"


def _source_ref(kind: str, value: Any) -> str:
    ref = _bounded_string(value, MAX_SOURCE_REF_BYTES, "invalid_source_ref")
    if kind == "workspace_file":
        if ref.startswith("/") or "\\" in ref:
            raise _Reject("invalid_source_ref")
        parts = PurePosixPath(ref).parts
        if not parts or any(part in ("", ".", "..") for part in parts):
            raise _Reject("invalid_source_ref")
        if ref.endswith("/") or "//" in ref:
            raise _Reject("invalid_source_ref")
    return ref


@dataclass(frozen=True)
class MemoryHead:
    """An exact raw-byte and opened-file identity observed by ``load``."""

    revision: int
    raw_sha256: str | None
    identity: FileIdentity | None

    @property
    def base_sha256(self) -> str | None:
        return self.raw_sha256


@dataclass(frozen=True)
class FactBasis:
    """Trusted-caller identities; schema validation is not Git verification."""

    candidate_sha: str
    input_sha256: str


@dataclass(frozen=True)
class FactProvenance:
    source_kind: Literal["workspace_file", "operator_input"]
    source_ref: str
    quote: str
    source_sha256: str
    quote_sha256: str


@dataclass(frozen=True)
class FactDraft:
    text: str
    basis: FactBasis
    provenance: FactProvenance
    # Optional owner-supplied metadata; excluded from legacy fact identity.
    expires_at: str | None = None


@dataclass(frozen=True)
class TrustedSourceEvidence:
    """Exact source/admitted-input bytes read and attested by the trusted caller.

    This kernel checks the supplied digest and exact raw quote inclusion.  It
    does not open ``source_ref`` or claim that these bytes came from Git, a live
    workspace, a provider, or a conversation.
    """

    content: bytes


@dataclass(frozen=True)
class MutationContext:
    """Opaque trusted-caller context included in replay identity, not authority."""

    operator_ref: str
    projection_ref: str
    posted_to_provider: bool


@dataclass(frozen=True)
class Tombstone:
    at: str
    revision: int
    approval_ref: str
    kind: str = "operator_forget"


@dataclass(frozen=True)
class FactRecord:
    fact_id: str
    text: str
    basis: FactBasis
    provenance: FactProvenance
    approval_ref: str
    created_at: str
    created_revision: int
    updated_at: str
    updated_revision: int
    tombstone: Tombstone | None
    expires_at: str | None = None


@dataclass(frozen=True)
class ProjectedFact:
    fact_id: str
    text: str
    basis: FactBasis
    provenance: FactProvenance
    created_revision: int
    updated_revision: int


@dataclass(frozen=True)
class RecallActive:
    """One exact, unexpired fact at an operator-selected observation time."""

    scope_sha256: str
    head: MemoryHead
    as_of: str
    fact: ProjectedFact
    expires_at: str | None
    status: ClassVar[str] = "recall_active"


@dataclass(frozen=True)
class RecallExpired:
    """An expired view with no fact text, provenance, or mutation authority."""

    scope_sha256: str
    head: MemoryHead
    as_of: str
    fact_id: str
    created_revision: int
    updated_revision: int
    expires_at: str
    status: ClassVar[str] = "recall_expired"


@dataclass(frozen=True)
class MissingEmpty:
    revision: int = 0
    raw_sha256: None = None
    identity: None = None
    records: tuple[FactRecord, ...] = ()
    facts: tuple[ProjectedFact, ...] = ()
    status: ClassVar[str] = "missing_empty"

    @property
    def head(self) -> MemoryHead:
        return MemoryHead(0, None, None)


@dataclass(frozen=True)
class PresentEmpty:
    head: MemoryHead
    records: tuple[FactRecord, ...]
    facts: tuple[ProjectedFact, ...] = ()
    status: ClassVar[str] = "present_empty"

    @property
    def revision(self) -> int:
        return self.head.revision

    @property
    def raw_sha256(self) -> str:
        return self.head.raw_sha256  # type: ignore[return-value]


@dataclass(frozen=True)
class Available:
    head: MemoryHead
    records: tuple[FactRecord, ...]
    facts: tuple[ProjectedFact, ...]
    status: ClassVar[str] = "available"

    @property
    def revision(self) -> int:
        return self.head.revision

    @property
    def raw_sha256(self) -> str:
        return self.head.raw_sha256  # type: ignore[return-value]


@dataclass(frozen=True)
class MemoryUnavailable:
    """A non-success with no usable memory state and no rejected content."""

    reason: str
    raw_sha256: str | None = None
    head: MemoryHead | None = None
    error_type: str | None = None
    status: ClassVar[str] = "memory_unavailable"


@dataclass(frozen=True)
class MutationReceipt:
    """Terminal durable acknowledgement; exact replay returns an equal value."""

    receipt_id: str
    mutation_id: str
    request_sha256: str
    operation: str
    fact_id: str
    revision: int
    base_sha256: str | None
    result_sha256: str
    status: ClassVar[str] = "acknowledged"


@dataclass(frozen=True)
class Conflict:
    reason: str
    mutation_id: str
    request_sha256: str
    current: MissingEmpty | PresentEmpty | Available | MemoryUnavailable | None = None
    status: ClassVar[str] = "conflict"


@dataclass(frozen=True)
class WriteUnknown:
    """Publication outcome remains unknown even if ``observation`` sees new bytes.

    The observation is one inspection, not a durable success acknowledgement.
    No write was retried.  Reload before an explicit exact replay.
    """

    mutation_id: str
    request_sha256: str
    reason: str
    observation: MissingEmpty | PresentEmpty | Available | MemoryUnavailable | None
    error_type: str | None = None
    status: ClassVar[str] = "write_unknown"


@dataclass(frozen=True)
class UntrustedProjection:
    head: MemoryHead
    facts: tuple[ProjectedFact, ...]
    text: str
    posted_to_provider: bool
    status: ClassVar[str] = "untrusted_projection"


LoadResult = MissingEmpty | PresentEmpty | Available | MemoryUnavailable
RecallResult = RecallActive | RecallExpired | MemoryUnavailable
MutationResult = MutationReceipt | Conflict | MemoryUnavailable | WriteUnknown


@dataclass(frozen=True)
class _Document:
    scope: dict[str, str]
    revision: int
    records: tuple[FactRecord, ...]
    last_receipt: dict[str, Any]


@dataclass(frozen=True)
class _ReadState:
    head: MemoryHead | None
    document: _Document | None
    raw: bytes | None
    failure: MemoryUnavailable | None = None

    @property
    def missing(self) -> bool:
        return self.head is not None and self.head.raw_sha256 is None and self.failure is None


@dataclass(frozen=True)
class _PutRequest:
    draft: FactDraft
    evidence_sha256: str
    approval_ref: str
    mutation_id: str
    context: MutationContext
    request_sha256: str


def _validate_basis(value: Any) -> FactBasis:
    if not isinstance(value, FactBasis):
        raise _Reject("invalid_basis")
    if not isinstance(value.candidate_sha, str) or _CANDIDATE_RE.fullmatch(value.candidate_sha) is None:
        raise _Reject("invalid_basis")
    _hash_string(value.input_sha256)
    return value


def _validate_provenance(value: Any) -> FactProvenance:
    if not isinstance(value, FactProvenance) or value.source_kind not in ("workspace_file", "operator_input"):
        raise _Reject("invalid_provenance")
    _source_ref(value.source_kind, value.source_ref)
    _bounded_string(value.quote, MAX_QUOTE_BYTES, "invalid_quote")
    _hash_string(value.source_sha256)
    _hash_string(value.quote_sha256)
    if _sha256(value.quote.encode("utf-8")) != value.quote_sha256:
        raise _Reject("quote_digest_mismatch")
    return value


def _validate_draft(value: Any, evidence: Any) -> tuple[FactDraft, str]:
    if not isinstance(value, FactDraft):
        raise _Reject("invalid_draft")
    _bounded_string(value.text, MAX_FACT_BYTES, "invalid_fact", display=True, outer_whitespace=True)
    _validate_basis(value.basis)
    _validate_provenance(value.provenance)
    if value.expires_at is not None:
        _validate_timestamp(value.expires_at)
    if not isinstance(evidence, TrustedSourceEvidence) or type(evidence.content) is not bytes:
        raise _Reject("source_evidence_required")
    if not 1 <= len(evidence.content) <= MAX_EVIDENCE_BYTES:
        raise _Reject("source_evidence_limit")
    try:
        evidence.content.decode("utf-8")
    except UnicodeError as exc:
        raise _Reject("source_evidence_not_utf8") from exc
    evidence_sha = _sha256(evidence.content)
    if evidence_sha != value.provenance.source_sha256:
        raise _Reject("source_digest_mismatch")
    if value.provenance.quote.encode("utf-8") not in evidence.content:
        raise _Reject("quote_not_in_evidence")
    return value, evidence_sha


def _validate_context(value: Any) -> MutationContext:
    if not isinstance(value, MutationContext):
        raise _Reject("invalid_operator_context")
    _bounded_string(value.operator_ref, MAX_CONTEXT_ID_BYTES, "invalid_operator_context")
    _bounded_string(value.projection_ref, MAX_CONTEXT_ID_BYTES, "invalid_operator_context")
    if type(value.posted_to_provider) is not bool:
        raise _Reject("invalid_operator_context")
    return value


def _validate_approval(value: Any) -> str:
    return _bounded_string(value, MAX_CONTEXT_ID_BYTES, "invalid_approval_ref")


def _validate_mutation_id(value: Any) -> str:
    return _bounded_string(value, MAX_CONTEXT_ID_BYTES, "invalid_mutation_id")


def _context_dict(context: MutationContext) -> dict[str, Any]:
    return {
        "operator_ref": context.operator_ref,
        "posted_to_provider": context.posted_to_provider,
        "projection_ref": context.projection_ref,
    }


def _basis_dict(basis: FactBasis) -> dict[str, str]:
    return {"candidate_sha": basis.candidate_sha, "input_sha256": basis.input_sha256}


def _provenance_dict(provenance: FactProvenance) -> dict[str, str]:
    return {
        "quote": provenance.quote,
        "quote_sha256": provenance.quote_sha256,
        "source_kind": provenance.source_kind,
        "source_ref": provenance.source_ref,
        "source_sha256": provenance.source_sha256,
    }


def _draft_dict(draft: FactDraft) -> dict[str, Any]:
    return {
        "basis": _basis_dict(draft.basis),
        "provenance": _provenance_dict(draft.provenance),
        "text": draft.text,
    }


def _head_dict(head: MemoryHead) -> dict[str, Any]:
    identity = None
    if head.identity is not None:
        identity = {"ctime_ns": head.identity[2], "device": head.identity[0], "inode": head.identity[1]}
    return {"identity": identity, "raw_sha256": head.raw_sha256, "revision": head.revision}


def _validate_head(value: Any) -> MemoryHead:
    if not isinstance(value, MemoryHead):
        raise _Reject("invalid_head")
    _revision(value.revision, allow_zero=True)
    if value.revision == 0:
        if value.raw_sha256 is not None or value.identity is not None:
            raise _Reject("invalid_head")
        return value
    _hash_string(value.raw_sha256)
    if (
        type(value.identity) is not tuple
        or len(value.identity) != 3
        or any(type(item) is not int or item < 0 for item in value.identity)
    ):
        raise _Reject("invalid_head")
    return value


def _validate_fact_id(value: Any) -> str:
    if not isinstance(value, str) or _FACT_ID_RE.fullmatch(value) is None:
        raise _Reject("invalid_fact_id")
    return value


def _fact_id(scope: dict[str, str], draft: FactDraft) -> str:
    tagged = {"draft": _draft_dict(draft), "scope": scope, "tag": _FACT_TAG}
    return "fact-" + _sha256(_canonical_bytes(tagged))


def _request_sha(
    operation: str,
    scope: dict[str, str],
    head: MemoryHead,
    approval_ref: str,
    mutation_id: str,
    context: MutationContext,
    payload: dict[str, Any],
) -> str:
    tagged = {
        "approval_ref": approval_ref,
        "context": _context_dict(context),
        "head": _head_dict(head),
        "mutation_id": mutation_id,
        "operation": operation,
        "payload": payload,
        "scope": scope,
        "tag": _MUTATION_TAG,
    }
    return _sha256(_canonical_bytes(tagged))


def _record_dict(record: FactRecord) -> dict[str, Any]:
    tombstone = record.tombstone
    value = {
        "approval_ref": record.approval_ref,
        "basis": _basis_dict(record.basis),
        "created_at": record.created_at,
        "created_revision": record.created_revision,
        "fact_id": record.fact_id,
        "provenance": _provenance_dict(record.provenance),
        "text": record.text,
        "tombstone": None if tombstone is None else {
            "approval_ref": tombstone.approval_ref,
            "at": tombstone.at,
            "kind": tombstone.kind,
            "revision": tombstone.revision,
        },
        "updated_at": record.updated_at,
        "updated_revision": record.updated_revision,
    }
    # Absence, not null, is the canonical non-expiring representation.
    if record.expires_at is not None:
        value["expires_at"] = record.expires_at
    return value


def _document_dict(document: _Document) -> dict[str, Any]:
    return {
        "facts": [_record_dict(record) for record in document.records],
        "last_receipt": document.last_receipt,
        "revision": document.revision,
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "scope": document.scope,
    }


def _serialize_document(document: _Document) -> bytes:
    raw = _canonical_bytes(_document_dict(document))
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise _Reject("document_too_large")
    return raw


def _parse_record(value: Any, scope: dict[str, str], document_revision: int) -> FactRecord:
    required = {
        "fact_id", "text", "basis", "provenance", "approval_ref", "created_at",
        "created_revision", "updated_at", "updated_revision", "tombstone",
    }
    if type(value) is not dict or set(value) not in (required, required | {"expires_at"}):
        raise _Reject("invalid_structure")
    _exact_keys(value["basis"], {"candidate_sha", "input_sha256"})
    basis = _validate_basis(FactBasis(**value["basis"]))
    _exact_keys(value["provenance"], {"source_kind", "source_ref", "quote", "source_sha256", "quote_sha256"})
    provenance = _validate_provenance(FactProvenance(**value["provenance"]))
    expires_at = _validate_timestamp(value["expires_at"]) if "expires_at" in value else None
    draft = FactDraft(value["text"], basis, provenance, expires_at)
    _bounded_string(value["text"], MAX_FACT_BYTES, "invalid_fact", display=True, outer_whitespace=True)
    fact_id = _validate_fact_id(value["fact_id"])
    if fact_id != _fact_id(scope, draft):
        raise _Reject("fact_identity_mismatch")
    approval_ref = _validate_approval(value["approval_ref"])
    created_at = _validate_timestamp(value["created_at"])
    updated_at = _validate_timestamp(value["updated_at"])
    created_revision = _revision(value["created_revision"])
    updated_revision = _revision(value["updated_revision"])
    if (
        created_revision > updated_revision
        or updated_revision > document_revision
        or updated_at < created_at
    ):
        raise _Reject("invalid_record_history")
    tombstone_value = value["tombstone"]
    tombstone = None
    if tombstone_value is not None:
        _exact_keys(tombstone_value, {"at", "revision", "approval_ref", "kind"})
        if tombstone_value["kind"] != "operator_forget":
            raise _Reject("invalid_tombstone")
        tombstone = Tombstone(
            at=_validate_timestamp(tombstone_value["at"]),
            revision=_revision(tombstone_value["revision"]),
            approval_ref=_validate_approval(tombstone_value["approval_ref"]),
        )
        if (
            tombstone.revision != updated_revision
            or tombstone.revision < created_revision
            or tombstone.at < updated_at
        ):
            raise _Reject("invalid_tombstone")
    elif created_revision != updated_revision:
        raise _Reject("invalid_record_history")
    return FactRecord(
        fact_id=fact_id,
        text=value["text"],
        basis=basis,
        provenance=provenance,
        approval_ref=approval_ref,
        created_at=created_at,
        created_revision=created_revision,
        updated_at=updated_at,
        updated_revision=updated_revision,
        tombstone=tombstone,
        expires_at=expires_at,
    )


def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _Reject("duplicate_json_key")
        result[key] = value
    return result


def _reject_json_number(_: str) -> None:
    raise _Reject("nonintegral_json_number")


def _decode_document(raw: bytes, expected_scope: dict[str, str]) -> _Document:
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise _Reject("invalid_utf8") from exc
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs_no_duplicates,
            parse_float=_reject_json_number,
            parse_constant=_reject_json_number,
        )
    except _Reject:
        raise
    except (ValueError, TypeError) as exc:
        raise _Reject("invalid_json") from exc
    _exact_keys(value, {"schema", "schema_version", "scope", "revision", "facts", "last_receipt"})
    if value["schema"] != SCHEMA or type(value["schema_version"]) is not int \
            or value["schema_version"] != SCHEMA_VERSION:
        raise _Reject("unsupported_schema")
    _exact_keys(value["scope"], {"workspace_id", "user_id", "profile_id"})
    scope = _scope_dict(value["scope"]["workspace_id"], value["scope"]["user_id"], value["scope"]["profile_id"])
    if scope != expected_scope:
        raise _Reject("wrong_scope")
    revision = _revision(value["revision"])
    if type(value["facts"]) is not list or len(value["facts"]) > MAX_RECORDS:
        raise _Reject("record_count_invalid")
    records = tuple(_parse_record(record, scope, revision) for record in value["facts"])
    if [record.fact_id for record in records] != sorted(record.fact_id for record in records):
        raise _Reject("noncanonical_record_order")
    if len({record.fact_id for record in records}) != len(records):
        raise _Reject("duplicate_fact_id")
    if records and max(record.updated_revision for record in records) != revision:
        raise _Reject("revision_history_mismatch")
    receipt = _exact_keys(value["last_receipt"], {"mutation_id", "request_sha256", "revision"})
    _validate_mutation_id(receipt["mutation_id"])
    _hash_string(receipt["request_sha256"])
    if _revision(receipt["revision"]) != revision:
        raise _Reject("receipt_revision_mismatch")
    document = _Document(scope=scope, revision=revision, records=records, last_receipt=dict(receipt))
    if _serialize_document(document) != raw:
        raise _Reject("noncanonical_document")
    return document


def _projected(record: FactRecord) -> ProjectedFact:
    return ProjectedFact(
        fact_id=record.fact_id,
        text=record.text,
        basis=record.basis,
        provenance=record.provenance,
        created_revision=record.created_revision,
        updated_revision=record.updated_revision,
    )


def _public_state(state: _ReadState) -> LoadResult:
    if state.failure is not None:
        return state.failure
    assert state.head is not None
    if state.document is None:
        return MissingEmpty()
    active = tuple(_projected(record) for record in state.document.records if record.tombstone is None)
    if not active:
        return PresentEmpty(state.head, state.document.records)
    return Available(state.head, state.document.records, active)


def _same_head(left: MemoryHead, right: MemoryHead) -> bool:
    return left == right


def _dir_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _read_flags() -> int:
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


def _write_flags() -> int:
    return os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC


def _check_scoped_name(name: str) -> None:
    if type(name) is not str or not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise ToolError("curated_memory:invalid_scoped_filename")


def _check_scoped_regular(info: os.stat_result, root_device: int) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise ToolError("curated_memory:document_not_regular")
    if info.st_dev != root_device:
        raise ToolError("curated_memory:document_device_changed")
    if info.st_nlink != 1:
        raise ToolError("curated_memory:document_hardlink")


def _check_scoped_permissions(info: os.stat_result) -> None:
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise _Reject("unsafe_document_permissions")


def _read_root_fd_bytes(root_fd: int, name: str, *, max_bytes: int) -> tuple[bytes, str, os.stat_result]:
    """Read one curated document strictly relative to an already pinned root FD.

    The accepted ``safe_open_read_bytes`` primitive starts from a pathname and
    therefore cannot preserve this handle's descriptor across a root rename.
    This local descriptor-relative equivalent retains its no-follow, identity,
    regular-file, same-device, single-link, and bounded-one-extra-byte rules.
    The caller owns ``root_fd``; only the opened document descriptor is closed.
    """
    _check_scoped_name(name)
    root_info = os.fstat(root_fd)
    if not stat.S_ISDIR(root_info.st_mode):
        raise ToolError("curated_memory:pinned_root_not_directory")
    file_fd = -1
    try:
        before = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        _check_scoped_regular(before, root_info.st_dev)
        _check_scoped_permissions(before)
        if before.st_size > max_bytes:
            raise ToolError("curated_memory:document_too_large")
        file_fd = os.open(name, _read_flags() | os.O_NONBLOCK, dir_fd=root_fd)
        opened = os.fstat(file_fd)
        _check_scoped_regular(opened, root_info.st_dev)
        _check_scoped_permissions(opened)
        if file_identity(before) != file_identity(opened):
            raise ToolError("curated_memory:document_changed_while_opening")
        buf = bytearray()
        while len(buf) <= max_bytes:
            chunk = os.read(file_fd, min(65536, max_bytes + 1 - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ToolError("curated_memory:document_too_large")
        latest = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        _check_scoped_regular(latest, root_info.st_dev)
        _check_scoped_permissions(latest)
        if file_identity(opened) != file_identity(latest):
            raise ConflictError("curated_memory:document_changed_while_reading")
        raw = bytes(buf)
        return raw, _sha256(raw), opened
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def _write_all_root_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write")
        written += count


def _scoped_temp_name(target_name: str) -> str:
    prefix = target_name[:180] if len(target_name) > 180 else target_name
    return f".{prefix}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"


def _atomic_write_root_fd(
    root_fd: int,
    name: str,
    data: bytes,
    *,
    expected_base_sha256: str | None,
    expect_missing: bool,
    expected_identity: FileIdentity | None,
) -> WriteReceipt:
    """Atomically create/replace ``name`` beneath one pinned private root FD.

    ``atomic_write_bytes(workspace=...)`` cannot accept a caller-owned root
    descriptor, so it can publish into a replacement pathname after validation.
    All preimage, temporary-file, link/replace, fsync, and cleanup operations
    below therefore use this already admitted descriptor.  The temporary file
    is exclusive, fully written, fsynced, exactly 0600, and published with
    no-overwrite link for creation or identity-fenced replace for CAS.  The
    caller retains and closes ``root_fd``; this helper owns only its duplicate
    and temporary/document descriptors.  Cleanup is best effort.
    """
    _check_scoped_name(name)
    parent_fd = os.dup(root_fd)
    tmp_fd = -1
    tmp_created = False
    tmp_name = _scoped_temp_name(name)
    try:
        root_info = os.fstat(parent_fd)
        if not stat.S_ISDIR(root_info.st_mode):
            raise ToolError("curated_memory:pinned_root_not_directory")
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            preimage = None
            existing_base_sha = None
            opened = None
        else:
            try:
                preimage, existing_base_sha, opened = _read_root_fd_bytes(
                    parent_fd, name, max_bytes=MAX_DOCUMENT_BYTES,
                )
            except _Reject as exc:
                raise ToolError("curated_memory:unsafe_write_preimage") from exc

        created = opened is None
        if expect_missing and not created:
            raise ConflictError("curated_memory:first_create_target_exists")
        if not created:
            assert opened is not None
            if expected_base_sha256 is None or expected_identity is None:
                raise ToolError("curated_memory:replacement_cas_required")
            if existing_base_sha != expected_base_sha256 or file_identity(opened) != expected_identity:
                raise ConflictError("curated_memory:preimage_changed_before_write")
        elif not expect_missing:
            raise ConflictError("curated_memory:preimage_vanished_before_write")

        assert_disk_space(parent_fd, len(data), inodes=1)
        tmp_fd = os.open(tmp_name, _write_flags(), 0o600, dir_fd=parent_fd)
        tmp_created = True
        _write_all_root_fd(tmp_fd, data)
        os.fchmod(tmp_fd, 0o600)
        os.fsync(tmp_fd)
        os.close(tmp_fd)
        tmp_fd = -1

        if created:
            try:
                os.link(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise ConflictError("curated_memory:first_create_target_exists") from exc
            os.unlink(tmp_name, dir_fd=parent_fd)
        else:
            try:
                latest = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError as exc:
                raise ConflictError("curated_memory:preimage_vanished_before_replace") from exc
            _check_scoped_regular(latest, root_info.st_dev)
            _check_scoped_permissions(latest)
            assert opened is not None
            if file_identity(opened) != file_identity(latest):
                raise ConflictError("curated_memory:preimage_changed_before_replace")
            os.replace(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        tmp_created = False
        os.fsync(parent_fd)
        return WriteReceipt(
            path=Path(name),
            created=created,
            base_sha256=existing_base_sha,
            result_sha256=_sha256(data),
            mode=0o600,
        )
    except _Reject as exc:
        raise ToolError("curated_memory:unsafe_write_preimage") from exc
    except (ToolError, ConflictError):
        raise
    except OSError as exc:
        raise ToolError(f"curated_memory:scoped_write_failed:{type(exc).__name__}") from exc
    finally:
        if tmp_fd >= 0:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
        if tmp_created:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
        os.close(parent_fd)


class ScopedHandle:
    """A fresh-read handle bound to one explicit workspace/user/profile scope."""

    def __init__(
        self,
        pinned_root: Path | str,
        workspace_id: str,
        user_id: str,
        profile_id: str,
        *,
        clock: Callable[[], _dt.datetime] | None = None,
    ) -> None:
        self._local_lock = threading.RLock()
        self._observed_head: MemoryHead | None = None
        self._root_identity: tuple[int, int] | None = None
        self._clock = clock
        self._configuration_error: str | None = None
        self._root = Path("")
        self._scope: dict[str, str] = {}
        self._filename = ""
        try:
            raw = os.fspath(pinned_root)
            if not isinstance(raw, str):
                raise _Reject("unsafe_private_root")
            root = Path(raw)
            if not root.is_absolute() or ".." in root.parts or os.path.abspath(raw) != raw:
                raise _Reject("unsafe_private_root")
            self._root = root
            self._scope = _scope_dict(workspace_id, user_id, profile_id)
            self._filename = _scope_filename(self._scope)
            fd = self._open_private_root()
            try:
                info = os.fstat(fd)
                self._root_identity = (info.st_dev, info.st_ino)
            finally:
                os.close(fd)
        except (OSError, TypeError, ValueError, _Reject) as exc:
            self._configuration_error = exc.reason if isinstance(exc, _Reject) else "invalid_configuration"

    def load(self) -> LoadResult:
        with self._local_lock:
            if self._configuration_error is not None:
                return MemoryUnavailable(self._configuration_error)
            fd = -1
            try:
                fd = self._open_private_root()
                state = self._read_scope(fd)
                return _public_state(state)
            except (_Reject, OSError, ToolError) as exc:
                return self._failure_from(exc)
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    get = load

    def recall(
        self,
        fact_id: str,
        *,
        as_of: str,
        head: MemoryHead | None = None,
    ) -> RecallResult:
        """Observe one exact fact without writes, inference, or a clock fallback.

        Expiry changes only this view.  Missing, forgotten, mismatched, and
        corrupt states fail closed; an expired result deliberately omits text.
        """
        with self._local_lock:
            try:
                if self._configuration_error is not None:
                    raise _Reject(self._configuration_error)
                checked_fact_id = _validate_fact_id(fact_id)
                checked_as_of = _validate_timestamp(as_of)
                checked_head = None if head is None else _validate_head(head)
                loaded = self.load()
                if isinstance(loaded, MemoryUnavailable):
                    return loaded
                if not isinstance(loaded, (MissingEmpty, PresentEmpty, Available)):
                    raise _Reject("invalid_load_result")
                if checked_head is not None and not _same_head(checked_head, loaded.head):
                    return MemoryUnavailable(
                        "head_mismatch", loaded.head.raw_sha256, loaded.head,
                    )
                found = [record for record in loaded.records if record.fact_id == checked_fact_id]
                if not found:
                    return MemoryUnavailable(
                        "fact_not_found", loaded.head.raw_sha256, loaded.head,
                    )
                record = found[0]
                if record.tombstone is not None:
                    return MemoryUnavailable(
                        "fact_forgotten", loaded.head.raw_sha256, loaded.head,
                    )
                scope_sha256 = _scope_digest(self._scope)
                if record.expires_at is not None and record.expires_at <= checked_as_of:
                    return RecallExpired(
                        scope_sha256,
                        loaded.head,
                        checked_as_of,
                        record.fact_id,
                        record.created_revision,
                        record.updated_revision,
                        record.expires_at,
                    )
                return RecallActive(
                    scope_sha256, loaded.head, checked_as_of, _projected(record), record.expires_at,
                )
            except (_Reject, ValueError, TypeError, UnicodeError, OverflowError) as exc:
                return self._failure_from(exc)

    def put_fact(
        self,
        head: MemoryHead,
        draft: FactDraft,
        *,
        evidence: TrustedSourceEvidence,
        approval_ref: str,
        mutation_id: str,
        context: MutationContext,
    ) -> MutationResult:
        with self._local_lock:
            try:
                if self._configuration_error is not None:
                    raise _Reject(self._configuration_error)
                _validate_head(head)
                checked_draft, evidence_sha = _validate_draft(draft, evidence)
                approval = _validate_approval(approval_ref)
                mutation = _validate_mutation_id(mutation_id)
                checked_context = _validate_context(context)
                payload = {"draft": _draft_dict(checked_draft)}
                if checked_draft.expires_at is not None:
                    # Legacy no-expiry request hashes remain byte-identical.
                    payload["expires_at"] = checked_draft.expires_at
                request = _PutRequest(
                    checked_draft,
                    evidence_sha,
                    approval,
                    mutation,
                    checked_context,
                    _request_sha(
                        "put_fact", self._scope, head, approval, mutation, checked_context, payload,
                    ),
                )
            except (_Reject, UnicodeError, ValueError, TypeError) as exc:
                return self._failure_from(exc)
            return self._mutate(head, request, operation="put_fact", fact_id=None)

    def forget(
        self,
        head: MemoryHead,
        fact_id: str,
        *,
        approval_ref: str,
        mutation_id: str,
        context: MutationContext,
    ) -> MutationResult:
        with self._local_lock:
            try:
                if self._configuration_error is not None:
                    raise _Reject(self._configuration_error)
                _validate_head(head)
                checked_fact_id = _validate_fact_id(fact_id)
                approval = _validate_approval(approval_ref)
                mutation = _validate_mutation_id(mutation_id)
                checked_context = _validate_context(context)
                request_sha = _request_sha(
                    "forget", self._scope, head, approval, mutation, checked_context,
                    {"fact_id": checked_fact_id},
                )
            except (_Reject, UnicodeError, ValueError, TypeError) as exc:
                return self._failure_from(exc)
            return self._mutate(
                head,
                (checked_fact_id, approval, mutation, checked_context, request_sha),
                operation="forget",
                fact_id=checked_fact_id,
            )

    def project_untrusted(
        self,
        head: MemoryHead,
        *,
        posted_to_provider: bool,
    ) -> UntrustedProjection | Conflict | MemoryUnavailable:
        """Project only active facts into an escaped untrusted-content wrapper.

        ``posted_to_provider`` is copied from the trusted caller, never inferred
        from fact/quote wording.  Approval/operator fields are not projected.
        """
        with self._local_lock:
            try:
                _validate_head(head)
                if type(posted_to_provider) is not bool:
                    raise _Reject("invalid_projection_context")
                loaded = self.load()
                if isinstance(loaded, MemoryUnavailable):
                    return loaded
                if not _same_head(head, loaded.head):
                    return Conflict("stale_head", "", "", loaded)
                projection_body = json.dumps(
                    [
                        {
                            "basis": _basis_dict(fact.basis),
                            "created_revision": fact.created_revision,
                            "fact_id": fact.fact_id,
                            "provenance": _provenance_dict(fact.provenance),
                            "text": fact.text,
                            "updated_revision": fact.updated_revision,
                        }
                        for fact in loaded.facts
                    ],
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                text = untrusted("nextgen-curated-memory", projection_body) if loaded.facts else ""
                return UntrustedProjection(loaded.head, loaded.facts, text, posted_to_provider)
            except (_Reject, ValueError, TypeError, UnicodeError) as exc:
                return self._failure_from(exc)

    def _mutate(self, head: MemoryHead, request: Any, *, operation: str, fact_id: str | None) -> MutationResult:
        with self._admission() as locked:
            if isinstance(locked, MemoryUnavailable):
                return locked
            current = self._read_scope(locked)
            public = _public_state(current)
            if current.failure is not None:
                return current.failure
            assert current.head is not None
            request_sha, mutation_id = self._request_parts(request, operation)
            document = current.document
            if document is not None and document.last_receipt["mutation_id"] == mutation_id:
                if document.last_receipt["request_sha256"] == request_sha:
                    actual_fact_id = fact_id or _fact_id(self._scope, request.draft)
                    return MutationReceipt(
                        "receipt-" + request_sha,
                        mutation_id,
                        request_sha,
                        operation,
                        actual_fact_id,
                        document.revision,
                        head.raw_sha256,
                        current.head.raw_sha256,  # type: ignore[arg-type]
                    )
                return Conflict("mutation_id_reused", mutation_id, request_sha, public)
            if not _same_head(head, current.head):
                return Conflict("stale_head", mutation_id, request_sha, public)
            try:
                if operation == "put_fact":
                    candidate = self._put_document(head, current, request)
                    target_fact_id = _fact_id(self._scope, request.draft)
                else:
                    candidate = self._put_forget(current, request)
                    target_fact_id = request[0]
                raw = _serialize_document(candidate)
            except (_Reject, ValueError, TypeError, UnicodeError) as exc:
                failure = self._failure_from(exc)
                return MemoryUnavailable(
                    failure.reason,
                    current.head.raw_sha256,
                    current.head,
                    failure.error_type,
                )
            expected_sha = current.head.raw_sha256
            expected_identity = current.head.identity
            try:
                receipt = _atomic_write_root_fd(
                    locked,
                    self._filename,
                    raw,
                    expected_base_sha256=expected_sha,
                    expect_missing=current.missing,
                    expected_identity=expected_identity,
                )
                if receipt.result_sha256 != _sha256(raw) or receipt.base_sha256 != expected_sha:
                    raise ToolError("curated_memory:inconsistent_write_receipt")
            except ConflictError as exc:
                observed = self._read_scope(locked)
                observed_public = _public_state(observed)
                return Conflict(
                    "cas_conflict", mutation_id, request_sha, observed_public,
                )
            except (OSError, ToolError) as exc:
                # Exactly one inspection and zero atomic-write retries.  Even if
                # the new bytes are visible, this invocation remains unknown.
                observed = self._read_scope(locked)
                observed_public = _public_state(observed)
                if (
                    observed.failure is None
                    and observed.head is not None
                    and observed.raw == current.raw
                    and observed.head == current.head
                ):
                    return MemoryUnavailable(
                        "write_failed_before_publication",
                        current.head.raw_sha256,
                        current.head,
                        type(exc).__name__,
                    )
                return WriteUnknown(
                    mutation_id,
                    request_sha,
                    "publication_outcome_unknown",
                    observed_public,
                    type(exc).__name__,
                )
            except (ValueError, TypeError) as exc:
                observed = _public_state(self._read_scope(locked))
                return WriteUnknown(
                    mutation_id,
                    request_sha,
                    "publication_outcome_unknown",
                    observed,
                    type(exc).__name__,
                )
            confirmed = self._read_scope(locked)
            if (
                confirmed.failure is not None
                or confirmed.raw != raw
                or confirmed.document != candidate
                or confirmed.head is None
            ):
                return WriteUnknown(
                    mutation_id,
                    request_sha,
                    "post_write_verification_failed",
                    _public_state(confirmed),
                    None,
                )
            return MutationReceipt(
                "receipt-" + request_sha,
                mutation_id,
                request_sha,
                operation,
                target_fact_id,
                candidate.revision,
                head.raw_sha256,
                _sha256(raw),
            )

    def _put_document(self, head: MemoryHead, current: _ReadState, request: _PutRequest) -> _Document:
        assert current.head is not None
        records = () if current.document is None else current.document.records
        if len(records) >= MAX_RECORDS:
            raise _Reject("capacity_exhausted")
        new_revision = _revision(current.head.revision + 1)
        target_fact_id = _fact_id(self._scope, request.draft)
        if any(record.fact_id == target_fact_id for record in records):
            raise _Reject("fact_already_exists")
        now = self._now()
        record = FactRecord(
            fact_id=target_fact_id,
            text=request.draft.text,
            basis=request.draft.basis,
            provenance=request.draft.provenance,
            approval_ref=request.approval_ref,
            created_at=now,
            created_revision=new_revision,
            updated_at=now,
            updated_revision=new_revision,
            tombstone=None,
            expires_at=request.draft.expires_at,
        )
        return _Document(
            self._scope,
            new_revision,
            tuple(sorted((*records, record), key=lambda item: item.fact_id)),
            {
                "mutation_id": request.mutation_id,
                "request_sha256": request.request_sha256,
                "revision": new_revision,
            },
        )

    def _put_forget(self, current: _ReadState, request: Any) -> _Document:
        assert current.head is not None
        fact_id, approval_ref, mutation_id, _context, request_sha = request
        records = () if current.document is None else current.document.records
        found = [record for record in records if record.fact_id == fact_id]
        if not found:
            raise _Reject("fact_not_found")
        if found[0].tombstone is not None:
            raise _Reject("fact_already_forgotten")
        new_revision = _revision(current.head.revision + 1)
        now = self._now()
        updated = []
        for record in records:
            if record.fact_id != fact_id:
                updated.append(record)
                continue
            updated.append(FactRecord(
                fact_id=record.fact_id,
                text=record.text,
                basis=record.basis,
                provenance=record.provenance,
                approval_ref=record.approval_ref,
                created_at=record.created_at,
                created_revision=record.created_revision,
                updated_at=now,
                updated_revision=new_revision,
                tombstone=Tombstone(now, new_revision, approval_ref),
                expires_at=record.expires_at,
            ))
        return _Document(
            self._scope,
            new_revision,
            tuple(updated),
            {"mutation_id": mutation_id, "request_sha256": request_sha, "revision": new_revision},
        )

    @staticmethod
    def _request_parts(request: Any, operation: str) -> tuple[str, str]:
        if operation == "put_fact":
            return request.request_sha256, request.mutation_id
        return request[4], request[2]

    def _now(self) -> str:
        value = self._clock() if self._clock is not None else _dt.datetime.now(_dt.timezone.utc)
        if not isinstance(value, _dt.datetime) or value.tzinfo is None:
            raise _Reject("invalid_clock")
        utc = value.astimezone(_dt.timezone.utc)
        return _validate_timestamp(utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")

    @contextmanager
    def _admission(self):
        if self._configuration_error is not None:
            yield MemoryUnavailable(self._configuration_error)
            return
        root_fd = -1
        lock_fd = -1
        admission_error: MemoryUnavailable | None = None
        try:
            root_fd = self._open_private_root()
            root_device = os.fstat(root_fd).st_dev
            lock_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            lock_fd = os.open(_LOCK_NAME, lock_flags, 0o600, dir_fd=root_fd)
            lock_stat = os.fstat(lock_fd)
            named_lock = os.stat(_LOCK_NAME, dir_fd=root_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(lock_stat.st_mode)
                or lock_stat.st_uid != os.getuid()
                or lock_stat.st_nlink != 1
                or lock_stat.st_dev != root_device
                or stat.S_IMODE(lock_stat.st_mode) != 0o600
                or not os.path.samestat(lock_stat, named_lock)
            ):
                raise _Reject("unsafe_lock_file")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            current_lock = os.stat(_LOCK_NAME, dir_fd=root_fd, follow_symlinks=False)
            if not os.path.samestat(os.fstat(lock_fd), current_lock):
                raise _Reject("lock_replaced")
            current_root = os.lstat(self._root)
            if not os.path.samestat(current_root, os.fstat(root_fd)):
                raise _Reject("private_root_replaced")
        except (_Reject, OSError, ToolError) as exc:
            admission_error = self._failure_from(exc)
        try:
            # Do not catch an exception raised by the mutation body: doing so
            # would double-yield and obscure the original storage outcome.
            yield admission_error if admission_error is not None else root_fd
        finally:
            if lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
            if root_fd >= 0:
                try:
                    os.close(root_fd)
                except OSError:
                    pass

    def _assert_root_path_current(self, root_fd: int) -> None:
        """Detect replacement for honest status, never to redirect document I/O."""
        current_fd = self._open_private_root()
        try:
            if not os.path.samestat(os.fstat(current_fd), os.fstat(root_fd)):
                raise _Reject("private_root_replaced")
        finally:
            os.close(current_fd)

    def _read_scope(self, root_fd: int) -> _ReadState:
        try:
            root_info = os.fstat(root_fd)
            if (
                not stat.S_ISDIR(root_info.st_mode)
                or self._root_identity != (root_info.st_dev, root_info.st_ino)
            ):
                raise _Reject("private_root_replaced")
            os.stat(self._filename, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            try:
                self._assert_root_path_current(root_fd)
            except (_Reject, OSError, ToolError) as exc:
                return _ReadState(None, None, None, self._failure_from(exc))
            if self._observed_head is not None:
                return _ReadState(None, None, None, MemoryUnavailable("vanished_head"))
            return _ReadState(MemoryHead(0, None, None), None, None)
        except (_Reject, OSError, ToolError) as exc:
            return _ReadState(None, None, None, self._failure_from(exc))
        try:
            raw, raw_sha, info = _read_root_fd_bytes(
                root_fd, self._filename, max_bytes=MAX_DOCUMENT_BYTES,
            )
            if info.st_dev != root_info.st_dev:
                raise _Reject("unsafe_document_permissions")
            document = _decode_document(raw, self._scope)
            # This pathname validation only detects and reports races.  The bytes
            # above came from root_fd even if this check now detects a rename.
            self._assert_root_path_current(root_fd)
            head = MemoryHead(document.revision, raw_sha, file_identity(info))
            self._observed_head = head
            return _ReadState(head, document, raw)
        except (_Reject, OSError, ToolError, ValueError, TypeError) as exc:
            failure = self._failure_from(exc)
            # The bounded helper computes the digest over the entire returned
            # buffer.  No rejected partial read is labeled as a whole hash.
            if "raw" in locals():
                failure = MemoryUnavailable(failure.reason, _sha256(raw), None, failure.error_type)
            return _ReadState(None, None, locals().get("raw"), failure)

    def _open_private_root(self) -> int:
        if self._configuration_error is not None:
            raise _Reject(self._configuration_error)
        raw = os.fspath(self._root)
        if os.path.realpath(raw) != raw:
            raise _Reject("unsafe_private_root")
        fd = os.open("/", _dir_flags())
        try:
            parts = self._root.parts[1:]
            for index, part in enumerate(parts):
                next_fd = os.open(part, _dir_flags(), dir_fd=fd)
                os.close(fd)
                fd = next_fd
                info = os.fstat(fd)
                owner = info.st_uid
                mode = stat.S_IMODE(info.st_mode)
                is_final = index == len(parts) - 1
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or info.st_nlink < 2
                    or owner not in (0, os.getuid())
                    or (mode & 0o022 and not (owner == 0 and info.st_mode & stat.S_ISVTX))
                    or (is_final and (owner != os.getuid() or mode != 0o700))
                ):
                    raise _Reject("unsafe_private_root")
            if not parts:
                raise _Reject("unsafe_private_root")
            current = os.lstat(self._root)
            pinned = os.fstat(fd)
            if not os.path.samestat(current, pinned):
                raise _Reject("private_root_replaced")
            if self._root_identity is not None and self._root_identity != (pinned.st_dev, pinned.st_ino):
                raise _Reject("private_root_replaced")
            return fd
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    @staticmethod
    def _failure_from(exc: BaseException) -> MemoryUnavailable:
        if isinstance(exc, _Reject):
            return MemoryUnavailable(exc.reason, error_type=type(exc).__name__)
        if isinstance(exc, ConflictError):
            return MemoryUnavailable("io_conflict", error_type=type(exc).__name__)
        if isinstance(exc, ToolError):
            return MemoryUnavailable("secure_io_failed", error_type=type(exc).__name__)
        if isinstance(exc, OSError):
            return MemoryUnavailable("io_failed", error_type=type(exc).__name__)
        if isinstance(exc, UnicodeError):
            return MemoryUnavailable("unsafe_unicode", error_type=type(exc).__name__)
        return MemoryUnavailable("invalid_request", error_type=type(exc).__name__)


def open_scope(
    pinned_root: Path | str,
    workspace_id: str,
    user_id: str,
    profile_id: str,
    *,
    clock: Callable[[], _dt.datetime] | None = None,
) -> ScopedHandle:
    """Bind a scoped handle without creating or repairing ``pinned_root``.

    Root/scope defects are reported by operations as ``MemoryUnavailable``;
    no implicit home, configuration, credentials, or global memory is opened.
    """
    return ScopedHandle(pinned_root, workspace_id, user_id, profile_id, clock=clock)


__all__ = [
    "Available",
    "Conflict",
    "FactBasis",
    "FactDraft",
    "FactProvenance",
    "FactRecord",
    "MAX_DOCUMENT_BYTES",
    "MAX_FACT_BYTES",
    "MAX_QUOTE_BYTES",
    "MAX_RECORDS",
    "MAX_REVISION",
    "MemoryHead",
    "MemoryUnavailable",
    "MissingEmpty",
    "MutationContext",
    "MutationReceipt",
    "PresentEmpty",
    "ProjectedFact",
    "RecallActive",
    "RecallExpired",
    "ScopedHandle",
    "Tombstone",
    "TrustedSourceEvidence",
    "UntrustedProjection",
    "WriteUnknown",
    "open_scope",
]
