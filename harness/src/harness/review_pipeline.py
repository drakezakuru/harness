"""Independent, immutable, typed technical and client/reliability review.

Reviewer opinions never directly accept a candidate.  Desired check IDs are run
by trusted ``VerificationRunner`` in the exact candidate worktree.  A reject in
either view, an unsuccessful required check, absent/stale/mismatched evidence,
a duplicate session, or a timeout all prevent ``accepted``.

Live model/provider construction is deliberately outside this module.  The
``ReviewerGateway`` adapter receives configured profile references and a new
full message list; it must never reuse the builder context.  It reports observed
route identities, including fallback, which are recorded independently of model
text.  Two profiles are two sessions, not a claim of independent providers.
"""
from __future__ import annotations

import base64
import hashlib
import importlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from .atomic_write import atomic_write_text, safe_open_read_bytes
from .model import ModelReply
from .nextgen_review_artifact import (CandidateSnapshot, ChildExitObservation as _ChildObservation, OwnedChild, ReadSnapshot,
                                     ReviewArtifact, _CAPTURE_NEW_SESSION, _finalize_spawned_child, _private_capture, assert_reviewable_bytes, assert_reviewable_text,
                                     deadline_scope, sha_bytes)
from .nextgen_review_models import (SCHEMA, Budget, BudgetObservation, CheckObservation, Finding, PipelineResult,
                                     ReviewAttempt, ReviewDecision, ReviewError, ReviewerProfile, RouteIdentity, Status, canonical,
                                     new_session_id, persist_result, read_result, safe_id, IDENTITY, RESULT_MAX_BYTES)
from .port import ToolError
from .reviewer import ReviewerSession
from .stop import CancelToken
from .verification import VerificationOutcome, VerificationPolicy, VerificationRunner, compute_allowlist_sha256


def _stop_owned_process(process: subprocess.Popen[bytes]) -> _ChildObservation:
    """Shared fail-closed stop: both builder and review use this exact path."""
    try:
        # Both callers spawned this child in a new session. Do not repeat a
        # possibly failed live-leader constructor/getpgid probe during cleanup:
        # retain the spawn-owned PGID and still prove leader/group termination.
        return _finalize_spawned_child(process, factory=_CAPTURE_NEW_SESSION)
    except (OSError, ReviewError):
        return _ChildObservation("unknown", "termination_unconfirmed",
                                 process.pid if type(process.pid) is int else 0)


MAX_REVIEW_EVIDENCE_BYTES = RESULT_MAX_BYTES
MAX_REVIEW_PROCESS_OUTPUT_BYTES = 2 * 1024 * 1024
# Use exact whole-byte credential detection in a private, separately bounded
# scanner. A detector timeout is an unreviewable outcome, never permission to
# retain an encoded representation of the bytes.
_INLINE_RECEIPT_SCAN_BYTES = 4096
_RECEIPT_SCAN_TIMEOUT_SECONDS = 0.5
_RECEIPT_URI_USERINFO_PATTERN = r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@:]+:[^\s/@]+)@"
_RECEIPT_URI_SCHEME_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-"
)
_RECEIPT_URI_SCHEME_INITIAL = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
)

# This child imports only the canonical detector, not the review/model/verifier
# stack. Its parent still enforces the same hard 0.5-second communicate bound;
# avoiding unrelated imports leaves that bound for input and detection work.
# The only child output is a typed ASCII disposition, never the supplied bytes.
_RECEIPT_DETECTOR_CHILD_SOURCE = (
    "import sys\n"
    "import unicodedata\n"
    "from sqwidix.safety import contains_secret\n"
    "def scan():\n"
    "    try:\n"
    f"        data = sys.stdin.buffer.read({MAX_REVIEW_EVIDENCE_BYTES + 1})\n"
    f"        if len(data) > {MAX_REVIEW_EVIDENCE_BYTES}:\n"
    "            return 'artifact_text_unreviewable'\n"
    "        try:\n"
    "            text = data.decode('utf-8', errors='strict')\n"
    "        except UnicodeError:\n"
    "            return 'secret_detection_failed'\n"
    f"        if len(data) > {16 * 1024 * 1024}:\n"
    "            return 'artifact_text_unreviewable'\n"
    "        if not (text.isascii() and text.isprintable()) and any("
    "unicodedata.category(char) in {'Cc', 'Cf'} and char not in '\\n\\r\\t' for char in text):\n"
    "            return 'unicode_control_unreviewable'\n"
    "        return 'secret_content_unreviewable' if contains_secret(text) else 'reviewable'\n"
    "    except BaseException:\n"
    "        return 'secret_detection_failed'\n"
    "sys.stdout.write(scan())\n"
)


def _receipt_detector_without_impossible_uri(text: str) -> None:
    """Exact whole-input scan, with one provably inapplicable regex omitted.

    ``redaction-rules.json`` is shared policy; this never uses an agent-authored
    alternative secret pattern. Missing required ASCII literals make that sole
    URI-userinfo rule unsatisfiable for this entire input, not just a chunk.
    Every other canonical rule still evaluates against the *whole* text.
    """
    from .safety import _SECRET_PATTERNS
    uri_rules = [pattern for pattern, replacement in _SECRET_PATTERNS
                 if replacement == r"\1[секрет вырезан]@"
                 and pattern.pattern.startswith("([a-zA-Z][a-zA-Z0-9+.-]*://)")
                 and pattern.pattern.endswith("@")]
    if len(uri_rules) != 1 or ("://" in text and "@" in text):
        raise ReviewError("secret_detection_failed")
    omitted = uri_rules[0]
    if any(pattern.search(text) for pattern, _replacement in _SECRET_PATTERNS
           if pattern is not omitted):
        raise ReviewError("secret_content_unreviewable")


def _receipt_uri_userinfo_secret(text: str) -> bool:
    """Find a canonical URI-userinfo secret without global-regex backtracking.

    ``False`` is not a safe verdict: the caller still runs the full isolated
    detector. A ``True`` result comes only from the canonical compiled rule.
    Each ``://`` has one maximal scheme-character run; every possible match in
    that run is equivalent to starting at its first ASCII letter. Those runs
    are disjoint, and the negated userinfo classes cannot cross the next URI's
    slash, keeping candidate discovery and match attempts linear in input size.
    """
    from .safety import _SECRET_PATTERNS
    uri_rules = [pattern for pattern, replacement in _SECRET_PATTERNS
                 if replacement == r"\1[секрет вырезан]@"
                 and pattern.pattern.startswith("([a-zA-Z][a-zA-Z0-9+.-]*://)")
                 and pattern.pattern.endswith("@")]
    # Candidate discovery relies on this exact frozen grammar. If shared policy
    # changes, fail closed rather than guessing at its new matching semantics.
    if len(uri_rules) != 1 or uri_rules[0].pattern != _RECEIPT_URI_USERINFO_PATTERN \
            or uri_rules[0].flags != re.UNICODE:
        raise ReviewError("secret_detection_failed")
    pattern = uri_rules[0]
    delimiter = text.find("://")
    while delimiter >= 0:
        start = delimiter
        while start and text[start - 1] in _RECEIPT_URI_SCHEME_CHARS:
            start -= 1
        while start < delimiter and text[start] not in _RECEIPT_URI_SCHEME_INITIAL:
            start += 1
        # Match at a canonical candidate instead of asking ``search`` to retry
        # a failing scheme at every character of a long shared prefix.
        if start < delimiter and pattern.match(text, start) is not None:
            return True
        delimiter = text.find("://", delimiter + 3)
    return False


def _assert_reviewable_receipt_bytes(value: bytes) -> None:
    if type(value) is not bytes:
        # Closed typed API: malformed adapter output is never scanner input.
        raise ReviewError("secret_detection_failed")
    if len(value) <= _INLINE_RECEIPT_SCAN_BYTES:
        assert_reviewable_bytes(value)
        return
    if b"://" not in value or b"@" not in value:
        # Avoid subprocess startup in the overwhelmingly common no-URI case.
        # It is semantically identical to the isolated child below, including
        # UTF-8 validation, canonical bounded patterns and length limits.
        try:
            text = value.decode("utf-8", errors="strict")
            if len(value) > 16 * 1024 * 1024:
                raise ReviewError("artifact_text_unreviewable")
            import unicodedata
            if not (text.isascii() and text.isprintable()) \
                    and any(unicodedata.category(char) in {"Cc", "Cf"} and char not in "\n\r\t" for char in text):
                raise ReviewError("unicode_control_unreviewable")
            _receipt_detector_without_impossible_uri(text)
        except ReviewError:
            raise
        except BaseException as exc:
            # The URI-literal precondition is not ownership/encoding evidence.
            # No arbitrary object may escape this validator or reach a scanner.
            if isinstance(exc, ReviewError) and exc.code in {
                    "secret_content_unreviewable", "unicode_control_unreviewable",
                    "artifact_encoding_unreviewable", "artifact_text_unreviewable"}:
                raise
            raise ReviewError("secret_detection_failed") from exc
        return
    # A definitive canonical URI-userinfo match is already sufficient for the
    # exact whole-detector verdict. Avoid redundant Python interpreter startup
    # for that known-secret case; nonmatches retain the isolated scanner below.
    # Length, encoding and Unicode controls intentionally precede classification
    # in precisely the isolated child's order. In particular, no regex runs
    # above the 16 MiB canonical text cap (or the outer receipt export cap).
    try:
        if len(value) > MAX_REVIEW_EVIDENCE_BYTES:
            raise ReviewError("artifact_text_unreviewable")
        text = value.decode("utf-8", errors="strict")
        if len(value) > 16 * 1024 * 1024:
            raise ReviewError("artifact_text_unreviewable")
        import unicodedata
        if not (text.isascii() and text.isprintable()) \
                and any(unicodedata.category(char) in {"Cc", "Cf"} and char not in "\n\r\t" for char in text):
            raise ReviewError("unicode_control_unreviewable")
        if _receipt_uri_userinfo_secret(text):
            raise ReviewError("secret_content_unreviewable")
    except ReviewError:
        raise
    except BaseException:
        # The child exposes a typed failure, never an arbitrary scanner
        # exception (or potentially sensitive exception text). Match that API.
        raise ReviewError("secret_detection_failed")
    command = [sys.executable, "-I", "-B", "-S", "-c",
               "import sys; sys.path.insert(0, "
               + repr(str(Path(__file__).resolve().parents[1])) + "); "
               + _RECEIPT_DETECTOR_CHILD_SOURCE]
    environment = _review_child_environment(Path())
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    process: subprocess.Popen[bytes] | None = None
    child: OwnedChild | None = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=environment, shell=False,
                                   close_fds=True, start_new_session=(os.name == "posix"))
        child = OwnedChild(process)
        failed = False
        termination: _ChildObservation | None = None
        try:
            try:
                output, _ = process.communicate(input=value, timeout=_RECEIPT_SCAN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired as exc:
                raise ReviewError("secret_detection_failed") from exc
            if process.returncode != 0 or len(output) > 128:
                raise ReviewError("secret_detection_failed")
            code = output.decode("ascii").strip()
            if IDENTITY.fullmatch(code) is None:
                raise ReviewError("secret_detection_failed")
            if code != "reviewable":
                raise ReviewError(code)
        finally:
            try:
                # Construction, termination, success and exceptions all require
                # bounded leader reap and exact-PGID termination proof.
                termination = _finalize_spawned_child(process, owner=child)
                failed = termination.termination_proof != "wait_exit_proof"
            except (ReviewError, OSError, ChildProcessError):
                failed = True
            if process.stdout is not None:
                process.stdout.close()
            if failed:
                raise ReviewError("secret_detection_failed" if termination is None else termination.reason)
    except ReviewError:
        raise
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError, ChildProcessError) as exc:
        raise ReviewError("secret_detection_failed") from exc
    finally:
        if process is not None and child is None:
            # Ownership construction failed before the inner finally. Never
            # abandon this new session merely because getpgid/ownership failed.
            proof = _stop_owned_process(process)
            if proof.termination_proof != "wait_exit_proof":
                raise ReviewError(proof.reason or "termination_unconfirmed")


def _review_child_environment(state: Path) -> dict[str, str]:
    package = Path(__file__).resolve().parents[1]
    tests = package.parent / "tests"
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(state / "home"),
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONPATH": str(package) + os.pathsep + str(tests),
            "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_TERMINAL_PROMPT": "0"}


def _review_child_main(request_file: str) -> int:
    try:
        import pickle
        raw, _digest, _info = safe_open_read_bytes(Path(request_file).parent, Path(request_file).name,
                                                   max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
        obj = json.loads(raw)
        if not isinstance(obj, dict) or obj.get("format") != "nextgen.review-child.v1":
            raise ReviewError("review_request_format")
        deadline = obj["deadline"]
        if type(deadline) not in (float, int) or not math.isfinite(deadline):
            raise ReviewError("review_deadline_invalid")
        with deadline_scope(deadline):
            call = pickle.loads(base64.b64decode(obj["callable"], validate=True))
            if obj["kind"] == "review":
                reviewer = pickle.loads(base64.b64decode(obj["reviewer"], validate=True))
                # The full SessionReviewer call includes availability,
                # actual route extraction and structured finding parsing.
                value = reviewer(replace(call, remaining_seconds=max(0.0, deadline - time.monotonic())))
                if not isinstance(value, ReviewDecision):
                    raise ReviewError("decision_schema_or_reference")
                output = {"format": "nextgen.review-child-result.v1", "decision": value.as_dict()}
            elif obj["kind"] == "repair":
                arguments = obj["repair_arguments"]
                repair_request = RepairRequest(original=ReviewArtifact(Path(arguments["original"])),
                                               current=ReviewArtifact(Path(arguments["current"])),
                                               reasons=tuple(arguments["reasons"]),
                                               instructions=tuple(arguments["instructions"]),
                                               artifacts_root=Path(arguments["output_root"]),
                                               remaining_seconds=max(0.0, deadline - time.monotonic()))
                output_root = Path(arguments["output_root"])
                output_root.mkdir(mode=0o700, parents=True)
                value = call(repair_request)
                mounted = ReviewArtifact.mount(output_root, value.path)
                view = mounted.validated_read()
                output = {"format": "nextgen.repair-result.v1", "artifact_ref": str(mounted.path),
                          "declaration": {"candidate_sha": view.candidate.candidate_sha,
                                          "body_sha256": view.body_sha256, "tail_sha256": view.tail_sha256,
                                          "input_sha256": view.input_sha256}}
            else:
                raise ReviewError("review_request_format")
        result = {"format": "nextgen.review-child-return.v1", "value": output}
        code = 0
    except BaseException as exc:
        result = {"format": "nextgen.review-child-return.v1", "error": type(exc).__name__,
                  "code": getattr(exc, "code", ""),
                  "frames": [{"source": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                             for frame in traceback.extract_tb(exc.__traceback__)[-12:]]}
        code = 2
    atomic_write_text(Path(request_file).with_name("child-result.json"),
                      canonical(result).decode("utf-8"), encoding="utf-8")
    return code


@dataclass
class _ProcessOperation:
    """Mutable parent-owned lifecycle state; never a persisted result schema."""

    request: dict[str, Any]
    directory: Path
    deadline: float
    role: str = ""
    whole_bytes: bytes = b""
    request_file: Path | None = None
    process: Any = None
    child: OwnedChild | None = None
    out: Any = None
    err: Any = None
    termination: _ChildObservation | None = None
    reason: str = "review_process_incomplete"
    value: dict[str, Any] | None = None
    error: ReviewError | None = None
    started: bool = False
    done: bool = False


class ReviewProcess:
    """Real foreground boundary around synchronous model or repair adapters.

    No PIPE reader is involved: a dead transport cannot keep the parent blocked
    on output. Input, raw stdout/stderr, deadline and disposition remain sealed
    outside the candidate in a per-session evidence receipt. ``call`` remains
    the one-child wrapper. The private decomposition lets ``ReviewPipeline``
    start a second child before waiting for the first, without moving any
    mutable registry or process operation into a worker thread.
    """
    def __init__(self, *, spawn: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
                 signal_group: Any = None,
                 observe: Callable[[str, str, str], None] | None = None):
        if observe is not None and not callable(observe):
            raise TypeError("review_process_observer:callable_required")
        self._spawn, self._signal_group = spawn, signal_group
        self._observe = observe

    def _emit(self, event: str, operation: _ProcessOperation, message: str) -> None:
        # This is a trusted lifecycle observer, not a provider/model builder.
        if self._observe is not None:
            self._observe(event, operation.role, message)

    def _prepare(self, request: dict[str, Any], directory: Path, deadline: float,
                 *, role: str = "") -> _ProcessOperation:
        if type(deadline) not in (float, int) or isinstance(deadline, bool) or not math.isfinite(deadline):
            raise ReviewError("review_deadline_invalid")
        operation = _ProcessOperation(request, directory, deadline, role)
        directory.mkdir(mode=0o700, parents=True)
        if directory.is_symlink() or directory.parent.is_symlink():
            raise ReviewError("review_evidence_path_invalid")
        input_body = request.get("whole_input")
        if not isinstance(input_body, dict):
            raise ReviewError("review_input_reference_mismatch")
        operation.whole_bytes = canonical(input_body)
        atomic_write_text(directory / "whole-input.json", operation.whole_bytes.decode("utf-8"), encoding="utf-8")
        operation.request_file = directory / "request.json"
        atomic_write_text(operation.request_file, canonical(request).decode("utf-8"), encoding="utf-8")
        atomic_write_text(directory / "deadline", repr(deadline), encoding="ascii")
        home = directory / "home"
        home.mkdir(mode=0o700)
        return operation

    def _start(self, operation: _ProcessOperation) -> None:
        """Prepare captures and spawn/register one child, but never wait for it."""
        directory = operation.directory
        env = _review_child_environment(directory)
        command = [sys.executable, "-I", "-B", "-c",
                   "import sys; sys.path[:0]=" + repr(env["PYTHONPATH"].split(os.pathsep))
                   + "; from sqwidix.review_pipeline import _review_child_main; raise SystemExit(_review_child_main(sys.argv[1]))",
                   str(operation.request_file)]
        operation.out = _private_capture(directory, "stdout")
        operation.err = _private_capture(directory, "stderr")
        operation.process = self._spawn(command, stdin=subprocess.DEVNULL,
                                        stdout=operation.out, stderr=operation.err,
                                        env=env, shell=False, close_fds=True,
                                        start_new_session=(os.name == "posix"))
        operation.started = True
        operation.child = OwnedChild(operation.process, signal_group=self._signal_group)
        self._emit("start", operation, "complete")

    @staticmethod
    def _coerce_error(exc: BaseException) -> ReviewError:
        if isinstance(exc, ReviewError):
            return exc
        if isinstance(exc, subprocess.TimeoutExpired):
            return ReviewError("review_timeout")
        if isinstance(exc, (json.JSONDecodeError, UnicodeError)):
            return ReviewError("review_result_unreadable")
        if isinstance(exc, ToolError):
            return ReviewError("review_result_unreadable")
        if isinstance(exc, (OSError, TypeError, ValueError)):
            return ReviewError("review_process_failed")
        return ReviewError("reviewer_call_failed")

    @staticmethod
    def _close_captures(operation: _ProcessOperation) -> None:
        for stream in (operation.out, operation.err):
            if stream is not None and not stream.closed:
                stream.close()

    def _seal(self, operation: _ProcessOperation) -> None:
        """Drain exactly the owned group, then seal the same legacy receipt."""
        if operation.done and not self._needs_drain(operation):
            return
        directory = operation.directory
        process = operation.process
        child = operation.child
        termination = operation.termination
        try:
            if termination is not None and termination.termination_proof != "wait_exit_proof":
                # Retain exact ownership before any interruptible capture close.
                self._write_liveness(operation)
                if operation.error is None:
                    operation.error = ReviewError("termination_unconfirmed")
                    operation.reason = operation.error.code
            self._close_captures(operation)
            if process is not None and termination is None:
                try:
                    if child is not None and child.exited():
                        # The same group proof is required on exceptions,
                        # malformed results and all other early-return paths.
                        termination = child.terminate()
                    elif process.poll() is not None:
                        process.wait(timeout=0)
                        termination = _stop_owned_process(process)
                    else:
                        termination = _stop_owned_process(process)
                except (OSError, ReviewError, subprocess.SubprocessError, ChildProcessError):
                    termination = _ChildObservation("unknown", "termination_unconfirmed", process.pid)
                operation.termination = termination
            termination = operation.termination
            if termination is not None and termination.termination_proof != "wait_exit_proof":
                self._write_liveness(operation)
                if operation.error is None:
                    operation.error = ReviewError("termination_unconfirmed")
                    operation.reason = operation.error.code
            assert operation.request_file is not None
            self._receipt(directory, operation.request_file, operation.whole_bytes,
                          operation.reason, operation.termination)
        except BaseException as exc:
            # A receipt/close error cannot replace earlier process or ownership
            # evidence; in particular UNKNOWN remains termination_unconfirmed.
            if operation.error is None:
                operation.error = self._coerce_error(exc)
                operation.reason = operation.error.code
            if not isinstance(exc, Exception):
                try:
                    self._close_captures(operation)
                except Exception:
                    # Capture I/O must not replace the original parent control
                    # flow or the already retained termination/liveness truth.
                    pass
                raise
        finally:
            operation.done = True

    @staticmethod
    def _write_liveness(operation: _ProcessOperation) -> None:
        termination = operation.termination
        assert termination is not None and termination.termination_proof != "wait_exit_proof"
        child = operation.child
        process = operation.process
        pgid = child.pgid if child is not None else (
            process.pid if process is not None and type(process.pid) is int else termination.pid)
        atomic_write_text(operation.directory / "liveness.json", canonical({
            "format": "nextgen.review-liveness.v1", "state": "unknown", "reason": termination.reason,
            "pid": termination.pid, "pgid": pgid
        }).decode("utf-8"), encoding="utf-8")

    @staticmethod
    def _needs_drain(operation: _ProcessOperation) -> bool:
        return operation.process is not None and (
            operation.termination is None or operation.termination.termination_proof != "wait_exit_proof")

    def _fail(self, operation: _ProcessOperation, exc: BaseException) -> ReviewError:
        """Record a typed failure and immediately stop its owned process group."""
        if operation.done and not self._needs_drain(operation):
            if operation.error is None:
                operation.error = self._coerce_error(exc)
                operation.reason = operation.error.code
            return operation.error
        if not operation.done or operation.error is None:
            operation.error = self._coerce_error(exc)
            operation.reason = operation.error.code
        if operation.process is not None and (operation.termination is None or operation.done):
            previous = operation.termination
            try:
                if operation.child is not None:
                    observed = operation.child.terminate()
                else:
                    observed = _stop_owned_process(operation.process)
            except (OSError, ReviewError, subprocess.SubprocessError, ChildProcessError):
                observed = _ChildObservation(
                    "unknown", "termination_unconfirmed", operation.process.pid)
            # Only actual leader+PGID proof may replace a retained UNKNOWN.
            if previous is None or observed.termination_proof == "wait_exit_proof":
                operation.termination = observed
            if operation.termination.termination_proof != "wait_exit_proof":
                # UNKNOWN is never rewritten as an ordinary cancellation or as
                # confirmed cleanup. The receipt retains the exact live PID.
                operation.error = ReviewError("termination_unconfirmed")
                operation.reason = operation.error.code
        self._seal(operation)
        self._emit("monitor", operation, operation.reason)
        return operation.error

    def _cancel(self, operation: _ProcessOperation, reason: str = "review_cancelled") -> None:
        if not operation.done or self._needs_drain(operation):
            self._fail(operation, ReviewError(reason))

    def _poll(self, operation: _ProcessOperation, cancel: CancelToken) -> bool:
        """Nonblocking monitor/finalize step shared by one- and two-child paths."""
        if operation.done:
            return True
        try:
            process = operation.process
            child = operation.child
            if process is None or child is None or not operation.started:
                raise ReviewError("review_process_incomplete")
            if os.fstat(operation.out.fileno()).st_size > MAX_REVIEW_PROCESS_OUTPUT_BYTES \
                    or os.fstat(operation.err.fileno()).st_size > MAX_REVIEW_PROCESS_OUTPUT_BYTES:
                raise ReviewError("review_output_exceeded")
            if not child.exited():
                if cancel.is_set:
                    raise ReviewError("review_cancelled")
                if operation.deadline - time.monotonic() <= 0:
                    raise ReviewError("review_timeout")
                return False
            # A finished leader still owns its original PGID. Prove that group
            # empty before reading returned data; a peer keeps running meanwhile.
            operation.termination = child.terminate()
            if operation.termination.termination_proof != "wait_exit_proof":
                raise ReviewError("termination_unconfirmed")
            if cancel.is_set:
                raise ReviewError("review_cancelled")
            if process.returncode != 0:
                # An exited child's validated typed failure is process evidence,
                # not a fresh outbound call. Preserve it even if proof/reaping
                # consumed the parent deadline. Cancellation remains the owner
                # interrupt above; successful results still face that deadline.
                result = None
                try:
                    result = self._result(operation.directory)
                except ReviewError as exc:
                    if time.monotonic() >= operation.deadline:
                        raise ReviewError("review_timeout") from exc
                    raise
                kind = result.get("error", "")
                expired = time.monotonic() >= operation.deadline
                if kind == "ReviewError" and set(result) == {"format", "error", "code", "frames"} \
                        and type(result.get("code")) is str and IDENTITY.fullmatch(result["code"]) is not None:
                    # Only the child adapter's exact bounded error schema is a
                    # typed transport result; class-name/code lookalikes are not.
                    raise ReviewError(result["code"])
                if expired:
                    raise ReviewError("review_timeout")
                raise ReviewError("review_timeout" if kind == "TimeoutError" else "reviewer_call_failed")
            if time.monotonic() >= operation.deadline:
                raise ReviewError("review_timeout")
            result = self._result(operation.directory)
            if set(result) != {"format", "value"} or not isinstance(result.get("value"), dict):
                raise ReviewError("review_result_unreadable")
            operation.value = result["value"]
            operation.reason = "review_process_complete"
            self._seal(operation)
            self._emit("monitor", operation, operation.reason)
            if operation.error is None:
                self._emit("result", operation, "complete")
            return True
        except BaseException as exc:
            self._fail(operation, exc)
            if not isinstance(exc, Exception):
                raise
            return True

    def call(self, request: dict[str, Any], directory: Path, deadline: float,
             cancel: CancelToken) -> dict[str, Any]:
        operation = self._prepare(request, directory, deadline)
        try:
            self._start(operation)
            while not self._poll(operation, cancel):
                left = deadline - time.monotonic()
                if left > 0:
                    assert operation.child is not None
                    operation.child.wait(min(0.025, left))
        except BaseException as exc:
            self._fail(operation, exc)
            if not isinstance(exc, Exception):
                raise
        if operation.error is not None:
            raise operation.error
        if operation.value is None:
            raise ReviewError("review_process_incomplete")
        return operation.value

    @staticmethod
    def _result(directory: Path) -> dict[str, Any]:
        def reject_constant(_value: str) -> None:
            raise ReviewError("review_result_unreadable")

        try:
            raw, _digest, _info = safe_open_read_bytes(directory, "child-result.json",
                                                       max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
            result = json.loads(raw, parse_constant=reject_constant)
            if not isinstance(result, dict) or result.get("format") != "nextgen.review-child-return.v1":
                raise ReviewError("review_result_unreadable")
            return result
        except ReviewError:
            raise
        except (OSError, ToolError, UnicodeError, TypeError, ValueError) as exc:
            # Process.call() and _receipt() must observe the same typed parse
            # boundary. In particular, malformed JSON must not escape during
            # finally/receipt construction and become reviewer_call_failed.
            raise ReviewError("review_result_unreadable") from exc

    @staticmethod
    def _receipt(directory: Path, request_file: Path, whole_bytes: bytes, reason: str,
                 termination: _ChildObservation | None = None) -> None:
        """Seal only individually scanned bytes; never encode content first.

        Raw zero-trust process files remain private diagnostics, not review
        evidence. A redacted receipt has no reversible representation of them,
        nor a secret-bearing digest to promote into a public result delta.
        """
        directories = (directory, directory / "home")
        files = []
        redactions: dict[str, str] = {}
        for name in ("whole-input.json", "request.json", "deadline", "stdout", "stderr", "child-result.json", "liveness.json"):
            path = directory / name
            try:
                raw, _digest, info = safe_open_read_bytes(directory, name, max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
                if name in {"stdout", "stderr"} and len(raw) > MAX_REVIEW_PROCESS_OUTPUT_BYTES:
                    # The lifecycle already rejects these bytes solely for their
                    # size. They are unreviewable regardless of secret content;
                    # retain no reversible bytes or digest in the ordinary receipt.
                    # Every within-cap file still must pass the canonical scanner.
                    raise ReviewError("review_output_exceeded")
                _assert_reviewable_receipt_bytes(raw)
                if name == "child-result.json":
                    # The child's complete result is already compact public
                    # evidence; retain it separately without retaining another
                    # reversible full copy in the ordinary process receipt.
                    _result = ReviewProcess._result(directory)
                    assert_reviewable_bytes(canonical(_result))
                item = {"path": name, "state": "scanned_safe", "bytes": len(raw),
                        "sha256": sha_bytes(raw), "mode": stat.S_IMODE(info.st_mode)}
                if name != "child-result.json":
                    item["content_base64"] = base64.b64encode(raw).decode("ascii")
            except ReviewError as exc:
                # Count and mode preserve bounded lifecycle diagnostics, but no
                # content or digest survives a failed/recognized secret scan.
                item = {"path": name, "state": "redacted", "code": exc.code,
                        "bytes": len(raw), "mode": stat.S_IMODE(info.st_mode)}
                redactions[name] = exc.code
            except FileNotFoundError as exc:
                if name not in {"child-result.json", "liveness.json"}:
                    item = {"path": name, "state": "unreadable", "unreadable": type(exc).__name__}
                else:
                    continue
            except (OSError, ToolError) as exc:
                if name in {"child-result.json", "liveness.json"} and not os.path.lexists(path):
                    continue
                item = {"path": name, "state": "unreadable", "unreadable": type(exc).__name__}
            files.append(item)
        evidence_state = "redacted" if redactions else (
            "unreadable" if any(item["state"] == "unreadable" for item in files) else "scanned_safe")
        request = {"path": str(request_file), "whole_input_sha256": sha_bytes(whole_bytes), "files": files,
                   "format": "nextgen.review-process-receipt.v1", "reason": reason,
                   "evidence_state": evidence_state, "redactions": redactions,
                   "termination": None if termination is None else asdict(termination)}
        atomic_write_text(directory / "process-receipt.json", canonical(request).decode("utf-8"), encoding="utf-8")
        for path in directories:
            path.chmod(0o500)


@dataclass(frozen=True)
class TrustedCheck:
    check_id: str
    argv: tuple[str, ...]
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        safe_id(self.check_id, "check_id")
        if type(self.argv) is not tuple or not self.argv or any(not isinstance(arg, str) or not arg for arg in self.argv) \
                or not Path(self.argv[0]).is_absolute():
            raise ValueError("check_argv:invalid")
        if type(self.timeout_s) not in (float, int) or not 0 < self.timeout_s <= 3600:
            raise ValueError("check_timeout:invalid")


@dataclass(frozen=True)
class ReviewSpec:
    request_id: str
    parent_correlation_id: str
    state_root: Path
    technical: ReviewerProfile
    client: ReviewerProfile
    required_checks: tuple[TrustedCheck, ...]
    budget: Budget = Budget(seconds=30.0, steps=2, cycles=1)
    reviewer_adapter: str = ""
    runtime_config_ref: str = ""

    def __post_init__(self) -> None:
        safe_id(self.request_id, "request_id")
        safe_id(self.parent_correlation_id, "parent_correlation_id")
        if self.technical.view != "technical" or self.client.view != "client" \
                or self.technical.profile_id == self.client.profile_id:
            raise ValueError("two_configured_profiles:required")
        if type(self.required_checks) is not tuple or not self.required_checks:
            raise ValueError("required_checks:nonempty")
        ids = [item.check_id for item in self.required_checks]
        if len(ids) != len(set(ids)) or type(self.budget) is not Budget:
            raise ValueError("review_configuration:invalid")
        if not isinstance(self.state_root, Path):
            try:
                self_state = Path(self.state_root)
            except (TypeError, ValueError) as exc:
                raise ValueError("state_root:invalid") from exc
            object.__setattr__(self, "state_root", self_state)
        if not self.state_root.is_absolute() or self.state_root.is_symlink():
            raise ValueError("state_root:invalid")
        if not isinstance(self.reviewer_adapter, str) or not isinstance(self.runtime_config_ref, str):
            raise ValueError("reviewer_adapter:invalid")
        if self.reviewer_adapter and re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*",
                self.reviewer_adapter) is None:
            raise ValueError("reviewer_adapter:invalid")
        if self.runtime_config_ref and not Path(self.runtime_config_ref).is_absolute():
            raise ValueError("runtime_config_ref:invalid")

    @property
    def reviewers_sha256(self) -> str:
        return sha_bytes(canonical([profile.as_dict() for profile in self.profiles]))

    def as_dict(self) -> dict[str, Any]:
        return {"format": "nextgen.review-request.v1", "request_id": self.request_id,
                "parent_correlation_id": self.parent_correlation_id, "state_root": str(self.state_root),
                "technical": self.technical.as_dict(), "client": self.client.as_dict(),
                "required_checks": [{"check_id": item.check_id, "argv": list(item.argv), "timeout_s": item.timeout_s}
                                    for item in self.required_checks], "budget": asdict(self.budget),
                "reviewer_adapter": self.reviewer_adapter, "runtime_config_ref": self.runtime_config_ref,
                "reviewers_sha256": self.reviewers_sha256}

    @classmethod
    def parse(cls, value: Any) -> ReviewSpec:
        obj = mapping(value, {"format", "request_id", "parent_correlation_id", "state_root", "technical", "client",
                              "required_checks", "budget", "reviewer_adapter", "runtime_config_ref", "reviewers_sha256"},
                      "review_request")
        if obj["format"] != "nextgen.review-request.v1" or not isinstance(obj["required_checks"], list):
            raise ReviewError("review_request_format")
        checks = tuple(TrustedCheck(item["check_id"], tuple(item["argv"]), item["timeout_s"])
                       for item in obj["required_checks"] if isinstance(item, dict))
        spec = cls(obj["request_id"], obj["parent_correlation_id"], obj["state_root"],
                   ReviewerProfile.parse(obj["technical"]), ReviewerProfile.parse(obj["client"]), checks,
                   Budget(**obj["budget"]), obj["reviewer_adapter"], obj["runtime_config_ref"])
        if spec.reviewers_sha256 != obj["reviewers_sha256"]:
            raise ReviewError("reviewer_route_binding")
        return spec

    @property
    def profiles(self) -> tuple[ReviewerProfile, ReviewerProfile]:
        return (self.technical, self.client)


@dataclass(frozen=True)
class RouteReply:
    """Observed trusted route response; independent of model self-description."""

    reply: ModelReply
    provider_identity: str
    model_identity: str
    fallback_identities: tuple[RouteIdentity, ...] = ()

    def __post_init__(self) -> None:
        RouteIdentity(self.provider_identity, self.model_identity)
        if type(self.fallback_identities) is not tuple \
                or any(type(item) is not RouteIdentity for item in self.fallback_identities):
            raise ReviewError("route_identity_invalid")


class ReviewerGateway(Protocol):
    def available(self, profile: ReviewerProfile) -> bool: ...

    def complete(self, profile: ReviewerProfile, messages: list[dict[str, str]], *,
                 remaining_seconds: float) -> RouteReply: """The trusted adapter must enforce this seconds budget."""


@dataclass(frozen=True)
class ReviewCall:
    profile: ReviewerProfile
    view: str
    read: ReadSnapshot
    checks: tuple[CheckObservation, ...]
    required_checks: tuple[str, ...]
    session_id: str
    parent_correlation_id: str
    correlation_id: str
    remaining_seconds: float


def _assert_observed_route(profile: ReviewerProfile, provider: str, model: str,
                           fallbacks: Sequence[RouteIdentity]) -> None:
    """The trusted adapter must observe a configured primary or explicit fallback."""
    observed = RouteIdentity(provider, model)
    if observed not in profile.routes or any(route not in profile.fallback_routes for route in fallbacks):
        raise ReviewError("model_identity_mismatch")
    primary = RouteIdentity(profile.provider_identity, profile.model_identity)
    if observed != primary and observed not in fallbacks:
        # A currently configured fallback is not enough: the trusted adapter
        # must also identify that fallback among the routes actually observed.
        raise ReviewError("model_identity_mismatch")


def _read_process_receipt(directory: Path, read: ReadSnapshot, *,
                          kind: str, session_id: str = "", require_result: bool = False) -> tuple[Path, str]:
    """Reopen exact child framing without trusting redacted or unreadable rows."""
    try:
        path = directory / "process-receipt.json"
        raw, _digest, _info = safe_open_read_bytes(directory, path.name, max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
        _assert_reviewable_receipt_bytes(raw)
        proof = json.loads(raw)
        reason = proof.get("reason") if isinstance(proof, dict) else None
        if not isinstance(proof, dict) or proof.get("format") != "nextgen.review-process-receipt.v1" \
                or proof.get("path") != str(directory / "request.json") \
                or not isinstance(reason, str) or IDENTITY.fullmatch(reason) is None:
            raise ReviewError("review_process_receipt_mismatch")
        whole, _digest, _info = safe_open_read_bytes(directory, "whole-input.json", max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
        input_body = json.loads(whole)
        if sha_bytes(whole) != proof["whole_input_sha256"] or not isinstance(input_body, dict) \
                or input_body.get("format") != "nextgen.review-whole-input.v1" \
                or input_body.get("body") != read.body or input_body.get("tail") != read.tail \
                or input_body.get("body_sha256") != read.body_sha256 \
                or input_body.get("tail_sha256") != read.tail_sha256 or input_body.get("input_sha256") != read.input_sha256:
            raise ReviewError("review_process_input_mismatch")
        request_raw, _digest, _info = safe_open_read_bytes(directory, "request.json", max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
        request = json.loads(request_raw)
        deadline_raw = safe_open_read_bytes(directory, "deadline", max_bytes=128)[0]
        deadline = float(deadline_raw)
        if not isinstance(request, dict) or request.get("format") != "nextgen.review-child.v1" \
                or request.get("kind") != kind or request.get("whole_input") != input_body \
                or request.get("deadline") != deadline or type(deadline) not in (float, int) or not math.isfinite(deadline):
            raise ReviewError("review_process_receipt_mismatch")
        if kind == "review" and directory.name != session_id:
            raise ReviewError("review_process_session_mismatch")
        if kind == "repair" and directory.name != "repair-" + read.candidate.candidate_sha:
            raise ReviewError("review_process_session_mismatch")
        files = proof.get("files")
        if not isinstance(files, list) or not isinstance(proof.get("redactions"), dict):
            raise ReviewError("review_process_receipt_mismatch")
        mandatory = {"whole-input.json", "request.json", "deadline", "stdout", "stderr"}
        allowed = mandatory | {"child-result.json", "liveness.json"}
        names = set()
        redactions: dict[str, str] = {}
        unreadable = False
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise ReviewError("review_process_receipt_mismatch")
            name = item["path"]
            if name not in allowed or name in names or not isinstance(item.get("state"), str):
                raise ReviewError("review_process_receipt_mismatch")
            names.add(name)
            state = item["state"]
            if state not in {"scanned_safe", "redacted", "unreadable"}:
                raise ReviewError("review_process_receipt_mismatch")
            content_keys = (set() if state == "scanned_safe" and name == "child-result.json" else {"content_base64"}) \
                if state == "scanned_safe" else set()
            if state == "scanned_safe" \
                    and set(item) != {"path", "state", "bytes", "sha256", "mode"} | content_keys:
                raise ReviewError("review_process_receipt_mismatch")
            if state == "redacted":
                if set(item) != {"path", "state", "code", "bytes", "mode"} \
                        or not isinstance(item["code"], str) or IDENTITY.fullmatch(item["code"]) is None \
                        or type(item["bytes"]) is not int or item["bytes"] < 0 \
                        or type(item["mode"]) is not int or item["mode"] < 0:
                    raise ReviewError("review_process_receipt_mismatch")
                redactions[name] = item["code"]
                continue
            if state == "unreadable":
                if set(item) != {"path", "state", "unreadable"} or type(item["unreadable"]) is not str \
                        or IDENTITY.fullmatch(item["unreadable"]) is None:
                    raise ReviewError("review_process_receipt_mismatch")
                unreadable = True
                continue
            if type(item.get("bytes")) is not int:
                raise ReviewError("review_process_receipt_mismatch")
            current, _digest, info = safe_open_read_bytes(directory, name, max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
            _assert_reviewable_receipt_bytes(current)
            if "content_base64" in item and base64.b64decode(item["content_base64"], validate=True) != current:
                raise ReviewError("review_process_receipt_mismatch")
            if len(current) != item["bytes"] or sha_bytes(current) != item["sha256"] \
                    or type(item["mode"]) is not int or item["mode"] != stat.S_IMODE(info.st_mode):
                raise ReviewError("review_process_receipt_mismatch")
            if name == "child-result.json":
                _assert_reviewable_receipt_bytes(canonical(ReviewProcess._result(directory)))
        if names < mandatory or redactions != proof["redactions"] \
                or require_result and "child-result.json" not in names:
            raise ReviewError("review_process_receipt_mismatch")
        expected_state = "redacted" if redactions else "unreadable" if unreadable else "scanned_safe"
        if proof.get("evidence_state") != expected_state:
            raise ReviewError("review_process_receipt_mismatch")
        termination = proof.get("termination")
        if not isinstance(termination, dict) or set(termination) != {"termination_proof", "reason", "pid"} \
                or termination.get("termination_proof") != "wait_exit_proof" \
                or type(termination.get("pid")) is not int or termination["pid"] <= 1:
            raise ReviewError("review_process_exit_unconfirmed")
        if redactions:
            raise ReviewError(next(iter(redactions.values())))
        if unreadable:
            raise ReviewError("review_process_evidence_unreadable")
        if reason != "review_process_complete":
            raise ReviewError(reason)
        return path, sha_bytes(raw)
    except ReviewError:
        raise
    except (OSError, ToolError, ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise ReviewError("review_process_receipt_mismatch") from exc






_REVIEW_TRUNCATED_FINISH_REASONS = frozenset({"length", "model_max", "tool_calls"})
# Only this reviewer boundary rejects unrecognized terminal labels. Existing
# producer handling for every other finish label remains deliberately unchanged.
_REVIEW_RECOGNIZED_FINISH_REASONS = _REVIEW_TRUNCATED_FINISH_REASONS | frozenset({
    "stop", "safety", "recitation", "content_filter", "blocklist",
})


class SessionReviewer:
    """One ``ReviewerSession`` per call; its short diff summary is not this API."""

    def __init__(self, gateway: ReviewerGateway):
        self.gateway = gateway

    def __call__(self, call: ReviewCall) -> ReviewDecision:
        review_started = time.monotonic()
        if not self.gateway.available(call.profile):
            raise ReviewError("profile_unavailable")
        profile = call.profile
        read = call.read
        payload = {"review_input": json.loads(read.render(call.required_checks, profile.view)),
                   "trusted_check_evidence": [item.as_dict() for item in call.checks],
                   "note": "Check evidence is a trusted observation. Whole candidate/diff and builder report, original body and tail are above. Do not manufacture references."}
        message = {"role": "user", "content": canonical(payload).decode("utf-8")}
        raw: list[dict[str, Any]] = []

        def complete(*, messages: list[dict[str, str]], allowed_tools: frozenset[str], read_only: bool) -> str:
            from .safety import READ_ONLY_TOOLS
            if read_only is not True or allowed_tools != READ_ONLY_TOOLS or len(messages) != 2:
                raise ReviewError("reviewer_not_read_only")
            # ReviewerSession's rendered Goal is a short summary. The adapter
            # constructs fresh model-only messages carrying the full immutable
            # body+tail, never relying on that lossy delivery description.
            complete_messages = [dict(messages[0]), {"role": "user", "content": canonical(payload).decode("utf-8")}]
            seconds_left = call.remaining_seconds - (time.monotonic() - review_started)
            if seconds_left <= 0:
                raise ReviewError("review_timeout")
            observed = self.gateway.complete(profile, complete_messages, remaining_seconds=seconds_left)
            if not isinstance(observed, RouteReply):
                raise ReviewError("route_identity_missing")
            observed_route = RouteIdentity(observed.provider_identity, observed.model_identity)
            _assert_observed_route(profile, observed.provider_identity, observed.model_identity,
                                   observed.fallback_identities)
            finish_reason = observed.reply.finish_reason
            if finish_reason in _REVIEW_TRUNCATED_FINISH_REASONS:
                raise ReviewError("review_output_truncated")
            if isinstance(finish_reason, str) and finish_reason \
                    and finish_reason not in _REVIEW_RECOGNIZED_FINISH_REASONS:
                raise ReviewError("review_output_finish_unknown")
            self._route = observed
            # ``parse_findings_envelope`` deliberately has a lossy legacy
            # non-JSON fallback. Typed review evidence cannot use that path.
            def one_object(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ReviewError("review_output_malformed")
                    result[key] = value
                return result

            def invalid_constant(_value):
                raise ReviewError("review_output_malformed")

            try:
                parsed = json.loads(observed.reply.text, object_pairs_hook=one_object, parse_constant=invalid_constant)
            except (ValueError, TypeError, RecursionError) as exc:
                raise ReviewError("review_output_malformed") from exc
            if not isinstance(parsed, dict) or parsed.get("schema_version") != 1:
                raise ReviewError("review_output_malformed")
            raw.append(parsed)
            return parsed

        # A configured profile is a fresh read-only session, not an independent
        # provider claim. Only the callback carries the complete immutable input.
        self._route = None
        session = ReviewerSession(workspace=Path(read.candidate.candidate_path), model=complete)
        result = session.run(goal=canonical(payload).decode("utf-8"),
                             changed_files=[str(entry["path"]) for entry in read.candidate.files],
                             diff_summary="Full immutable input is in Goal; this summary is not evidence.")
        if result.read_only is not True or result.isolated_messages_count != 2:
            raise ReviewError("reviewer_not_read_only")
        if call.correlation_id != call.parent_correlation_id or not call.session_id:
            raise ReviewError("review_identity_mismatch")
        opinion = raw[0] if len(raw) == 1 else None
        if not isinstance(opinion, Mapping) or opinion.get("schema") != SCHEMA or opinion.get("read_only") is not True:
            raise ReviewError("review_output_malformed")
        for name, value in (("candidate_sha", read.candidate.candidate_sha), ("input_sha256", read.input_sha256),
                            ("body_sha256", read.body_sha256), ("tail_sha256", read.tail_sha256),
                            ("whole_body_read", True), ("tail_read", read.tail is not None),
                            ("checks_run", list(call.required_checks)), ("view", profile.view)):
            if opinion.get(name) != value:
                raise ReviewError("review_input_reference_mismatch")
        findings: list[Finding] = []
        for item in result.envelope.findings:
            severity = "repair" if item.severity in {"critical", "high", "medium", "low"} else "info"
            if item.source_role == "owner" or "owner-decision-required" in result.envelope.recommendations:
                severity = "owner"
            if severity != "owner" and severity == "repair" and not item.evidence:
                raise ReviewError("unsupported_finding")
            findings.append(Finding(kind=item.category, severity=severity, code=item.finding_id,
                                    evidence=(item.evidence,) if item.evidence else (),
                                    repair_instruction=item.suggested_fix or ""))
        if result.verdict == "pass" and any(item.severity == "repair" for item in findings):
            raise ReviewError("contradictory_review")
        if result.verdict == "fail" and not findings:
            raise ReviewError("empty_reject")
        route = getattr(self, "_route", None)
        if not isinstance(route, RouteReply):
            raise ReviewError("route_identity_missing")
        return ReviewDecision(schema=SCHEMA, review_id=call.session_id + "-decision", session_id=call.session_id,
                              parent_correlation_id=call.parent_correlation_id, candidate_sha=read.candidate.candidate_sha,
                              input_sha256=read.input_sha256, body_sha256=read.body_sha256, tail_sha256=read.tail_sha256,
                              view=profile.view, provider_identity=route.provider_identity, model_identity=route.model_identity,
                              fallback_identities=tuple(route.fallback_identities), whole_body_read=True,
                              tail_read=read.tail is not None, checks_run=tuple(opinion["checks_run"]), checks=call.checks,
                              findings=tuple(findings), verdict=result.verdict, observed_at=time.time())


@dataclass(frozen=True)
class VerificationEvidence:
    checks: tuple[CheckObservation, ...]
    outcomes: tuple[VerificationOutcome, ...]
    receipt_path: str
    receipt_sha256: str
    policy_sha256: str


def _review_spec_binding(spec: ReviewSpec) -> dict[str, Any]:
    """Non-secret configuration identity covered by every trusted receipt."""
    return {"request_id": spec.request_id, "parent_correlation_id": spec.parent_correlation_id,
            "profiles": [profile.as_dict() for profile in spec.profiles],
            "reviewers_sha256": spec.reviewers_sha256,
            "required_checks": [{"check_id": item.check_id, "argv": list(item.argv), "timeout_s": item.timeout_s}
                                for item in spec.required_checks]}


@dataclass(frozen=True)
class RepairRequest:
    original: ReviewArtifact
    current: ReviewArtifact
    reasons: tuple[str, ...]
    instructions: tuple[str, ...]
    remaining_seconds: float
    # A writable mount root supplied by the parent. The output itself remains
    # untrusted until mounted and reopened by the trusting supervisor.
    artifacts_root: Path = Path()


def _reconstruct_repair_result(value: Any, output_root: Path) -> ReviewArtifact:
    """Reopen untrusted child output inside this attempt's delegated mount.

    A path or declaration cannot promote arbitrary pickle bytes into evidence.
    Mounting, candidate ancestry and original/tail bindings are repeated here
    in the supervisor; the child's earlier validation is not a substitute.
    """
    try:
        if not isinstance(value, dict) or set(value) != {"format", "artifact_ref", "declaration"} \
                or value["format"] != "nextgen.repair-result.v1":
            raise ReviewError("repair_result_unreadable")
        declaration = value["declaration"]
        reference = value["artifact_ref"]
        if not isinstance(reference, str) or not reference or not isinstance(declaration, dict) \
                or set(declaration) != {"candidate_sha", "body_sha256", "tail_sha256", "input_sha256"}:
            raise ReviewError("repair_result_unreadable")
        artifact = ReviewArtifact.mount(output_root, Path(reference))
        # Re-open independently from the local mount. ``__init__`` computes body
        # hashes; ``validated_read`` rechecks candidate/current git objects,
        # complete bytes, ignored files, permissions and repair ancestry.
        reopened = ReviewArtifact(artifact.path)
        view = reopened.validated_read()
        if reopened.input_sha256 != view.input_sha256 \
                or reopened.body_bytes != canonical(view.body) \
                or (view.tail is not None and reopened.tail_bytes != canonical(view.tail)) \
                or declaration != {"candidate_sha": view.candidate.candidate_sha,
                                   "body_sha256": view.body_sha256, "tail_sha256": view.tail_sha256,
                                   "input_sha256": view.input_sha256}:
            raise ReviewError("repair_result_binding_mismatch")
        return reopened
    except (PermissionError, OSError, ToolError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, ReviewError):
            raise
        raise ReviewError("repair_artifact_mount_unreadable") from exc


@dataclass
class _ReviewInvocation:
    """One parent-reserved logical review and its immutable child inputs."""

    spec: ReviewSpec
    profile: ReviewerProfile
    read: ReadSnapshot
    evidence: VerificationEvidence
    call: ReviewCall
    claim: Path
    process_deadline: float
    deadline: float
    token: CancelToken
    directory: Path
    request: dict[str, Any]
    operation: _ProcessOperation | None = None


class ReviewPipeline:
    """Durable bounded review, optional one-shot bounded repair, and full re-review."""

    def __init__(self, reviewer: Callable[[ReviewCall], ReviewDecision] | SessionReviewer, *,
                 clock: Callable[[], float] = time.monotonic, id_factory: Callable[[], str] = new_session_id,
                 cancel: CancelToken | None = None, process: ReviewProcess | None = None):
        if not callable(reviewer) or (cancel is not None and not isinstance(cancel, CancelToken)):
            raise TypeError("reviewer:callable_required")
        self._reviewer = reviewer
        self._clock = clock
        self._id = id_factory
        self._cancel = cancel
        self._process = process or ReviewProcess()

    @property
    def escalator_invoked(self) -> bool:
        # Observed by tests to ensure this is not an unused sidecar-only library.
        return getattr(self, "_escalator_invoked", False)

    def _result_path(self, spec: ReviewSpec) -> Path:
        return spec.state_root / spec.request_id / f"{spec.request_id}.json"

    def _nonpass(self, spec: ReviewSpec, artifact: ReviewArtifact, status: Status, reasons: Sequence[str],
                 attempts: Sequence[ReviewAttempt], budget: BudgetObservation | None = None) -> PipelineResult:
        started = getattr(self, "_review_started", self._clock())
        try:
            view = artifact.validated_read()
            candidate, input_sha = view.candidate.candidate_sha, view.input_sha256
            artifact_ref = str(artifact.path)
        except ReviewError as exc:
            # Missing/truncated/mutated inputs never fall back to a cached hash.
            candidate, input_sha, artifact_ref, status = "", "", "", "inconclusive"
            reasons = [*reasons, exc.code]
        used_steps = getattr(self, "_steps_used", 0)
        used_cycles = getattr(self, "_cycles_used", 0)
        observation = BudgetObservation(
            allocated_seconds=spec.budget.seconds,
            remaining_seconds=max(0.0, spec.budget.seconds - (self._clock() - started)),
            allocated_cycles=spec.budget.cycles,
            remaining_cycles=max(0, spec.budget.cycles - used_cycles),
            steps_reported=used_steps,
            remaining_steps=max(0, spec.budget.steps - used_steps),
            stop_reason=reasons[0] if reasons else status,
        ) if budget is None else budget
        result = PipelineResult(request_id=spec.request_id, status=status, candidate_sha=candidate,
                                input_sha256=input_sha, reasons=tuple(dict.fromkeys(reasons)), attempts=tuple(attempts),
                                artifact_ref=artifact_ref, budget=observation)
        self._budget = observation
        persist_result(spec.state_root / spec.request_id, result)
        return result

    def _verify(self, spec: ReviewSpec, view: ReadSnapshot, deadline: float, token: CancelToken) -> VerificationEvidence:
        root = Path(view.candidate.candidate_path)
        if not root.is_dir() or not view.candidate.read_only:
            raise ReviewError("candidate_not_read_only")
        checks = []
        allowlist = {item.check_id: item.argv for item in spec.required_checks}
        digest = compute_allowlist_sha256(allowlist)
        runner = VerificationRunner(root, VerificationPolicy(allowlist, digest),
                                    artifacts_dir=spec.state_root / spec.request_id / "verifier-artifacts",
                                    trusted_sha256=digest, permission_mode="auto",
                                    waiting_plan=False, timeout_s=max(0.001, deadline - self._clock()),
                                    rerun_flaky=False, cancel=token, use_systemd_scope=False)
        outcomes = []
        for item in spec.required_checks:
            remaining = deadline - self._clock()
            if remaining <= 0 or token.is_set:
                raise ReviewError("review_deadline")
            before = self._clock()
            runner.timeout_s = min(item.timeout_s, remaining)
            try:
                outcome = runner.run(item.check_id)
            except (OSError, ToolError, subprocess.SubprocessError) as exc:
                raise ReviewError("verification_failed_to_execute") from exc
            elapsed = max(0.0, self._clock() - before)
            outcomes.append(outcome)
            ok = outcome.status == "pass" and outcome.exit_code == 0
            checks.append(CheckObservation(check_id=item.check_id,
                                           exit_code=-1 if outcome.exit_code is None else outcome.exit_code,
                                           ok=ok, status="timeout" if outcome.status == "timeout" else "done" if ok else "error",
                                           elapsed_s=elapsed, timed_out=outcome.status == "timeout",
                                           detail=outcome.artifact_id))
        proof = {"format": "nextgen.verification-evidence.v1", "request_id": spec.request_id,
                 "candidate_sha": view.candidate.candidate_sha, "input_sha256": view.input_sha256,
                 "checks": [item.as_dict() for item in checks], "outcomes": [item.to_evidence_dict() for item in outcomes],
                 "allowlist": allowlist, "policy_sha256": digest, "tool": "VerificationRunner.run",
                 "review_spec": _review_spec_binding(spec),
                 "raw_output": "bounded_by_VerificationRunner; see its owned artifact receipts"}
        raw = canonical(proof)
        directory = spec.state_root / spec.request_id / "verification"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / f"{sha_bytes(raw)}.json"
        atomic_write_text(path, raw.decode("utf-8"), encoding="utf-8")
        return VerificationEvidence(tuple(checks), tuple(outcomes), str(path), sha_bytes(raw), digest)

    def _claim_session(self, spec: ReviewSpec, input_sha: str, session_id: str) -> Path:
        safe_id(session_id, "review_session_id")
        directory = spec.state_root / spec.request_id / "sessions"
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        path = directory / f"{session_id}.json"
        try:
            with path.open("xb") as stream:
                stream.write(canonical({"state": "pending", "input_sha256": input_sha, "correlation": spec.parent_correlation_id}))
                stream.flush()
                import os
                os.fsync(stream.fileno())
        except FileExistsError as exc:
            raise ReviewError("duplicate_review_session") from exc
        return path

    def _begin_one(self, spec: ReviewSpec, profile: ReviewerProfile, read: ReadSnapshot,
                   evidence: VerificationEvidence, deadline: float, token: CancelToken,
                   *, process_deadline: float | None = None) -> _ReviewInvocation:
        """Reserve one logical step/session in the sole parent owner thread."""
        remaining = deadline - self._clock()
        if remaining <= 0 or token.is_set:
            raise ReviewError("review_cancelled" if token.is_set else "review_deadline")
        session_id = self._id()
        claim = self._claim_session(spec, read.input_sha256, session_id)
        call = ReviewCall(profile=profile, view=profile.view, read=read, checks=evidence.checks,
                          required_checks=tuple(item.check_id for item in spec.required_checks),
                          session_id=session_id, parent_correlation_id=spec.parent_correlation_id,
                          correlation_id=spec.parent_correlation_id, remaining_seconds=remaining)
        directory = spec.state_root / spec.request_id / "processes" / session_id
        invocation = _ReviewInvocation(
            spec, profile, read, evidence, call, claim,
            time.monotonic() + max(0.0, remaining) if process_deadline is None else process_deadline,
            deadline, token, directory, {})
        try:
            self._steps_used = getattr(self, "_steps_used", 0) + 1
            if self._steps_used > spec.budget.steps:
                raise ReviewError("review_step_budget_exhausted")
            import pickle
            try:
                reviewer = base64.b64encode(pickle.dumps(self._reviewer)).decode("ascii")
                encoded_call = base64.b64encode(pickle.dumps(call)).decode("ascii")
            except (pickle.PickleError, AttributeError, TypeError, ValueError, RecursionError) as exc:
                raise ReviewError("reviewer_adapter_not_serializable") from exc
            invocation.request = {"format": "nextgen.review-child.v1", "kind": "review",
                                  "deadline": invocation.process_deadline,
                                  "callable": encoded_call, "reviewer": reviewer,
                                  "whole_input": {"format": "nextgen.review-whole-input.v1", "body": read.body,
                                                  "tail": read.tail, "body_sha256": read.body_sha256,
                                                  "tail_sha256": read.tail_sha256, "input_sha256": read.input_sha256,
                                                  "input": read.render(call.required_checks, profile.view)}}
            return invocation
        except Exception as exc:
            error = self._fail_one(invocation, exc)
            if error is exc:
                raise
            raise error from exc

    def _fail_one(self, invocation: _ReviewInvocation, exc: Exception) -> ReviewError:
        """Seal the actual logical-session failure; never invent a child/PID."""
        call = invocation.call
        if isinstance(exc, ReviewError):
            error = exc
        else:
            diagnostic = {"exception": type(exc).__name__,
                          "frames": [{"source": Path(str(frame.filename)).name, "function": frame.name, "line": frame.lineno}
                                     for frame in traceback.extract_tb(exc.__traceback__) if Path(str(frame.filename)).name in
                                      {"review_pipeline.py", "reviewer.py", "nextgen_review_artifact.py", "nextgen_review_models.py"}]}
            atomic_write_text(invocation.spec.state_root / invocation.spec.request_id / (call.session_id + ".diagnostic"),
                              canonical(diagnostic).decode("utf-8"), encoding="utf-8")
            error = ReviewError("review_timeout" if isinstance(exc, TimeoutError) else "reviewer_call_failed")
        if invocation.claim.exists():
            try:
                data = json.loads(invocation.claim.read_text(encoding="utf-8"))
                data["state"] = "failed"
                data["reason"] = error.code
                process_receipt = invocation.directory / "process-receipt.json"
                if process_receipt.is_file():
                    data["process_receipt"] = str(process_receipt)
                    data["process_receipt_sha256"] = sha_bytes(safe_open_read_bytes(
                        process_receipt.parent, process_receipt.name, max_bytes=MAX_REVIEW_EVIDENCE_BYTES)[0])
                atomic_write_text(invocation.claim, canonical(data).decode("utf-8"), encoding="utf-8")
            except (OSError, ValueError) as persistence_error:
                raise ReviewError("review_session_evidence_unwritable") from persistence_error
        return error

    def _finish_one(self, invocation: _ReviewInvocation, output: Any) -> ReviewDecision:
        """Apply every pre-existing typed decision and receipt binding check."""
        spec, profile, read = invocation.spec, invocation.profile, invocation.read
        evidence, call = invocation.evidence, invocation.call
        session_id = call.session_id
        if not isinstance(output, dict) or set(output) != {"format", "decision"} \
                or output.get("format") != "nextgen.review-child-result.v1":
            raise ReviewError("review_result_unreadable")
        decision = ReviewDecision.parse(output["decision"])
        assert_reviewable_bytes(canonical(output))
        if invocation.operation is not None and invocation.operation.error is not None:
            raise invocation.operation.error
        # The token/deadline checks below remain in the sole parent owner. No
        # finish-time ordering changes role identity or refreshes the allocation.
        if invocation.token.is_set:
            raise ReviewError("review_cancelled")
        if invocation.deadline - self._clock() <= 0 or time.monotonic() >= invocation.process_deadline:
            raise ReviewError("review_timeout")
        now = time.time()
        if not isinstance(decision, ReviewDecision) or decision.view != profile.view \
                or decision.candidate_sha != read.candidate.candidate_sha or decision.input_sha256 != read.input_sha256 \
                or decision.body_sha256 != read.body_sha256 or decision.tail_sha256 != read.tail_sha256 \
                or decision.session_id != session_id or decision.review_id != session_id + "-decision" \
                or decision.parent_correlation_id != call.parent_correlation_id \
                or not decision.whole_body_read or decision.tail_read != (read.tail is not None):
            raise ReviewError("decision_schema_or_reference")
        _assert_observed_route(profile, decision.provider_identity, decision.model_identity,
                               decision.fallback_identities)
        if not math.isfinite(decision.observed_at) \
                or now - decision.observed_at < -60 or now - decision.observed_at > call.remaining_seconds + 60:
            raise ReviewError("stale_decision_timestamp")
        if set(decision.checks_run) != set(call.required_checks):
            raise ReviewError("check_ids_missing")
        claimed = {item.check_id: item for item in decision.checks}
        actual = {item.check_id: item for item in evidence.checks}
        for check_id, actual_check in actual.items():
            got = claimed.get(check_id)
            # Command ID actually executed, success and exit code are not
            # negotiable; elapsed carries the runner's measured value.
            if got is None or (got.exit_code, got.ok, got.status, got.timed_out) != (
                    actual_check.exit_code, actual_check.ok, actual_check.status, actual_check.timed_out):
                raise ReviewError("check_evidence_mismatch")
        if len({item.code for item in decision.findings}) != len(decision.findings):
            raise ReviewError("duplicate_finding")
        for finding in decision.findings:
            if finding.severity == "repair" and (not finding.evidence or not finding.repair_instruction.strip()):
                raise ReviewError("unsupported_repair_claim")
        if any(not check.ok for check in evidence.checks) and not decision.rejected:
            raise ReviewError("failing_check_claimed_pass")
        process_claim = {"state": "complete", "decision": decision.as_dict(),
                         "verification_receipt": evidence.receipt_path,
                         "verification_receipt_sha256": evidence.receipt_sha256}
        receipt_path, receipt_sha = _read_process_receipt(
            invocation.directory, read, kind="review", session_id=session_id, require_result=True)
        process_claim["process_receipt"] = str(receipt_path)
        process_claim["process_receipt_sha256"] = receipt_sha
        atomic_write_text(invocation.claim, canonical(process_claim).decode("utf-8"), encoding="utf-8")
        return decision

    def _one(self, spec: ReviewSpec, profile: ReviewerProfile, read: ReadSnapshot,
             evidence: VerificationEvidence, deadline: float, token: CancelToken) -> ReviewDecision:
        invocation = self._begin_one(spec, profile, read, evidence, deadline, token)
        # Retain the nominal public one-child compatibility path. Pair callers
        # instead pass ``pipeline._review_pair`` explicitly to ``review``.
        try:
            output = self._process.call(invocation.request, invocation.directory,
                                        invocation.process_deadline, token)
            return self._finish_one(invocation, output)
        except Exception as exc:
            error = self._fail_one(invocation, exc)
            if error is exc:
                raise
            raise error from exc

    def _review_pair(self, spec: ReviewSpec, read: ReadSnapshot,
                     evidence: VerificationEvidence, deadline: float,
                     token: CancelToken) -> tuple[dict[str, ReviewDecision], list[str]]:
        """Run exactly two existing review children under one absolute deadline.

        This bound owner method is the opt-in dependency accepted by ``review``.
        Every reservation, spawn/registration, wait, receipt and claim mutation
        remains in this parent thread. No provider/model callable runs here.
        """
        # Verification and immutable candidate reads have already consumed some
        # of S. Both children receive this same remaining absolute D, never S.
        process_deadline = time.monotonic() + max(0.0, deadline - self._clock())
        decisions: dict[str, ReviewDecision] = {}
        errors: dict[str, str] = {}
        invocations: dict[str, _ReviewInvocation] = {}

        # Reserve the two authorized logical steps and fresh sessions in fixed
        # role order before either spawn. No worker thread touches the counter.
        begin_failed = False
        for profile in spec.profiles:
            if begin_failed:
                errors[profile.view] = "not_started"
                continue
            try:
                invocations[profile.view] = self._begin_one(
                    spec, profile, read, evidence, deadline, token,
                    process_deadline=process_deadline)
            except Exception as exc:
                errors[profile.view] = exc.code if isinstance(exc, ReviewError) else "reviewer_call_failed"
                begin_failed = True
        if begin_failed:
            for view, invocation in invocations.items():
                if view not in errors:
                    errors[view] = self._fail_one(invocation, ReviewError("not_started")).code
            return {}, [profile.view + ":" + errors[profile.view]
                        for profile in spec.profiles if profile.view in errors]

        active: dict[str, _ReviewInvocation] = {}

        def stop_active() -> None:
            for invocation in active.values():
                operation = invocation.operation
                if operation is not None:
                    self._process._cancel(operation)

        try:
            # Prepare/start/register technical, then client, without waiting for
            # the first child. A failure cannot trigger a second implementation
            # attempt or a hidden sequential fallback.
            start_failed = False
            start_exceptions: dict[str, BaseException] = {}
            for profile in spec.profiles:
                invocation = invocations[profile.view]
                if start_failed:
                    errors[profile.view] = "not_started"
                    continue
                if token.is_set:
                    start_failed = True
                    start_exceptions[profile.view] = ReviewError("review_cancelled")
                    errors[profile.view] = "review_cancelled"
                    continue
                try:
                    invocation.operation = self._process._prepare(
                        invocation.request, invocation.directory,
                        process_deadline, role=profile.view)
                    self._process._start(invocation.operation)
                    active[profile.view] = invocation
                except BaseException as exc:
                    start_failed = True
                    start_exceptions[profile.view] = exc
                    if invocation.operation is not None:
                        error = self._process._fail(invocation.operation, exc)
                    else:
                        error = self._process._coerce_error(exc)
                    errors[profile.view] = error.code
                    if not isinstance(exc, Exception):
                        raise
            if start_failed:
                stop_active()
                for profile in spec.profiles:
                    invocation = invocations[profile.view]
                    view = profile.view
                    if view in active:
                        operation = invocation.operation
                        assert operation is not None
                        error = operation.error or ReviewError("review_cancelled")
                    elif view in start_exceptions:
                        operation = invocation.operation
                        error = operation.error if operation is not None and operation.error is not None \
                            else self._process._coerce_error(start_exceptions[view])
                    else:
                        error = ReviewError("not_started")
                    errors[view] = self._fail_one(invocation, error).code
                return {}, [profile.view + ":" + errors[profile.view]
                            for profile in spec.profiles]

            pending = dict(active)
            pair_failed = False
            while pending and not pair_failed:
                progressed = False
                # Scanning in role order does not impose completion order: each
                # check is nonblocking and client may finish before technical.
                for profile in spec.profiles:
                    invocation = pending.get(profile.view)
                    if invocation is None:
                        continue
                    operation = invocation.operation
                    assert operation is not None
                    try:
                        completed = self._process._poll(operation, token)
                    except Exception as exc:
                        error = self._process._fail(operation, exc)
                        operation.error = operation.error or error
                        completed = True
                    if not completed:
                        continue
                    progressed = True
                    pending.pop(profile.view)
                    error = operation.error
                    if error is None:
                        try:
                            # Finalize actual completion immediately so malformed
                            # or redacted evidence cancels a still-running peer.
                            decisions[profile.view] = self._finish_one(invocation, operation.value)
                        except Exception as exc:
                            error = self._fail_one(invocation, exc)
                    else:
                        error = self._fail_one(invocation, error)
                    if error is not None:
                        errors[profile.view] = error.code
                        pair_failed = True
                        break
                if pair_failed:
                    break
                if not progressed and pending:
                    # A short wait on any owned leader is only a scheduling yield,
                    # never readiness and never a join before the other child.
                    operation = next(iter(pending.values())).operation
                    assert operation is not None and operation.child is not None
                    left = max(0.0, process_deadline - time.monotonic())
                    if left > 0:
                        try:
                            operation.child.wait(min(0.025, left))
                        except Exception as exc:
                            self._process._fail(operation, exc)
            if pair_failed:
                # This is pair-local: never set the durable owner-stop token.
                # A running sibling receives no grace wait and keeps the exact
                # existing cancellation semantics. Only an already-exited
                # leader is eligible for one nonblocking drain; merely finding
                # a result file is never completion or acceptance evidence.
                for profile in spec.profiles:
                    view = profile.view
                    invocation = pending.get(view)
                    if invocation is None:
                        continue
                    operation = invocation.operation
                    assert operation is not None and operation.child is not None
                    if not operation.child.exited():
                        continue
                    try:
                        completed = self._process._poll(operation, token)
                    except Exception as exc:
                        error = self._process._fail(operation, exc)
                        operation.error = operation.error or error
                        completed = True
                    if not completed:
                        continue
                    pending.pop(view)
                    error = operation.error
                    if error is None:
                        try:
                            # All decision, hash, freshness, cancellation,
                            # deadline and receipt checks remain authoritative.
                            decisions[view] = self._finish_one(invocation, operation.value)
                        except Exception as exc:
                            error = self._fail_one(invocation, exc)
                    else:
                        error = self._fail_one(invocation, error)
                    if error is not None:
                        errors[view] = error.code
                stop_active()
                for view, invocation in pending.items():
                    operation = invocation.operation
                    assert operation is not None
                    error = operation.error or ReviewError("review_cancelled")
                    errors[view] = self._fail_one(invocation, error).code
        except BaseException:
            # Unexpected trusted-owner errors still cannot abandon a live child.
            stop_active()
            raise

        ordered = {profile.view: decisions[profile.view]
                   for profile in spec.profiles if profile.view in decisions}
        return ordered, [profile.view + ":" + errors[profile.view]
                         for profile in spec.profiles if profile.view in errors]

    def _bounded_repair(self, spec: ReviewSpec, read: ReadSnapshot,
                        repair: Callable[[RepairRequest], ReviewArtifact], deadline: float,
                        token: CancelToken) -> ReviewArtifact:
        import pickle
        left = deadline - self._clock()
        if left <= 0 or token.is_set:
            raise ReviewError("review_deadline")
        process_deadline = time.monotonic() + left
        arguments = {"original": str(self._repair_original.path), "current": str(self._repair_current.path),
                     "reasons": list(self._repair_reasons), "instructions": list(self._repair_instructions)}
        try:
            encoded = base64.b64encode(pickle.dumps(repair)).decode("ascii")
        except (AttributeError, TypeError, ValueError, RecursionError, pickle.PickleError) as exc:
            raise ReviewError("repair_adapter_not_serializable") from exc
        request = {"format": "nextgen.review-child.v1", "kind": "repair", "deadline": process_deadline,
                   "callable": encoded,
                   "repair_arguments": arguments,
                   "whole_input": {"format": "nextgen.review-whole-input.v1", "body": read.body,
                                   "tail": read.tail, "body_sha256": read.body_sha256,
                                   "tail_sha256": read.tail_sha256, "input_sha256": read.input_sha256}}
        directory = spec.state_root / spec.request_id / "processes" / ("repair-" + read.candidate.candidate_sha)
        output_root = directory / "repair-output"
        arguments["output_root"] = str(output_root)
        output = self._process.call(request, directory, process_deadline, token)
        if time.monotonic() >= process_deadline or token.is_set:
            raise ReviewError("review_deadline")
        _read_process_receipt(directory, read, kind="repair", require_result=True)
        return _reconstruct_repair_result(output, output_root)

    def _combine(self, decisions: dict[str, ReviewDecision], evidence: VerificationEvidence,
                 reasons: Sequence[str]) -> Status:
        if reasons:
            return "inconclusive"
        if len(decisions) != 2 or set(decisions) != {"technical", "client"}:
            return "inconclusive"
        if any(decision.owner_required for decision in decisions.values()):
            return "blocked_owner"
        if any(decision.verdict == "needs-info" for decision in decisions.values()):
            return "inconclusive"
        if any(decision.verdict == "pass" and decision.rejected for decision in decisions.values()):
            return "inconclusive"
        if any(not check.ok or check.timed_out for check in evidence.checks):
            return "verification_required"
        # One reject alone blocks accept; both reject must not be OR'ed to pass.
        if any(decision.rejected for decision in decisions.values()):
            return "repair_required"
        return "accepted"

    def review(self, spec: ReviewSpec, artifact: ReviewArtifact, *,
               repair: Callable[[RepairRequest], ReviewArtifact | None] | None = None,
               retry_inconclusive: bool = False,
               pair_executor: Callable[[ReviewSpec, ReadSnapshot, VerificationEvidence, float, CancelToken],
                                       tuple[dict[str, ReviewDecision], list[str]]] | None = None) -> PipelineResult:
        started = self._clock()
        deadline = started + spec.budget.seconds
        process_deadline = time.monotonic() + max(0.0, spec.budget.seconds)
        self._review_started = started
        self._steps_used = 0
        self._cycles_used = 0
        token = self._cancel if self._cancel is not None else CancelToken()
        path = self._result_path(spec)
        attempts: list[ReviewAttempt] = []
        repaired = False
        if path.exists():
            previous = self.resume(spec, artifact)
            # An accepted immutable result is idempotent.  The retry flag only
            # authorizes fresh sessions for earlier non-pass evidence.
            if previous is not None and (previous.status == "accepted" or not retry_inconclusive):
                return previous
        try:
            spec.state_root.mkdir(parents=True, mode=0o700, exist_ok=True)
            original = artifact
            current = artifact
            for index in range(spec.budget.cycles):
                self._cycles_used = index + 1
                try:
                    read = current.validated_read()
                    evidence = self._verify(spec, read, deadline, token)
                    decisions: dict[str, ReviewDecision] = {}
                    errors: list[str] = []
                    if pair_executor is not None:
                        # Explicit internal opt-in only. Never attempt this and
                        # then fall back after partial execution: that would
                        # duplicate logical sessions and real provider calls.
                        decisions, errors = pair_executor(spec, read, evidence, deadline, token)
                    else:
                        for profile in spec.profiles:
                            try:
                                decisions[profile.view] = self._one(spec, profile, read, evidence, deadline, token)
                            except ReviewError as exc:
                                errors.append(profile.view + ":" + exc.code)
                                if exc.code in {"review_output_exceeded", "review_output_finish_unknown"}:
                                    # Neither over-cap nor unknown-terminal evidence can
                                    # become admissible through another fresh model call.
                                    break
                    status = self._combine(decisions, evidence, errors)
                    attempt = ReviewAttempt(candidate_sha=read.candidate.candidate_sha, input_sha256=read.input_sha256,
                                            body_sha256=read.body_sha256, tail_sha256=read.tail_sha256,
                                            technical=decisions.get("technical"), client=decisions.get("client"),
                                            observed_checks=evidence.checks,
                                            required_checks=tuple(item.check_id for item in spec.required_checks),
                                            reasons=tuple(errors), verification_receipt=evidence.receipt_path,
                                            verification_receipt_sha256=evidence.receipt_sha256)
                    attempts.append(attempt)
                    if any(reason.endswith(":review_output_finish_unknown") for reason in errors):
                        # An unrecognized terminal label is stable inconclusive
                        # evidence, not authorization for a later review cycle.
                        return self._nonpass(
                            spec, current, "inconclusive", ["review_evidence_nonpass", *errors], attempts)
                    if status == "accepted":
                        # Closing fence: candidate unreadable/new SHA immediately
                        # before the result must never inherit the earlier opinions.
                        final = current.validated_read()
                        if final.input_sha256 != read.input_sha256 or final.candidate.candidate_sha != read.candidate.candidate_sha:
                            raise ReviewError("candidate_changed_before_accept")
                        elapsed = max(0.0, self._clock() - started)
                        result = PipelineResult(request_id=spec.request_id, status="accepted",
                                                candidate_sha=read.candidate.candidate_sha, input_sha256=read.input_sha256,
                                                reasons=("two_fresh_reviews_and_trusted_verification",),
                                                attempts=tuple(attempts), artifact_ref=str(current.path),
                                                budget=BudgetObservation(allocated_seconds=spec.budget.seconds,
                                                                         remaining_seconds=max(0.0, spec.budget.seconds - elapsed),
                                                                         allocated_cycles=spec.budget.cycles,
                                                                         remaining_cycles=max(0, spec.budget.cycles - index - 1),
                                                                         steps_reported=self._steps_used,
                                                                         remaining_steps=max(0, spec.budget.steps - self._steps_used),
                                                                         stop_reason="accepted"), evidence=current)
                        persist_result(spec.state_root / spec.request_id, result)
                        return result
                    if errors and index + 1 < spec.budget.cycles and self._clock() < deadline:
                        continue
                    if errors or abs(self._clock() - started) >= spec.budget.seconds:
                        reason = "review_timeout" if self._clock() >= deadline else "review_evidence_nonpass"
                        return self._nonpass(spec, current, "inconclusive", [reason, *errors], attempts)
                    if any(decision.owner_required for decision in decisions.values()):
                        return self._nonpass(spec, current, "blocked_owner", ["owner_decision_required"], attempts)
                    if any(not check.ok or check.timed_out for check in evidence.checks):
                        # A real hidden failure is available to both reviewers. A
                        # missing script/runtime is not a code-repair verdict.
                        if any(check.status != "error" for check in evidence.checks):
                            return self._nonpass(spec, current, "verification_required", ["checks_did_not_complete"], attempts)
                        status = "repair_required"
                    if status in ("repair_required", "verification_required"):
                        if repair is None or repaired or index + 1 >= spec.budget.cycles:
                            return self._nonpass(spec, current, status, [status], attempts)
                        self._escalator_invoked = True
                        instructions = tuple(item.code + ": " + item.repair_instruction
                                             for decision in decisions.values()
                                             for item in decision.findings if item.severity == "repair")
                        before = (original.path, current.path, read.input_sha256)
                        self._repair_original, self._repair_current = original, current
                        self._repair_reasons = tuple(finding.code for decision in decisions.values()
                                                    if decision.rejected for finding in decision.findings)
                        self._repair_instructions = instructions
                        replacement = self._bounded_repair(spec, read, repair, deadline, token)
                        if not isinstance(replacement, ReviewArtifact):
                            raise ReviewError("repair_returned_non_artifact")
                        updated = replacement.validated_read()
                        # New immutable SHA, same original block and explicit tail;
                        # only the adapter-created descendant is admissible.
                        if updated.candidate.candidate_sha == read.candidate.candidate_sha \
                                or updated.body_sha256 != read.body_sha256 or updated.tail is None \
                                or str(replacement.path) in {str(origin) for origin in before[:2]}:
                            raise ReviewError("repair_reused_stale_artifact")
                        current = replacement
                        repaired = True
                        continue
                    return self._nonpass(spec, current, status, [status], attempts)
                except ReviewError as exc:
                    if self._clock() >= deadline or token.is_set:
                        return self._nonpass(spec, current, "inconclusive", [exc.code], attempts)
                    # A malformed/timeout provider gets a new session within the
                    # bounded cycle budget. No old answer is ever used as evidence.
                    if index + 1 >= spec.budget.cycles:
                        return self._nonpass(spec, current, "inconclusive", [exc.code], attempts)
                    continue
            return self._nonpass(spec, current, "inconclusive", ["review_cycle_budget_exhausted"], attempts)
        except ReviewError as exc:
            return self._nonpass(spec, artifact, "inconclusive", [exc.code], attempts)
        except (OSError, ValueError, TypeError) as exc:
            import traceback
            diagnostic = {"error": type(exc).__name__,
                          "frames": [{"source": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                                     for frame in traceback.extract_tb(exc.__traceback__)[-8:]]}
            directory = spec.state_root / spec.request_id
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_write_text(directory / "last-diagnostic.json", canonical(diagnostic).decode("utf-8"), encoding="utf-8")
            return self._nonpass(spec, artifact, "inconclusive", [type(exc).__name__], attempts)

    def _validate_saved_sessions(self, spec: ReviewSpec, view: ReadSnapshot, saved: PipelineResult) -> None:
        """Revalidate each accepted opinion's child and verification binding on replay."""
        try:
            decision = next((item for item in (saved.attempts[-1].technical, saved.attempts[-1].client)
                             if item is not None), None)
            if decision is None:
                raise ReviewError("review_session_receipt_mismatch")
            attempt = saved.attempts[-1]
            directory = spec.state_root / spec.request_id / "sessions"
            claim_path = directory / (decision.session_id + ".json")
            raw, _digest, _info = safe_open_read_bytes(directory, claim_path.name,
                                                      max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
            claim = json.loads(raw)
            required = {"state", "decision", "verification_receipt", "verification_receipt_sha256",
                        "process_receipt", "process_receipt_sha256"}
            if not isinstance(claim, dict) or set(claim) != required or claim.get("state") != "complete" \
                    or claim["decision"] != decision.as_dict() \
                    or claim["verification_receipt"] != attempt.verification_receipt \
                    or claim["verification_receipt_sha256"] != attempt.verification_receipt_sha256:
                raise ReviewError("review_session_receipt_mismatch")
            candidate = CandidateSnapshot.parse(view.body["snapshot"])
            snapshot = ReadSnapshot(body=view.body, candidate=candidate,
                                    body_sha256=view.body_sha256,
                                    tail_sha256=view.tail_sha256, input_sha256=view.input_sha256,
                                    _tail=view.tail)
            for decision in (saved.attempts[-1].technical, saved.attempts[-1].client):
                if decision is None or snapshot.input_sha256 != decision.input_sha256 \
                        or snapshot.candidate.candidate_sha != decision.candidate_sha \
                        or snapshot.tail_sha256 != decision.tail_sha256:
                    raise ReviewError("review_session_receipt_mismatch")
                process_path, digest = _read_process_receipt(
                    spec.state_root / spec.request_id / "processes" / decision.session_id,
                    snapshot, kind="review", session_id=decision.session_id, require_result=True)
                directory = spec.state_root / spec.request_id / "sessions"
                raw, _digest, _info = safe_open_read_bytes(directory, decision.session_id + ".json",
                                                          max_bytes=MAX_REVIEW_EVIDENCE_BYTES)
                claim = json.loads(raw)
                if not isinstance(claim, dict) or set(claim) != required \
                        or claim["decision"] != decision.as_dict() \
                        or claim["process_receipt"] != str(process_path) or claim["process_receipt_sha256"] != digest:
                    raise ReviewError("review_session_receipt_mismatch")
        except ReviewError:
            raise
        except (OSError, ToolError, ValueError, TypeError, KeyError, UnicodeError, IndexError) as exc:
            raise ReviewError("review_session_receipt_unreadable") from exc

    def resume(self, spec: ReviewSpec, artifact: ReviewArtifact) -> PipelineResult | None:
        """Replay only a fully bound decision; errors become typed non-pass evidence."""
        path = self._result_path(spec)
        if not path.is_file():
            return None
        try:
            saved = read_result(path, artifact)
            if saved.status == "accepted":
                view = artifact.validated_read()
                self._validate_saved_sessions(spec, view, saved)
                self._read_verification_proof(saved.attempts[-1], view, spec)
            elif artifact.read().input_sha256 != saved.input_sha256:
                raise ReviewError("stale_saved_result")
            return saved
        except ReviewError as exc:
            return self._nonpass(spec, artifact, "inconclusive", [exc.code], ())

    def _read_verification_proof(self, attempt: ReviewAttempt, view: ReadSnapshot, spec: ReviewSpec) -> dict[str, Any]:
        try:
            path = Path(attempt.verification_receipt)
            try:
                raw, _digest, _info = safe_open_read_bytes(path.parent, path.name, max_bytes=1024 * 1024)
            except (OSError, ToolError) as exc:
                # Size, path/symlink, hardlink and before/open identity failures
                # all deny the earlier evidence: none is an absent receipt.
                raise ReviewError("verification_receipt_mismatch") from exc
            if sha_bytes(raw) != attempt.verification_receipt_sha256:
                raise ReviewError("verification_receipt_mismatch")
            proof = json.loads(raw)
            required = tuple(item.check_id for item in spec.required_checks)
            allowlist = {item.check_id: list(item.argv) for item in spec.required_checks}
            policy_sha256 = compute_allowlist_sha256({item.check_id: item.argv for item in spec.required_checks})
            if proof.get("format") != "nextgen.verification-evidence.v1" \
                    or proof.get("candidate_sha") != view.candidate.candidate_sha or proof.get("input_sha256") != view.input_sha256 \
                    or proof.get("review_spec") != _review_spec_binding(spec) or proof.get("allowlist") != allowlist \
                    or proof.get("policy_sha256") != policy_sha256 \
                    or proof.get("tool") != "VerificationRunner.run" or attempt.required_checks != required \
                    or len(attempt.observed_checks) != len(required) \
                    or [CheckObservation.parse(item) for item in proof["checks"]] != list(attempt.observed_checks):
                raise ReviewError("verification_receipt_mismatch")
            self._verify_evidence_outcomes(proof, attempt.observed_checks)
            return proof
        except (OSError, ValueError, TypeError, KeyError) as exc:
            if isinstance(exc, ReviewError):
                raise
            raise ReviewError("verification_receipt_unreadable") from exc

    @staticmethod
    def _verify_evidence_outcomes(proof: Mapping[str, Any], observed: tuple[CheckObservation, ...]) -> None:
        """Cross-check compact ``VerificationOutcome`` rows; never trust a boolean."""
        raw = proof.get("outcomes")
        if not isinstance(raw, list) or len(raw) != len(observed):
            raise ReviewError("verification_receipt_mismatch")
        keys = {"check_id", "status", "exit_code", "error_code", "artifact_id"}
        for item, actual in zip(raw, observed, strict=True):
            if not isinstance(item, dict) or set(item) != keys or item.get("check_id") != actual.check_id:
                raise ReviewError("verification_receipt_mismatch")
            status = item["status"]
            if status not in {"pass", "real_fail", "timeout", "infra", "flaky"} \
                    or (type(item["exit_code"]) is not int and item["exit_code"] is not None):
                raise ReviewError("verification_receipt_mismatch")
            if status == "timeout":
                expected_code, expected_error = None, "timeout"
            elif status == "infra":
                expected_code = None
                expected_error = "artifact_unavailable" if item["artifact_id"] == "" else "infra"
            elif status == "real_fail":
                expected_code = actual.exit_code
                expected_error = f"exit_{expected_code}" if expected_code >= 0 else "failed"
            else:
                expected_code = actual.exit_code
                expected_error = "ok" if status == "pass" else "flaky"
            expected = CheckObservation(
                check_id=actual.check_id,
                exit_code=-1 if expected_code is None else expected_code,
                ok=status == "pass" and expected_code == 0,
                status="timeout" if status == "timeout" else "done" if status == "pass" and expected_code == 0 else "error",
                elapsed_s=actual.elapsed_s,
                timed_out=status == "timeout",
                detail=str(item["artifact_id"]),
            )
            if expected != actual or item["exit_code"] != expected_code or item["error_code"] != expected_error:
                raise ReviewError("verification_receipt_mismatch")

    def require_accepted(self, spec: ReviewSpec, result_path: Path, artifact: ReviewArtifact) -> PipelineResult:
        """Integrator-facing gate; mounts no code and never applies or merges it.

        Re-runs required commands in the sealed candidate so restored evidence
        cannot silently rely on a missing/failing hidden check.
        """
        try:
            saved = read_result(result_path, artifact)
            if saved.status != "accepted" or saved.request_id != spec.request_id:
                raise ReviewError("nonaccepted_result", status="rejected")
            view = artifact.validated_read()
            self._validate_saved_sessions(spec, view, saved)
            self._read_verification_proof(saved.attempts[-1], view, spec)
            fresh = self._verify(spec, view, self._clock() + spec.budget.seconds, CancelToken())
            if any(not item.ok or item.timed_out for item in fresh.checks):
                raise ReviewError("fresh_verification_failed", status="verification_required")
            return saved
        except (ReviewError, ValueError) as exc:
            if isinstance(exc, ReviewError):
                raise
            raise ReviewError("integration_evidence_invalid") from exc


__all__ = ["ReadSnapshot", "RepairRequest", "ReviewCall", "ReviewPipeline", "ReviewSpec", "ReviewerGateway",
           "ReviewerProfile", "RouteReply", "SessionReviewer", "TrustedCheck", "VerificationEvidence"]
