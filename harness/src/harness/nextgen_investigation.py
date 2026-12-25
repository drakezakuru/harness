"""One-child, read-only conformance inspection of explicit offline evidence.

The parent seals a small manifest and its evidence files before admitting one
fixed Python child.  Only relative aliases and in-memory bytes cross that
process boundary: the child receives no workspace root, tools, provider route,
or caller-selected import/execution hook.  The requested seconds begin only
after process registration, bound registered child execution, and do not claim
to cover native parent/Git verification or teardown.  An available result means
that the closed evidence vocabulary was inspected deterministically, not that a
model, candidate, review, or provider claim was verified.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .nextgen_policy import PolicyError, RootBinding, safe_rooted_path
from .nextgen_supervisor import FileObservationPort, ProcessIdentityPort, SupervisorError
from .nextgen_work import ProcessIdentity, WorkError, canonical_json, load_json_object, validate_paths
from .secret_paths import is_secret_read_denied

MANIFEST_FORMAT = "nextgen.offline-investigation-manifest.v1"
CHILD_FORMAT = "nextgen.offline-investigation-child.v1"
ADVISORY_FORMAT = "nextgen.offline-investigation-advisory.v1"
RECORD_FORMAT = "nextgen.offline-evidence-record.v1"
MAX_REPORT_BYTES = 12 * 1024
MAX_FINDINGS = 8
_MAX_ROOTS = 4
_MAX_FILE_BYTES = 64 * 1024
_MAX_TOTAL_EVIDENCE_BYTES = 128 * 1024
_MAX_REQUEST_BYTES = 400 * 1024
_MAX_JSONL_RECORDS = 256
_MAX_JSONL_LINE_BYTES = 4096
_MAX_JSON_NESTING = 64
_MEDIA_SUFFIXES = {"json": ".json", "jsonl": ".jsonl"}
_RECORD_FIELDS = frozenset({"format", "kind", "status"})
_RECORD_KINDS = frozenset({"observation", "process", "receipt"})
_RECORD_STATUSES = frozenset({"available", "unavailable_inconclusive", "admission_refused"})
_FINDING_CODES = frozenset({"schema_mismatch", "digest_mismatch", "missing_field", "malformed_json"})
_HEX_256 = re.compile(r"[0-9a-f]{64}\Z").fullmatch
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z").fullmatch
_TRUSTED_SOURCE_ROOT = str(Path(__file__).resolve().parent.parent)
_CHILD_ENTRY = (
    "import sys;sys.path[:0]=" + repr([_TRUSTED_SOURCE_ROOT]) + ";"
    "from sqwidix.nextgen_investigation import _child_main;raise SystemExit(_child_main())"
)


class InvestigationError(WorkError):
    """Stable local refusal without evidence text or operating-system details."""


@dataclass(frozen=True)
class _SealedRoot:
    alias: str
    path: str
    media_type: str
    byte_count: int
    sha256: str
    data: bytes

    def anchor(self) -> dict[str, object]:
        return {
            "alias": self.alias,
            "path": self.path,
            "media_type": self.media_type,
            "bytes": self.byte_count,
            "sha256": self.sha256,
        }


def _fail(code: str) -> None:
    raise InvestigationError("investigation:" + code)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _relative_evidence_path(value: object, media_type: object) -> str:
    if type(value) is not str or type(media_type) is not str:
        _fail("path_refused")
    try:
        validate_paths((value,))
    except WorkError as exc:
        raise InvestigationError("investigation:path_refused") from exc
    parts = value.split("/")
    if (len(value) > 256 or len(parts) < 2 or len(parts) > 8 or parts[0] != "evidence"
            or is_secret_read_denied(value) or media_type not in _MEDIA_SUFFIXES):
        _fail("path_refused")
    basename = parts[-1]
    suffix = _MEDIA_SUFFIXES[media_type]
    if not basename.endswith(suffix):
        _fail("extension_refused")
    stem = basename[:-len(suffix)]
    if any(_COMPONENT(part) is None for part in (*parts[:-1], stem)):
        _fail("path_refused")
    return value


def _read_raw(port: FileObservationPort, binding: RootBinding, relative: str) -> bytes:
    """Read through the existing rooted port, then pin the observed private mode."""
    try:
        path = safe_rooted_path(binding, relative, allow_missing=False, allow_hardlinked_read=False,
                                must_exist=True)
        if stat.S_IMODE(path.lstat().st_mode) not in {0o400, 0o600}:
            _fail("unsafe_file_mode")
        raw = port.bytes(relative)
        after = safe_rooted_path(binding, relative, allow_missing=False, allow_hardlinked_read=False,
                                 must_exist=True).lstat()
    except InvestigationError:
        raise
    except FileNotFoundError as exc:
        raise InvestigationError("investigation:missing_input") from exc
    except PolicyError as exc:
        code = "missing_input" if str(exc) == "path:missing" else "unsafe_input"
        raise InvestigationError("investigation:" + code) from exc
    except (SupervisorError, OSError) as exc:
        raise InvestigationError("investigation:unsafe_input") from exc
    if (not stat.S_ISREG(after.st_mode) or after.st_uid != os.getuid() or after.st_nlink != 1
            or stat.S_IMODE(after.st_mode) not in {0o400, 0o600}):
        _fail("unsafe_input")
    if len(raw) > _MAX_FILE_BYTES:
        _fail("evidence_bounds")
    return raw


def _check_manifest_depth(raw: bytes) -> None:
    """Iteratively bound nested JSON before a runtime-recursive parser sees it."""
    depth = 0
    in_string = False
    escaped = False
    for byte in raw:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                in_string = False
            continue
        if byte == 0x22:
            in_string = True
        elif byte in (0x5B, 0x7B):
            depth += 1
            if depth > _MAX_JSON_NESTING:
                _fail("depth_exceeded")
        elif byte in (0x5D, 0x7D):
            depth -= 1
            if depth < 0:
                _fail("malformed_manifest")


def _manifest(raw: bytes) -> dict[str, object]:
    _check_manifest_depth(raw)
    try:
        value = load_json_object(raw, max_bytes=_MAX_FILE_BYTES)
        if canonical_json(value, max_bytes=_MAX_FILE_BYTES).encode("utf-8") != raw:
            _fail("manifest_noncanonical")
    except InvestigationError:
        raise
    except RecursionError as exc:
        raise InvestigationError("investigation:depth_exceeded") from None
    except (WorkError, TypeError, ValueError, UnicodeError) as exc:
        raise InvestigationError("investigation:malformed_manifest") from exc
    if set(value) != {"format", "children", "roots"} or value.get("format") != MANIFEST_FORMAT:
        _fail("manifest_schema")
    if type(value.get("children")) is not int or value["children"] != 0:
        _fail("children_not_zero")
    roots = value.get("roots")
    if type(roots) is not list or not 1 <= len(roots) <= _MAX_ROOTS:
        _fail("evidence_bounds")
    seen_paths = set()
    total = 0
    for index, item in enumerate(roots, 1):
        if (type(item) is not dict
                or set(item) != {"alias", "path", "media_type", "bytes", "sha256"}):
            _fail("manifest_schema")
        if item["alias"] != "evidence-" + str(index).zfill(2):
            _fail("alias_registry")
        media_type = item["media_type"]
        relative = _relative_evidence_path(item["path"], media_type)
        if relative in seen_paths:
            _fail("duplicate_root")
        seen_paths.add(relative)
        count, digest = item["bytes"], item["sha256"]
        if type(count) is not int or not 1 <= count <= _MAX_FILE_BYTES or total + count > _MAX_TOTAL_EVIDENCE_BYTES:
            _fail("evidence_bounds")
        if type(digest) is not str or _HEX_256(digest) is None:
            _fail("manifest_schema")
        total += count
    return value


def _load_bundle(binding: RootBinding, manifest_path: str):
    port = FileObservationPort(binding)
    try:
        binding.verify()
    except (PolicyError, WorkError, OSError) as exc:
        raise InvestigationError("investigation:root_binding") from exc
    manifest_relative = _relative_evidence_path(manifest_path, "json")
    manifest_raw = _read_raw(port, binding, manifest_relative)
    parsed = _manifest(manifest_raw)
    roots = []
    for item in parsed["roots"]:
        data = _read_raw(port, binding, item["path"])
        if len(data) != item["bytes"]:
            _fail("evidence_bounds")
        if _sha(data) != item["sha256"]:
            _fail("digest_mismatch")
        roots.append(_SealedRoot(item["alias"], item["path"], item["media_type"],
                                 item["bytes"], item["sha256"], data))
    return manifest_raw, roots


def _reopen_bundle(binding: RootBinding, manifest_path: str, roots: list[_SealedRoot]):
    """Reopen every admitted object independently; do not reuse cached bytes."""
    port = FileObservationPort(binding)
    try:
        binding.verify()
        manifest_relative = _relative_evidence_path(manifest_path, "json")
        manifest_raw = _read_raw(port, binding, manifest_relative)
        reopened = [_read_raw(port, binding, item.path) for item in roots]
    except (InvestigationError, PolicyError, WorkError, OSError) as exc:
        raise InvestigationError("investigation:inputs_changed") from exc
    current = []
    for original, data in zip(roots, reopened, strict=True):
        if len(data) != original.byte_count or _sha(data) != original.sha256:
            _fail("inputs_changed")
        current.append(_SealedRoot(original.alias, original.path, original.media_type,
                                   original.byte_count, original.sha256, data))
    return manifest_raw, current


def _digest(manifest_sha256: str, roots: list[_SealedRoot]) -> str:
    return _sha(canonical_json({"manifest_sha256": manifest_sha256,
                                "roots": [item.anchor() for item in roots]}).encode("utf-8"))


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def _constant(_value):
    raise ValueError("non_finite_number")


def _decode(raw: bytes):
    return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant)


def _record_finding(record, alias: str, line: int):
    if type(record) is not dict:
        return {"code": "malformed_json", "source": {"root_alias": alias, "line": line}}
    if _RECORD_FIELDS - set(record):
        code = "missing_field"
    elif set(record) != _RECORD_FIELDS:
        code = "schema_mismatch"
    elif (record.get("format") != RECORD_FORMAT or record.get("kind") not in _RECORD_KINDS
          or record.get("status") not in _RECORD_STATUSES
          or any(type(record.get(key)) is not str for key in _RECORD_FIELDS)):
        code = "schema_mismatch"
    else:
        return None
    return {"code": code, "source": {"root_alias": alias, "line": line}}


def _inspect_roots(roots: list[_SealedRoot]) -> list[dict[str, object]]:
    findings = []
    for item in roots:
        if _sha(item.data) != item.sha256 or len(item.data) != item.byte_count:
            findings.append({"code": "digest_mismatch", "source": {"root_alias": item.alias, "line": 1}})
            continue
        if item.media_type == "json":
            try:
                record = _decode(item.data)
                finding = _record_finding(record, item.alias, 1)
            except (ValueError, UnicodeError, TypeError, json.JSONDecodeError):
                finding = {"code": "malformed_json", "source": {"root_alias": item.alias, "line": 1}}
            if finding is not None:
                findings.append(finding)
            continue
        lines = item.data.split(b"\n")
        if lines and lines[-1] == b"":
            lines.pop()
        if not lines:
            findings.append({"code": "missing_field", "source": {"root_alias": item.alias, "line": 1}})
            continue
        for number, raw in enumerate(lines[:_MAX_JSONL_RECORDS], 1):
            try:
                if not raw or len(raw) > _MAX_JSONL_LINE_BYTES:
                    raise ValueError("jsonl_record_bounds")
                finding = _record_finding(_decode(raw), item.alias, number)
            except (ValueError, UnicodeError, TypeError, json.JSONDecodeError):
                finding = {"code": "malformed_json", "source": {"root_alias": item.alias, "line": number}}
            if finding is not None:
                findings.append(finding)
        if len(lines) > _MAX_JSONL_RECORDS:
            findings.append({"code": "schema_mismatch",
                             "source": {"root_alias": item.alias, "line": _MAX_JSONL_RECORDS + 1}})
    return findings


def _default_process(deadline: float | None = None):
    return {
        "children_admitted": 0,
        "pid": None,
        "start_identity": None,
        "wait_exit_observed": False,
        "exit_status": None,
        "group_cleanup": "not_started",
        "shared_deadline_monotonic": deadline,
    }


def _report(status: str, reason: str, seconds: float, manifest_sha256: str = "",
            roots: list[_SealedRoot] | None = None, findings=None, findings_omitted: int = 0,
            process=None, deadline: float | None = None):
    roots = [] if roots is None else roots
    process = _default_process(deadline) if process is None else process
    admitted = process["children_admitted"]
    result = {
        "format": ADVISORY_FORMAT,
        "command": "investigate-once",
        "status": status,
        "reason": reason,
        "inspection_kind": "deterministic_offline_conformance",
        "budget_scope": "registered_child_execution",
        "read_only": True,
        "provider_calls": 0,
        "manifest_sha256": manifest_sha256,
        "evidence_digest": _digest(manifest_sha256, roots) if manifest_sha256 and roots else "",
        "source_anchors": [item.anchor() for item in roots],
        "findings": [] if findings is None else findings,
        "findings_omitted": findings_omitted,
        "budget": {"seconds": seconds, "steps": 2, "cycles": 1},
        "steps_used": 2 if admitted else 0,
        "cycles_used": 1 if admitted else 0,
        "process": process,
    }
    _validate_report(result)
    return result


def _validate_finding(value):
    if type(value) is not dict or set(value) != {"code", "source"} or value["code"] not in _FINDING_CODES:
        _fail("child_result_invalid")
    source = value["source"]
    if (type(source) is not dict or set(source) != {"root_alias", "line"}
        or type(source["root_alias"]) is not str
        or re.fullmatch(r"evidence-0[1-4]", source["root_alias"]) is None
        or type(source["line"]) is not int or not 1 <= source["line"] <= _MAX_JSONL_RECORDS + 1):
        _fail("child_result_invalid")


def _validate_report(result):
    expected = {
        "format", "command", "status", "reason", "inspection_kind", "budget_scope", "read_only",
        "provider_calls", "manifest_sha256", "evidence_digest", "source_anchors", "findings",
        "findings_omitted", "budget", "steps_used", "cycles_used", "process",
    }
    if type(result) is not dict or set(result) != expected or result["format"] != ADVISORY_FORMAT:
        _fail("report_schema")
    if result["status"] not in {"available", "unavailable_inconclusive", "admission_refused"}:
        _fail("report_schema")
    if (type(result["reason"]) is not str or len(result["reason"]) > 64
        or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", result["reason"]) is None
        or result["command"] != "investigate-once"
        or result["inspection_kind"] != "deterministic_offline_conformance"
        or result["budget_scope"] != "registered_child_execution"
        or result["read_only"] is not True
        or type(result["provider_calls"]) is not int or result["provider_calls"] != 0):
        _fail("report_schema")
    for key in ("manifest_sha256", "evidence_digest"):
        value = result[key]
        if type(value) is not str or value and _HEX_256(value) is None:
            _fail("report_schema")
    anchors = result["source_anchors"]
    if type(anchors) is not list or len(anchors) > _MAX_ROOTS:
        _fail("report_schema")
    for index, anchor in enumerate(anchors, 1):
        if (type(anchor) is not dict
                or set(anchor) != {"alias", "path", "media_type", "bytes", "sha256"}
                or anchor["alias"] != "evidence-" + str(index).zfill(2)
                or type(anchor["bytes"]) is not int
                or not 1 <= anchor["bytes"] <= _MAX_FILE_BYTES
                or type(anchor["sha256"]) is not str or _HEX_256(anchor["sha256"]) is None):
            _fail("report_schema")
        _relative_evidence_path(anchor["path"], anchor["media_type"])
    if type(result["findings"]) is not list or len(result["findings"]) > MAX_FINDINGS:
        _fail("report_schema")
    for finding in result["findings"]:
        _validate_finding(finding)
    omitted = result["findings_omitted"]
    if type(omitted) is not int or not 0 <= omitted <= _MAX_ROOTS * (_MAX_JSONL_RECORDS + 1):
        _fail("report_schema")
    budget = result["budget"]
    if (type(budget) is not dict or set(budget) != {"seconds", "steps", "cycles"}
            or type(budget["seconds"]) not in (int, float) or not math.isfinite(budget["seconds"])
            or not 0.05 <= budget["seconds"] <= 30
            or type(budget["steps"]) is not int or budget["steps"] != 2
            or type(budget["cycles"]) is not int or budget["cycles"] != 1):
        _fail("report_schema")
    process = result["process"]
    process_fields = {"children_admitted", "pid", "start_identity", "wait_exit_observed",
                      "exit_status", "group_cleanup", "shared_deadline_monotonic"}
    if type(process) is not dict or set(process) != process_fields:
        _fail("report_schema")
    admitted = process["children_admitted"]
    shared_deadline = process["shared_deadline_monotonic"]
    if (type(admitted) is not int or admitted not in {0, 1}
            or type(process["wait_exit_observed"]) is not bool
            or process["exit_status"] is not None and type(process["exit_status"]) is not int
            or process["group_cleanup"] not in {"not_started", "confirmed", "unconfirmed"}
            or shared_deadline is not None and (
                type(shared_deadline) not in (int, float)
                or not math.isfinite(shared_deadline) or shared_deadline <= 0)):
        _fail("report_schema")
    if (type(result["steps_used"]) is not int or result["steps_used"] != admitted * 2
            or type(result["cycles_used"]) is not int or result["cycles_used"] != admitted):
        _fail("report_schema")
    pid, start_identity = process["pid"], process["start_identity"]
    if pid is not None and (type(pid) is not int or pid <= 0 or pid == os.getpid()):
        _fail("report_schema")
    if start_identity is not None and (type(start_identity) is not str
                                       or re.fullmatch(r"[0-9]{1,32}", start_identity) is None):
        _fail("report_schema")
    if (pid is None) != (start_identity is None):
        _fail("report_schema")
    if admitted and (not anchors or pid is None or shared_deadline is None
                     or process["group_cleanup"] == "not_started"):
        _fail("report_schema")
    if not admitted and (pid is not None or process["wait_exit_observed"]
                         or process["exit_status"] is not None or shared_deadline is not None
                         or process["group_cleanup"] == "confirmed"):
        _fail("report_schema")
    if anchors:
        if _HEX_256(result["manifest_sha256"]) is None:
            _fail("report_schema")
        expected_digest = _sha(canonical_json({"manifest_sha256": result["manifest_sha256"],
                                               "roots": anchors}).encode("utf-8"))
        if result["evidence_digest"] != expected_digest:
            _fail("report_schema")
    elif result["manifest_sha256"] or result["evidence_digest"]:
        _fail("report_schema")
    if result["status"] == "admission_refused" and (admitted or anchors
                                                   or process["group_cleanup"] != "not_started"):
        _fail("report_schema")
    if result["status"] == "available" and (not anchors or admitted != 1
                                            or process["wait_exit_observed"] is not True
                                            or process["group_cleanup"] != "confirmed"
                                            or process["exit_status"] != 0):
        _fail("report_schema")
    raw = canonical_json(result, max_bytes=MAX_REPORT_BYTES).encode("utf-8")
    if len(raw) > MAX_REPORT_BYTES:
        _fail("report_schema")


def _child_payload(manifest_sha256: str, roots: list[_SealedRoot], deadline: float) -> bytes:
    return canonical_json({
        "format": CHILD_FORMAT,
        "manifest_sha256": manifest_sha256,
        "evidence_digest": _digest(manifest_sha256, roots),
        "deadline_monotonic": deadline,
        "steps": 2,
        "cycles": 1,
        "roots": [{**item.anchor(), "data_base64": base64.b64encode(item.data).decode("ascii")}
                  for item in roots],
    }, max_bytes=_MAX_REQUEST_BYTES).encode("utf-8")


def _child_roots(value):
    if type(value) is not list or not 1 <= len(value) <= _MAX_ROOTS:
        _fail("child_input_invalid")
    roots = []
    seen_paths = set()
    total = 0
    for index, item in enumerate(value, 1):
        if type(item) is not dict or set(item) != {"alias", "path", "media_type", "bytes", "sha256", "data_base64"}:
            _fail("child_input_invalid")
        if item["alias"] != "evidence-" + str(index).zfill(2):
            _fail("child_input_invalid")
        path = _relative_evidence_path(item["path"], item["media_type"])
        if path in seen_paths:
            _fail("child_input_invalid")
        seen_paths.add(path)
        count, digest = item["bytes"], item["sha256"]
        encoded = item["data_base64"]
        if (type(count) is not int or not 1 <= count <= _MAX_FILE_BYTES
                or total + count > _MAX_TOTAL_EVIDENCE_BYTES
                or type(digest) is not str or _HEX_256(digest) is None or type(encoded) is not str):
            _fail("child_input_invalid")
        total += count
        try:
            data = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (UnicodeError, binascii.Error, ValueError) as exc:
            raise InvestigationError("investigation:child_input_invalid") from exc
        if (len(data) != count or base64.b64encode(data).decode("ascii") != encoded
                or _sha(data) != digest):
            _fail("child_input_invalid")
        roots.append(_SealedRoot(item["alias"], path, item["media_type"], count, digest, data))
    return roots


def _child_main() -> int:
    """Fixed in-memory inspector; stdin is data, never a command or import path."""
    try:
        raw = sys.stdin.buffer.read(_MAX_REQUEST_BYTES + 1)
        if len(raw) > _MAX_REQUEST_BYTES:
            return 2
        request = load_json_object(raw, max_bytes=_MAX_REQUEST_BYTES)
        if (set(request) != {"format", "manifest_sha256", "evidence_digest", "deadline_monotonic",
                            "steps", "cycles", "roots"}
                or request["format"] != CHILD_FORMAT or request["steps"] != 2 or request["cycles"] != 1):
            return 2
        if (type(request["steps"]) is not int or type(request["cycles"]) is not int
                or type(request["deadline_monotonic"]) not in (int, float)
                or not math.isfinite(request["deadline_monotonic"])
                or request["deadline_monotonic"] <= time.monotonic()
                or type(request["manifest_sha256"]) is not str
                or _HEX_256(request["manifest_sha256"]) is None):
            return 3
        roots = _child_roots(request["roots"])
        if request["evidence_digest"] != _digest(request["manifest_sha256"], roots):
            return 2
        findings = _inspect_roots(roots)
        if time.monotonic() >= request["deadline_monotonic"]:
            return 3
        output = canonical_json({
            "format": CHILD_FORMAT,
            "evidence_digest": request["evidence_digest"],
            "findings": findings[:MAX_FINDINGS],
            "total_findings": len(findings),
        }, max_bytes=MAX_REPORT_BYTES)
        sys.stdout.write(output)
        return 0
    except BaseException:
        # No raw input, exception, path, or payload is printed by this process.
        return 2


def _parse_child_output(raw, evidence_digest: str):
    if type(raw) is not bytes or not raw or len(raw) > MAX_REPORT_BYTES:
        _fail("child_result_invalid")
    try:
        value = load_json_object(raw, max_bytes=MAX_REPORT_BYTES)
        if canonical_json(value, max_bytes=MAX_REPORT_BYTES).encode("utf-8") != raw:
            _fail("child_result_invalid")
    except InvestigationError:
        raise
    except (WorkError, ValueError, TypeError, UnicodeError) as exc:
        raise InvestigationError("investigation:child_result_invalid") from exc
    if (set(value) != {"format", "evidence_digest", "findings", "total_findings"}
            or value["format"] != CHILD_FORMAT or value["evidence_digest"] != evidence_digest
            or type(value["findings"]) is not list or len(value["findings"]) > MAX_FINDINGS
            or type(value["total_findings"]) is not int
            or not len(value["findings"]) <= value["total_findings"] <= _MAX_ROOTS * (_MAX_JSONL_RECORDS + 1)):
        _fail("child_result_invalid")
    for finding in value["findings"]:
        _validate_finding(finding)
    return value


def _admission_failure(seconds, exc):
    reason = str(exc).removeprefix("investigation:")
    allowed = {
        "path_refused", "extension_refused", "unsafe_file_mode", "missing_input", "unsafe_input",
        "evidence_bounds", "malformed_manifest", "manifest_noncanonical", "manifest_schema",
        "children_not_zero", "alias_registry", "duplicate_root", "digest_mismatch", "root_binding",
        "deadline_exhausted", "depth_exceeded",
    }
    if reason not in allowed:
        reason = "admission_refused"
    return _report("admission_refused", reason, seconds)


def _close_child_streams(child):
    """Best-effort owned-endpoint close; never replace the primary typed error."""
    failure = None
    if child is not None:
        for name in ("stdin", "stdout", "stderr"):
            try:
                stream = getattr(child, name, None)
            except BaseException:
                failure = failure or InvestigationError("investigation:stream_cleanup")
                continue
            if stream is None:
                continue
            try:
                if name == "stdin" and isinstance(stream, io.BufferedWriter) and stream.raw is not None:
                    # A timed-out communicate may own pending payload. Close the
                    # descriptor without an unbounded buffered flush to the child.
                    stream.raw.close()
                else:
                    stream.close()
            except BaseException:
                failure = failure or InvestigationError("investigation:stream_cleanup")
    return failure


def _reap_unregistered(child):
    """Bounded direct-Popen fallback, never an unproven process-group cleanup."""
    if not isinstance(child, subprocess.Popen):
        return False
    try:
        if child.poll() is None:
            try:
                child.terminate()
            except BaseException:
                # The bounded wait below still distinguishes exit from UNKNOWN.
                pass
        try:
            child.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
            except BaseException:
                pass
            child.wait(timeout=1.0)
    except BaseException:
        pass
    return type(child.returncode) is int


def investigate_once(binding: RootBinding, manifest_path: str, *, seconds: float = 5.0,
                     processes: ProcessIdentityPort | None = None, spawn=None) -> dict[str, object]:
    """Inspect one sealed bundle with at most one registered child.

    ``seconds`` starts only after trusted child registration and bounds that
    child's execution. Parent/Git verification and native teardown/post-read
    guards have separate bounds and are not represented as an end-to-end limit.
    ``processes`` and ``spawn`` are trusted fixture/controller adapters only;
    manifest bytes cannot select either. There is no retry or fallback call.
    """
    if type(binding) is not RootBinding or type(manifest_path) is not str:
        raise InvestigationError("investigation:arguments")
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0.05 <= seconds <= 30:
        raise InvestigationError("investigation:seconds")
    if processes is not None and type(processes) is not ProcessIdentityPort:
        raise InvestigationError("investigation:process_port")
    if spawn is not None and not callable(spawn):
        raise InvestigationError("investigation:process_adapter")
    seconds = float(seconds)
    try:
        manifest_raw, roots = _load_bundle(binding, manifest_path)
    except InvestigationError as exc:
        # Excessive nesting is an invocation/resource error, never a zero-step
        # advisory with a fresh operational phase hidden behind it.
        if str(exc) == "investigation:depth_exceeded":
            raise
        return _admission_failure(seconds, exc)
    except (PolicyError, WorkError, OSError) as exc:
        return _admission_failure(seconds, exc)
    manifest_sha256 = _sha(manifest_raw)
    evidence_digest = _digest(manifest_sha256, roots)
    process = _default_process()
    processes = ProcessIdentityPort() if processes is None else processes
    spawner = subprocess.Popen if spawn is None else spawn
    child = None
    identity = None
    output = None
    caught = None
    deadline = None
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": os.devnull,
        "LC_ALL": "C",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    try:
        with tempfile.TemporaryFile(mode="w+b") as capture:
            # The sole child gets fixed code and sealed stdin, never an input root.
            child = spawner(
                [sys.executable, "-I", "-B", "-c", _CHILD_ENTRY],
                stdin=subprocess.PIPE, stdout=capture, stderr=subprocess.DEVNULL,
                shell=False, close_fds=True, start_new_session=True, env=env,
            )
            registered = processes.child(child)
            if type(registered) is not ProcessIdentity:
                raise InvestigationError("investigation:registration_unavailable")
            identity = registered
            process.update(children_admitted=1, pid=identity.pid, start_identity=identity.start_identity)
            # Neither sealing nor native process setup refills/consumes this clock.
            deadline = time.monotonic() + seconds
            process["shared_deadline_monotonic"] = deadline
            payload = _child_payload(manifest_sha256, roots, deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(child.args, seconds)
            output, _ = child.communicate(payload, timeout=remaining)
            # A reply delivered after D is not made valid by native cleanup later.
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(child.args, seconds)
            if output is None:
                if os.fstat(capture.fileno()).st_size > MAX_REPORT_BYTES:
                    output = None
                else:
                    capture.seek(0)
                    output = capture.read(MAX_REPORT_BYTES + 1)
    except BaseException as exc:
        caught = exc
    finally:
        if child is not None and identity is None:
            # Registration did not yield a trusted identity. Signal only the
            # actual Popen object directly and retain group cleanup as UNKNOWN.
            process["group_cleanup"] = "unconfirmed"
            _reap_unregistered(child)
            close_failure = _close_child_streams(child)
            if caught is None and close_failure is not None:
                caught = close_failure
        elif identity is not None:
            try:
                confirmed = processes.cleanup({"owner": None, "workers": [identity]})
            except BaseException:
                confirmed = False
            process["group_cleanup"] = "confirmed" if confirmed is True else "unconfirmed"
            process["wait_exit_observed"] = child.returncode is not None
            process["exit_status"] = child.returncode
            if confirmed is not True and (caught is None or isinstance(caught, Exception)):
                # UNKNOWN cleanup supersedes ordinary child/decode outcomes and
                # prevents all subsequent parsing. Interrupt-like BaseException
                # still propagates after bounded cleanup and endpoint closure.
                caught = InvestigationError("investigation:cleanup_unconfirmed")
            close_failure = _close_child_streams(child)
            if caught is None and close_failure is not None:
                caught = close_failure
    if caught is not None:
        if not isinstance(caught, Exception):
            raise caught
        if identity is None and child is not None:
            reason = "registration_unavailable"
        elif identity is not None and process["group_cleanup"] != "confirmed":
            reason = "cleanup_unconfirmed"
        elif isinstance(caught, subprocess.TimeoutExpired):
            reason = "deadline_exceeded"
        else:
            reason = "child_unavailable"
        return _report("unavailable_inconclusive", reason, seconds, manifest_sha256, roots,
                       process=process, deadline=deadline)

    # Native teardown and reopening have their own guards; they do not relabel
    # an on-time registered execution as an invented end-to-end timeout.
    try:
        reopened_manifest, current_roots = _reopen_bundle(binding, manifest_path, roots)
        if reopened_manifest != manifest_raw or _sha(reopened_manifest) != manifest_sha256:
            _fail("inputs_changed")
        if process["group_cleanup"] != "confirmed" or child.returncode != 0:
            _fail("child_failed")
        parsed = _parse_child_output(output, evidence_digest)
        expected = _inspect_roots(current_roots)
        if parsed["findings"] != expected[:MAX_FINDINGS] or parsed["total_findings"] != len(expected):
            _fail("child_result_mismatch")
    except (InvestigationError, PolicyError, WorkError, OSError, ValueError, TypeError) as exc:
        code = str(exc).removeprefix("investigation:")
        if code not in {"inputs_changed", "deadline_exceeded", "child_failed",
                        "child_result_invalid", "child_result_mismatch"}:
            code = "unavailable_inconclusive"
        return _report("unavailable_inconclusive", code, seconds, manifest_sha256, roots,
                       process=process, deadline=deadline)
    limited = expected[:MAX_FINDINGS]
    return _report("available", "conformance_findings" if expected else "advisory_available",
                   seconds, manifest_sha256, roots, limited, len(expected) - len(limited),
                   process, deadline)


__all__ = [
    "ADVISORY_FORMAT", "MANIFEST_FORMAT", "MAX_FINDINGS", "MAX_REPORT_BYTES",
    "RECORD_FORMAT", "InvestigationError", "investigate_once",
]
