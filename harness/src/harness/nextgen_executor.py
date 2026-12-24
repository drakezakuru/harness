"""Real Sqwidix builder in an owned, detached, immutable candidate worktree.

This is a bounded foreground runner, not a global worktree lease or a provider
lifecycle manager.  The parent owns the child PID and kills its process group
on timeout/cancel.  The runtime adapter receives a configuration reference;
secrets are never serialized into the request, result, artifact or environment.
"""
from __future__ import annotations

import base64
import importlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from .atomic_write import atomic_write_text, safe_open_read_bytes
from .config import Config, parse
from .distributed.errors import StoreError
from .distributed.worktree import Workspace
from .loop import Deps, run_task
from .model import ProviderCallEntitlement
from .nextgen_review_artifact import (CandidateSnapshot, ReviewArtifact, _commit, _deadline_checkpoint, _git, _registered,
                                       assert_reviewable_bytes, assert_reviewable_text, deadline_scope, sha_bytes,
                                       _bounded_git, _private_capture)
from .nextgen_review_models import Budget, BudgetObservation, ReviewError, canonical, mapping, safe_id
from .port import ToolError
from .stop import CancelToken

DEFAULT_ADAPTER = "sqwidix.nextgen_executor:configured_builder"
MAX_RESULT_BYTES = 32 * 1024 * 1024
MAX_PROCESS_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_JOURNAL_BYTES = 2 * 1024 * 1024


def _model_provider_identity(model: Any) -> str:
    from .model import FallbackModel, HttpModel

    if isinstance(model, FallbackModel):
        return "openai-compatible-with-fallback"
    if isinstance(model, HttpModel):
        return "openai-compatible"
    return type(model).__module__ + ":" + type(model).__qualname__


@dataclass(frozen=True)
class ExecutorSpec:
    request_id: str
    owner_id: str
    source_repository: str
    parent_sha: str
    goal: str
    work_root: str
    state_root: str
    budget: Budget = Budget()
    runtime_adapter: str = DEFAULT_ADAPTER
    config_ref: str = ""
    expected_model_identity: str = ""
    provider_call_entitlement: ProviderCallEntitlement | None = None

    def __post_init__(self) -> None:
        safe_id(self.request_id, "request_id")
        safe_id(self.owner_id, "owner_id")
        if type(self.budget) is not Budget or not isinstance(self.goal, str) or not self.goal.strip():
            raise ValueError("goal_or_budget:invalid")
        for value in (self.source_repository, self.work_root, self.state_root):
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise ValueError("root:absolute_required")
        for name, value in (("runtime_adapter", self.runtime_adapter), ("config_ref", self.config_ref),
                            ("expected_model_identity", self.expected_model_identity)):
            if not isinstance(value, str):
                raise ValueError(f"{name}:invalid")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*", self.runtime_adapter):
            raise ValueError("runtime_adapter:invalid")
        if self.provider_call_entitlement is not None and (
                type(self.provider_call_entitlement) is not ProviderCallEntitlement
                or self.provider_call_entitlement.role != "builder"):
            raise ValueError("provider_call_entitlement:invalid")

    def as_dict(self) -> dict[str, Any]:
        value = {"format": "nextgen.executor-request.v1", **asdict(self), "budget": asdict(self.budget)}
        if self.provider_call_entitlement is None:
            value.pop("provider_call_entitlement")
        return value

    @classmethod
    def parse(cls, value: Any) -> ExecutorSpec:
        keys = {"format", "request_id", "owner_id", "source_repository", "parent_sha", "goal", "work_root", "state_root",
                "budget", "runtime_adapter", "config_ref", "expected_model_identity"}
        if isinstance(value, dict) and "provider_call_entitlement" in value:
            keys.add("provider_call_entitlement")
        obj = mapping(value, keys, "executor_request")
        if obj["format"] != "nextgen.executor-request.v1":
            raise ReviewError("executor_request_format", status="rejected")
        raw_entitlement = obj.get("provider_call_entitlement")
        try:
            entitlement = None if raw_entitlement is None else ProviderCallEntitlement(**raw_entitlement)
        except (TypeError, ValueError) as exc:
            raise ReviewError("provider_call_entitlement_invalid", status="rejected") from exc
        return cls(request_id=obj["request_id"], owner_id=obj["owner_id"], source_repository=obj["source_repository"],
                   parent_sha=obj["parent_sha"], goal=obj["goal"], work_root=obj["work_root"], state_root=obj["state_root"],
                   budget=Budget(**obj["budget"]), runtime_adapter=obj["runtime_adapter"],
                   config_ref=obj["config_ref"], expected_model_identity=obj["expected_model_identity"],
                   provider_call_entitlement=entitlement)


@dataclass(frozen=True)
class ExecutionResult:
    request_id: str
    status: Literal["candidate_ready", "inconclusive", "rejected", "cancelled"]
    reason: str
    budget: BudgetObservation
    artifact_path: str = ""
    candidate_sha: str = ""
    builder_provider_identity: str = ""
    builder_model_identity: str = ""
    diagnostic_path: str = ""
    execution_result_path: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"format": "nextgen.execution-result.v1", **asdict(self)}


class AdapterUnavailable(RuntimeError):
    pass


def unconfigured_builder(spec: ExecutorSpec, candidate: Path, state: Path) -> tuple[Config, Deps]:
    raise AdapterUnavailable("builder_runtime_not_configured")


def configured_builder(spec: ExecutorSpec, candidate: Path, state: Path) -> tuple[Config, Deps]:
    """Narrow live adapter seam: a trusted JSON config, with only a key-file reference.

    Profile/key files are resolved by the existing model/CLI layers.  This method
    never opens a key.  An unavailable endpoint is an inconclusive, non-pass run.
    """
    if not spec.config_ref:
        return unconfigured_builder(spec, candidate, state)
    reference = Path(spec.config_ref)
    info = reference.lstat()
    if not reference.is_absolute() or reference.is_symlink() or not reference.is_file() or info.st_size > 1024 * 1024:
        raise AdapterUnavailable("builder_config_reference_invalid")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise AdapterUnavailable("builder_config_not_owned")
    try:
        raw = json.loads(reference.read_text(encoding="utf-8"))
        cfg = parse(raw)
    except Exception as exc:  # configuration types vary by existing parser
        raise AdapterUnavailable("builder_config_invalid") from exc
    # CLI composition is the existing supported factory for authenticated Models.
    from .cli import _default_deps
    budget = None
    if spec.provider_call_entitlement is not None:
        budget = spec.provider_call_entitlement.create(receipt_path=state / "provider-call-receipt.json")
    if budget is None:
        return cfg, _default_deps(cfg, network_mode="denied")
    return cfg, _default_deps(cfg, network_mode="denied", provider_call_budget=budget)


@dataclass
class _ChildResult:
    reports: tuple[dict[str, Any], ...]
    journals: tuple[dict[str, Any], ...]
    provider_identity: str
    model_identity: str
    model_routes: tuple[str, ...]
    steps: int
    cycles: int


def _load_adapter(reference: str) -> Callable[[ExecutorSpec, Path, Path], tuple[Config, Deps]]:
    try:
        module, _, name = reference.partition(":")
        factory = getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError, ValueError) as exc:
        raise AdapterUnavailable("builder_runtime_unavailable") from exc
    if not callable(factory):
        raise AdapterUnavailable("builder_runtime_unavailable")
    return factory


def _journal_bytes(session: Path, cycle: int, name: str = "session.jsonl", *, observer: bytes | None = None) -> dict[str, Any]:
    try:
        relative = Path(f"builder-fixture") if observer is not None else Path(name)
        if observer is None:
            root = session / f"builder-{cycle}"
            bytes_value, _digest, _info = safe_open_read_bytes(root, name, max_bytes=MAX_JOURNAL_BYTES)
            source = str(Path(session.name) / root.name / name)
        else:
            bytes_value = observer
            if len(bytes_value) > MAX_JOURNAL_BYTES:
                raise ReviewError("journal_evidence_exceeded")
            source = "observer.jsonl"
    except (OSError, ToolError) as exc:
        raise ReviewError("journal_evidence_unreadable") from exc
    _deadline_checkpoint()
    return {"source": source, "bytes": len(bytes_value), "sha256": sha_bytes(bytes_value),
            "content_base64": base64.b64encode(bytes_value).decode("ascii")}


def _child(spec: ExecutorSpec, candidate: Path, state: Path, deadline: float) -> _ChildResult:
    """Actual ``sqwidix.loop.run_task`` and byte-exact child journal evidence."""
    if deadline <= time.monotonic():
        raise ReviewError("executor_deadline_exceeded")
    from dataclasses import replace
    cfg, deps = _load_adapter(spec.runtime_adapter)(spec, candidate, state)
    if not isinstance(cfg, Config) or not isinstance(deps, Deps):
        raise AdapterUnavailable("builder_config_type")
    identity = getattr(cfg.model, "model", "")
    if spec.expected_model_identity and identity != spec.expected_model_identity:
        raise AdapterUnavailable("builder_model_mismatch")
    session = state / "sessions"
    session.mkdir(parents=True, mode=0o700)
    left = spec.budget.steps
    reports = []
    serialized_reports = []
    journals = []
    routes: list[str] = [cfg.model.model]
    if cfg.fallback_model is not None:
        routes.append(cfg.fallback_model.model)
    for cycle in range(spec.budget.cycles):
        _deadline_checkpoint()
        if left <= 0:
            break
        observed: list[dict[str, Any]] = []
        observer_bytes = 0
        overrun = False

        def observe(seq: int, kind: str, text: str) -> None:
            nonlocal observer_bytes, overrun
            original = deps.observer
            if original is not None:
                original(seq, kind, text)
            event = {"session": f"builder-{spec.request_id}-{cycle}", "seq": seq,
                     "kind": kind, "text": text}
            try:
                raw = canonical(event) + b"\n"
            except (TypeError, ValueError, UnicodeError):
                overrun = True
                return
            observer_bytes += len(raw)
            if observer_bytes > MAX_JOURNAL_BYTES:
                overrun = True
                return
            observed.append(raw.decode("utf-8"))

        actual_limits = cfg.limits
        # A trusted adapter may lower the per-cycle steps to exercise real
        # run_task continuation, but can never exceed the total caller budget.
        adapter_steps = actual_limits.steps if type(actual_limits.steps) is int and actual_limits.steps > 0 else left
        _deadline_checkpoint()
        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0.001:
            raise ReviewError("executor_deadline_exceeded")
        actual_cfg = replace(cfg, workspace=replace(cfg.workspace, root=str(candidate)), git=replace(cfg.git, auto_commit="per_task"),
                             session=replace(cfg.session, dir=str(session)),
                             limits=replace(actual_limits, seconds=remaining_seconds, steps=min(left, adapter_steps), cycles=1))
        report = run_task(actual_cfg, replace(deps, observer=observe), spec.goal, f"builder-{spec.request_id}-{cycle}")
        if overrun:
            raise ReviewError("journal_evidence_exceeded")
        try:
            raw_report = json.dumps(asdict(report), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ReviewError("builder_report_unserializable") from exc
        if len(raw_report) > MAX_JOURNAL_BYTES:
            raise ReviewError("builder_report_unreviewable")
        journals.append(_journal_bytes(session, f"{spec.request_id}-{cycle}"))
        journals.append(_journal_bytes(session, f"{spec.request_id}-{cycle}", observer=b"".join(item.encode("utf-8") for item in observed)))
        reports.append(report)
        serialized_reports.append(json.loads(raw_report))
        left -= report.steps
        _deadline_checkpoint()
        if report.stop_reason != "steps":
            break
    if not reports:
        raise TimeoutError("builder_budget_exhausted")
    final = reports[-1]
    if final.stop_reason != "finish":
        raise RuntimeError("builder_ended_" + final.stop_reason.replace("_", ""))
    candidate_head = _git(candidate, "rev-parse", "HEAD", text=True).strip()
    if candidate_head == spec.parent_sha:
        status = _git(candidate, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching", "-z", text=True)
        if not status:
            raise ReviewError("unchanged_candidate", status="rejected")
        entries = [entry for entry in status.split("\0") if entry]
        if any(len(entry) < 4 or entry[1] != " " or entry[:2] in
               {"DD", "AU", "UD", "UA", "DU", "AA", "UU", "??", "!!"} for entry in entries):
            raise ReviewError("candidate_uncommitted_changes", status="rejected")
        _git(candidate, "diff", "--quiet", "--exit-code", "--")
        if _git(candidate, "diff", "--cached", "--name-only", "-z", spec.parent_sha, "--") == b"":
            raise ReviewError("unchanged_candidate", status="rejected")
        _registered(Path(spec.source_repository), candidate)
        _git(candidate, "-c", "user.name=NextGen local builder", "-c", "user.email=nextgen@localhost",
             "commit", "-m", "nextgen: seal exact staged builder batch")
        candidate_head = _git(candidate, "rev-parse", "HEAD", text=True).strip()
        if candidate_head == spec.parent_sha \
                or _git(candidate, "rev-parse", "HEAD^", text=True).strip() != spec.parent_sha \
                or _git(candidate, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching", text=True):
            raise ReviewError("candidate_uncommitted_changes", status="rejected")
    route_factory = getattr(deps, "route_model_factory", None)
    if route_factory is not None:
        for route in ("architect", "editor"):
            route_cfg = getattr(cfg, f"{route}_model")
            if route_cfg is not None:
                routes.append(route_cfg.model)
    if spec.provider_call_entitlement is not None:
        from .nextgen_provider_runtime import _seal_provider_call_lineage

        _seal_provider_call_lineage(
            getattr(deps.model, "_provider_call_budget", None), state,
            receipt_name="provider-call-receipt.json", lineage_name="provider-call-lineage.json",
            source={"executor_request": spec.as_dict()},
        )
    _deadline_checkpoint()
    return _ChildResult(reports=tuple(serialized_reports), journals=tuple(journals),
                        provider_identity=_model_provider_identity(deps.model), model_identity=identity, model_routes=tuple(routes),
                        steps=sum(item.steps for item in reports), cycles=len(reports))


def _child_main(request_file: str) -> int:
    # The spawner creates the independent session.  A second setpgid races the
    # child's exec and can fail with EPERM after a perfectly valid launch.
    if os.name == "posix" and (os.getpid() <= 1 or os.getpgrp() != os.getpid()):
        raise ReviewError("child_process_group_unowned")
    spec = ExecutorSpec.parse(json.loads(Path(request_file).read_text(encoding="utf-8")))
    deadline = float(Path(request_file).with_name("child-deadline").read_text(encoding="ascii"))
    with deadline_scope(deadline):
        return _child_main_in_scope(request_file, spec, deadline)


def _child_main_in_scope(request_file: str, spec: ExecutorSpec, deadline: float) -> int:
    result_file = Path(request_file).with_name("child-result.json")
    try:
        candidate_text = Path(request_file).with_name("candidate-path").read_text(encoding="utf-8").strip()
        candidate = Path(candidate_text)
        result = _child(spec, candidate, Path(request_file).parent / "runtime", deadline)
        atomic_write_text(result_file, json.dumps({"format": "nextgen.child-result.v1", **asdict(result)},
                                                   ensure_ascii=True, sort_keys=True, separators=(",", ":")),
                          encoding="utf-8")
    except BaseException as exc:  # child boundary translates all outcomes to typed evidence
        import traceback
        trace = [{"source": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                 for frame in traceback.extract_tb(exc.__traceback__)[-12:]]
        atomic_write_text(result_file, json.dumps({"format": "nextgen.child-result.v1", "error": type(exc).__name__,
                                                   "diagnostics": trace, "error_code": getattr(exc, "code", "")},
                                                   sort_keys=True), encoding="utf-8")
        return 2
    return 0


def _child_environment(state: Path) -> dict[str, str]:
    home = state / "home"
    home.mkdir(mode=0o700)
    package = Path(__file__).resolve().parents[1]
    # Keep the source tree importable under `python -I`; do not carry over the
    # caller's random PYTHONPATH or provider environment into the builder.
    paths = [str(package)]
    remote = package.parent.parent / "harness-remote" / "src"
    if remote.is_dir():
        paths.append(str(remote))
    tests = package.parent.parent / "harness" / "tests"
    if tests.is_dir():
        paths.append(str(tests))
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join(paths), "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0"}


def _discard_owned_candidate(spec: ExecutorSpec, state: Path, candidate: Path) -> None:
    """Remove only the exact newly registered git allocation for this attempt."""
    marker = state / spec.request_id / "candidate-path"
    if not candidate.is_absolute() or not marker.is_file() \
            or Path(marker.read_text(encoding="utf-8")) != candidate.resolve(strict=True):
        raise ReviewError("owned_candidate_identity_lost")
    work_root = Path(spec.work_root).resolve(strict=True)
    allocation = (work_root / spec.request_id).resolve(strict=True)
    if candidate.resolve(strict=True).parent != allocation or not (allocation / candidate.name).is_dir():
        raise ReviewError("foreign_candidate_path")
    gitdir, common = _registered(Path(spec.source_repository), candidate)
    if not common or not gitdir:
        raise ReviewError("foreign_candidate_path")
    # Re-proven owned candidate only. The source repository, work root, common
    # git directory and all other allocations remain outside this mutation.
    for base, directories, files in os.walk(candidate, topdown=False, followlinks=False):
        directories[:] = [name for name in directories if name != ".git"]
        for name in files:
            if name == ".git" and Path(base) == candidate:
                continue
            path = (Path(base) / name)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ReviewError("nonregular_candidate_file")
            path.chmod(info.st_mode | stat.S_IWUSR)
        Path(base).chmod(0o700)
    _git(Path(spec.source_repository), "worktree", "remove", "--force", str(candidate))


def _child_error_kind(attempt: Path) -> str:
    """Translate only the explicit, structured adapter-unavailable boundary."""
    path = attempt / "child-result.json"
    try:
        _deadline_checkpoint()
        raw, _digest, _info = safe_open_read_bytes(attempt, "child-result.json", max_bytes=MAX_RESULT_BYTES)
    except (OSError, ToolError):
        return ""
    try:
        _deadline_checkpoint()
        obj = json.loads(raw)
        kind = obj.get("error", "") if isinstance(obj, dict) else ""
        if not isinstance(kind, str):
            return ""
        if kind == "ReviewError" and isinstance(obj.get("error_code"), str):
            return obj["error_code"]
        return kind
    except (OSError, ValueError, TypeError, UnicodeError):
        return ""


def _raw_output(attempt: Path, name: str) -> dict[str, Any]:
    _deadline_checkpoint()
    try:
        raw, _digest, _info = safe_open_read_bytes(attempt, name, max_bytes=MAX_PROCESS_OUTPUT_BYTES)
    except (OSError, ToolError) as exc:
        raise ReviewError("builder_output_unreadable") from exc
    assert_reviewable_bytes(raw)
    return {"source": name, "bytes": len(raw), "sha256": sha_bytes(raw),
            "content_base64": base64.b64encode(raw).decode("ascii")}


def _builder_body(spec: ExecutorSpec, obj: dict[str, Any], attempt: Path, candidate_sha: str) -> tuple[str, int, int]:
    """Parent validates exact child evidence; no summaries masquerade as journals."""
    seconds_steps = (type(obj["steps"]) is int, type(obj["cycles"]) is int)
    if obj["format"] != "nextgen.child-result.v1" or not all(seconds_steps):
        raise ReviewError("child_result_invalid")
    reports, journals = obj["reports"], obj["journals"]
    if not isinstance(reports, list) or not isinstance(journals, list) or not reports \
            or len(reports) != obj["cycles"] or len(journals) != 2 * obj["cycles"]:
        raise ReviewError("builder_evidence_incomplete")
    for report in reports:
        if not isinstance(report, dict) or type(report.get("steps")) is not int \
                or not isinstance(report.get("stop_reason"), str) or not isinstance(report.get("session"), str):
            raise ReviewError("builder_report_invalid")
    assert_reviewable_text(spec.goal)
    assert_reviewable_text(canonical(reports).decode("utf-8"))
    for index, item in enumerate(journals):
        _deadline_checkpoint()
        if not isinstance(item, dict) or set(item) != {"source", "bytes", "sha256", "content_base64"} \
                or not isinstance(item["source"], str) or not item["source"] \
                or type(item["bytes"]) is not int:
            raise ReviewError("builder_journal_invalid")
        try:
            raw = base64.b64decode(item["content_base64"], validate=True)
            assert_reviewable_bytes(raw)
        except ReviewError:
            raise
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ReviewError("builder_journal_invalid") from exc
        if item["bytes"] != len(raw) or item["sha256"] != sha_bytes(raw):
            raise ReviewError("builder_journal_changed")
    steps, cycles = obj["steps"], obj["cycles"]
    if steps < 0 or steps > spec.budget.steps or cycles < 1 or cycles > spec.budget.cycles \
            or steps != sum(item["steps"] for item in reports):
        raise ReviewError("builder_budget_exceeded")
    report = reports[-1]
    if report.get("stop_reason") != "finish" or report.get("partial") is not False \
            or report.get("session") != f"builder-{spec.request_id}-{cycles - 1}":
        raise ReviewError("builder_unsuccessful")
    payload = {"format": "nextgen.builder-evidence.v1", "goal": spec.goal,
               "delegate": {"format": "nextgen.child-result.v1", **obj},
               "cycle_reports": reports, "journals": [*journals, _raw_output(attempt, "builder.stdout"),
                                                       _raw_output(attempt, "builder.stderr")],
               "provider_identity": obj["provider_identity"], "model_identity": obj["model_identity"],
               "model_routes": obj["model_routes"], "runner": "sqwidix.loop.run_task",
               "candidate_sha_at_exit": candidate_sha}
    return canonical(payload).decode("utf-8"), steps, cycles


@contextmanager
def _attempt_lock(root: Path, spec: ExecutorSpec) -> Iterator[None]:
    """Only this request's path is locked. No global worktree/root lease."""
    import fcntl
    path = root / "ownership.lock"
    stream = path.open("x+b")
    try:
        stream.write(canonical({"request_id": spec.request_id, "owner_id": spec.owner_id}))
        stream.flush()
        os.fsync(stream.fileno())
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError as exc:
        raise ReviewError("candidate_owned_elsewhere") from exc
    finally:
        stream.close()


@dataclass
class _OwnedProcess:
    process: subprocess.Popen[bytes]
    owner_id: str
    cancel: CancelToken
    termination_reason: str = ""


def _wait_owned(process: subprocess.Popen[bytes], deadline: float) -> bool:
    while True:
        if process.poll() is not None:
            try:
                process.wait(timeout=0)
                return process.returncode is not None
            except (OSError, ChildProcessError, subprocess.SubprocessError):
                return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            process.wait(timeout=min(0.03, remaining))
        except subprocess.TimeoutExpired:
            continue
        except (OSError, ChildProcessError):
            return False


def _stop_owned(process: subprocess.Popen[bytes]) -> tuple[bool, str]:
    """Signal only an owned child-proven PGID and require a wait/reap proof."""
    from .review_pipeline import _stop_owned_process
    proof = _stop_owned_process(process)
    return bool(proof.pid) and proof.termination_proof == "wait_exit_proof", proof.reason


def _persist_result(spec: ExecutorSpec, result: ExecutionResult) -> ExecutionResult:
    directory = Path(spec.state_root).resolve(strict=True) / "results"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / (spec.request_id + ".json")
    result = replace(result, execution_result_path=str(path))
    atomic_write_text(path, canonical(result.as_dict()).decode("utf-8"), encoding="utf-8")
    return result


def _owned_tree(root: Path, parent: Path, name: str) -> None:
    if root.parent != parent or root.name != name or root.is_symlink() or not root.is_dir():
        raise ReviewError("owned_cleanup_identity_lost")


def _remove_owned_tree(root: Path, parent: Path, name: str) -> None:
    _owned_tree(root, parent, name)
    for base, directories, files in os.walk(root, topdown=False, followlinks=False):
        for entry in directories:
            path = Path(base) / entry
            if path.is_symlink():
                raise ReviewError("owned_cleanup_symlink")
        for entry in files:
            path = Path(base) / entry
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ReviewError("owned_cleanup_nonregular")
            path.chmod(info.st_mode | stat.S_IWUSR)
        Path(base).chmod(0o700)
    shutil.rmtree(root)
    if root.exists() or root.is_symlink():
        raise ReviewError("owned_cleanup_failed")


def _persist_cleanup_evidence(spec: ExecutorSpec, attempt: Path) -> str:
    root = Path(spec.state_root).resolve(strict=True) / "evidence"
    root.mkdir(mode=0o700, exist_ok=True)
    proof = root / (spec.request_id + ".json")
    if proof.exists():
        raise ReviewError("duplicate_attempt")
    files = []
    for base, dirs, names in os.walk(attempt, followlinks=False):
        dirs.sort()
        for name in sorted(names):
            current = Path(base) / name
            relative = current.relative_to(attempt)
            raw, _digest, _info = safe_open_read_bytes(attempt, relative.as_posix(), max_bytes=MAX_RESULT_BYTES)
            try:
                assert_reviewable_bytes(raw)
                files.append({"path": relative.as_posix(), "bytes": len(raw), "sha256": sha_bytes(raw),
                              "content_base64": base64.b64encode(raw).decode("ascii")})
            except ReviewError as exc:
                # An unreviewable secret/encoding/oversize receives no reversible
                # representation, not even its digest. Preserve only the path,
                # bounded size and typed omission reason for failed-diagnostics.
                files.append({"path": relative.as_posix(), "bytes": len(raw),
                              "omitted_reason": exc.code})
    # One canonical envelope preserves stdout/stderr and exact disposition,
    # without calling a missing artifact_allocations directory clean.
    body = {"format": "nextgen.failed-attempt-evidence.v1", "request_id": spec.request_id,
            "execution_state": "terminated", "candidate_retained": False, "files": files}
    atomic_write_text(proof, canonical(body).decode("utf-8"), encoding="utf-8")
    return str(proof)


def _cleanup_allocation(spec: ExecutorSpec, attempt: Path, candidate: Path | None) -> str:
    state = Path(spec.state_root).resolve(strict=True)
    work_root = Path(spec.work_root).resolve(strict=False)
    _owned_tree(attempt, state, spec.request_id)
    allocation = work_root / spec.request_id
    if candidate is not None:
        _discard_owned_candidate(spec, state, candidate)
    # Preserve diagnostics before destructive cleanup. A later unlink failure
    # is typed and leaves this independent proof instead of losing all evidence.
    proof = _persist_cleanup_evidence(spec, attempt)
    if allocation.exists() or allocation.is_symlink():
        _remove_owned_tree(allocation, work_root, spec.request_id)
    _remove_owned_tree(attempt, state, spec.request_id)
    return proof


def _record_executor_diagnostic(attempt: Path | None, request_id: str, exc: BaseException) -> str:
    """Internal implementation trace: no exception text, response body, or config values."""
    if attempt is None or not attempt.is_dir():
        return ""
    import traceback
    trace = [{"source": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
             for frame in traceback.extract_tb(exc.__traceback__)[-20:]]
    path = attempt / "failure-diagnostic.json"
    try:
        atomic_write_text(path, json.dumps({"format": "nextgen.executor-diagnostic.v1", "request_id": request_id,
                                            "kind": type(exc).__name__, "typed_reason": getattr(exc, "code", ""),
                                            "trace": trace}, sort_keys=True), encoding="utf-8")
    except OSError:
        return ""
    return str(path)


class _BoundedWorkspace(Workspace):
    """Bound the existing worktree primitive by the full executor budget."""
    def _git(self, *args: str) -> None:
        _deadline_checkpoint()
        if self._repo is None:
            raise StoreError("worktree:git_repository_required")
        result = _bounded_git(self._repo, ("-c", "core.hooksPath=" + os.devnull, *args), 30.0)
        if result.returncode != 0:
            raise StoreError("worktree:git_checkout_failed")
        _deadline_checkpoint()

    def materialize(self, task_id: str, commit: str | None, epoch: int,
                    files: Any, checkpoint: Any) -> Path:
        _deadline_checkpoint()
        result = super().materialize(task_id, commit, epoch, files, checkpoint)
        _deadline_checkpoint()
        return result


class NextGenExecutor:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 spawn: Callable[..., subprocess.Popen] = subprocess.Popen,
                 cancel_check: Callable[[], bool] | None = None):
        self._clock = clock
        self._spawn = spawn
        self._cancel_check = cancel_check
        self._lock = threading.Lock()
        self._running: dict[str, _OwnedProcess] = {}

    def _stop(self, request_id: str, owner_id: str, reason: str) -> bool:
        with self._lock:
            owned = self._running.get(request_id)
            if owned is None or owned.owner_id != owner_id:
                return False
        reaped, detail = _stop_owned(owned.process)
        with self._lock:
            if self._running.get(request_id) is owned:
                owned.termination_reason = "" if reaped else detail
                if reaped:
                    self._running.pop(request_id, None)
        return reaped

    def cancel(self, request_id: str, owner_id: str) -> bool:
        """True means a matching owned process was reaped, not only signaled."""
        with self._lock:
            owned = self._running.get(request_id)
            if owned is None or owned.owner_id != owner_id:
                return False
            owned.cancel.request("interrupt", reason="nextgen_cancel")
        return self._stop(request_id, owner_id, "cancelled")

    def _result(self, spec: ExecutorSpec, status: str, reason: str,
                observation: BudgetObservation, **metadata: str) -> ExecutionResult:
        return ExecutionResult(spec.request_id, status, reason, observation, **metadata)

    def _finish(self, request_id: str, result: ExecutionResult, *,
                attempt: Path | None, candidate: Path | None, sealed: bool,
                spec: ExecutorSpec) -> ExecutionResult:
        """Cleanup is bounded and cannot silently erase a failed/unknown child."""
        bounded = deadline_scope(time.monotonic() + 5.0)
        bounded.__enter__()
        if attempt is None:
            bounded.__exit__(None, None, None)
            return result
        try:
            with self._lock:
                live = self._running.get(request_id)
            if live is not None:
                observation = BudgetObservation(
                    allocated_seconds=result.budget.allocated_seconds,
                    remaining_seconds=result.budget.remaining_seconds,
                    allocated_cycles=result.budget.allocated_cycles,
                    remaining_cycles=result.budget.remaining_cycles,
                    steps_reported=result.budget.steps_reported,
                    remaining_steps=result.budget.remaining_steps,
                    stop_reason="termination_unconfirmed")
                result = ExecutionResult(request_id, "inconclusive", "termination_unconfirmed",
                                         observation, diagnostic_path=str(attempt) if attempt else "")
                if attempt is not None:
                    atomic_write_text(attempt / "child-liveness.json", canonical({
                        "format": "nextgen.executor-liveness.v1", "request_id": request_id,
                        "state": "unknown", "reason": live.termination_reason or "termination_unconfirmed"
                    }).decode("utf-8"), encoding="utf-8")
            else:
                if result.diagnostic_path:
                    try:
                        raw, _digest, _info = safe_open_read_bytes(attempt, "failure-diagnostic.json", max_bytes=65536)
                        if raw:
                            assert_reviewable_bytes(raw)
                    except (OSError, ToolError, UnicodeError):
                        result = ExecutionResult(request_id, "inconclusive", "attempt_evidence_unreadable",
                                                 result.budget, diagnostic_path=str(attempt) if attempt else "")
                if result.status != "candidate_ready" and attempt is not None and not sealed:
                    try:
                        proof = _cleanup_allocation(spec, attempt, candidate)
                        result = ExecutionResult(result.request_id, result.status, result.reason, result.budget,
                                                 diagnostic_path=proof)
                    except (OSError, ReviewError, ValueError, UnicodeError):
                        result = ExecutionResult(request_id, "inconclusive", "owned_cleanup_failed",
                                                 result.budget, diagnostic_path=str(attempt))
            return _persist_result(spec, result)
        except (OSError, ReviewError, ValueError) as exc:
            result = ExecutionResult(request_id, "inconclusive",
                                     getattr(exc, "code", "owned_cleanup_failed"), result.budget,
                                     diagnostic_path=str(attempt) if attempt else "")
            return _persist_result(spec, result)
        finally:
            bounded.__exit__(None, None, None)

    def _run_child(self, spec: ExecutorSpec, proc: subprocess.Popen[bytes], deadline: float,
                   child_deadline: float, token: CancelToken, stdout: Any, stderr: Any) -> str:
        with self._lock:
            self._running[spec.request_id] = _OwnedProcess(proc, spec.owner_id, token)
        try:
            # The captured spawn-owned PGID is retained even when a quick leader
            # has already exited; a getpgid(leader) probe cannot prove group exit.
            # OwnedChild performs any live-leader ownership check and group proof.
            while True:
                if token.is_set:
                    reaped = self._stop(spec.request_id, spec.owner_id, "cancelled")
                    with self._lock:
                        removed_after_reap = spec.request_id not in self._running
                    if reaped or removed_after_reap:
                        raise ReviewError("cancelled", status="cancelled")
                    raise ReviewError("termination_unconfirmed")
                output_overrun = os.fstat(stdout.fileno()).st_size > MAX_PROCESS_OUTPUT_BYTES \
                    or os.fstat(stderr.fileno()).st_size > MAX_PROCESS_OUTPUT_BYTES
                if output_overrun:
                    if self._stop(spec.request_id, spec.owner_id, "builder_output_exceeded"):
                        raise ReviewError("builder_output_exceeded", status="rejected")
                    raise ReviewError("termination_unconfirmed")
                remaining = min(deadline - self._clock(), child_deadline - time.monotonic())
                if remaining <= 0:
                    if self._stop(spec.request_id, spec.owner_id, "builder_timeout"):
                        raise ReviewError("builder_timeout")
                    raise ReviewError("termination_unconfirmed")
                if proc.poll() is not None:
                    # Reveal and clean the exact owned group BEFORE ownership is
                    # forgotten, including an immediate zero or nonzero leader exit.
                    proof = _stop_owned(proc)
                    if not proof[0]:
                        with self._lock:
                            owned = self._running.get(spec.request_id)
                            if owned is not None:
                                owned.termination_reason = proof[1] or "termination_unconfirmed"
                        raise ReviewError("termination_unconfirmed")
                    with self._lock:
                        self._running.pop(spec.request_id, None)
                    return "exited"
                try:
                    proc.wait(timeout=min(0.1, remaining))
                except subprocess.TimeoutExpired:
                    continue
        finally:
            # Monitoring/read exceptions cannot bypass the same owned-group
            # cleanup used by success, cancellation, cap and timeout paths.
            with self._lock:
                owned = self._running.get(spec.request_id)
            if owned is not None and owned.process is proc:
                stopped, detail = _stop_owned(proc)
                with self._lock:
                    still_owned = self._running.get(spec.request_id) is owned
                    if still_owned:
                        owned.termination_reason = "" if stopped else detail or "termination_unconfirmed"
                        if stopped:
                            self._running.pop(spec.request_id, None)
                if not stopped and still_owned:
                    raise ReviewError("termination_unconfirmed")

    def run(self, spec: ExecutorSpec) -> ExecutionResult:
        started = self._clock()
        deadline = started + spec.budget.seconds
        scope = deadline_scope(deadline, self._clock)
        scope.__enter__()
        observation = BudgetObservation(allocated_seconds=spec.budget.seconds,
                                        remaining_seconds=max(0.0, spec.budget.seconds - (self._clock() - started)),
                                        allocated_cycles=spec.budget.cycles, remaining_cycles=spec.budget.cycles,
                                        remaining_steps=spec.budget.steps)
        if self._cancel_check is not None and self._cancel_check():
            scope.__exit__(None, None, None)
            return self._result(spec, "rejected", "cancelled_before_start", observation)
        candidate: Path | None = None
        attempt: Path | None = None
        sealed = False
        source = Path(spec.source_repository).resolve(strict=False)
        state = Path(spec.state_root).resolve(strict=False)
        try:
            _deadline_checkpoint()
            assert_reviewable_text(spec.goal)
            work_root = Path(spec.work_root).resolve(strict=False)
            if work_root.is_relative_to(source) or state.is_relative_to(source):
                raise ReviewError("state_inside_source")
            if not source.is_dir():
                raise ReviewError("source_inaccessible")
            base = _commit(source, spec.parent_sha)
            if _git(source, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching", text=True):
                raise ReviewError("source_dirty", status="rejected")
            if Path(spec.work_root).is_symlink() or Path(spec.state_root).is_symlink():
                raise ReviewError("state_symlink")
            workspace = _BoundedWorkspace(work_root, git_repository=source)
            state.mkdir(parents=True, mode=0o700)
            pending_attempt = state / spec.request_id
            if pending_attempt.exists() or (state / "results" / (spec.request_id + ".json")).exists() \
                    or (state / "evidence" / (spec.request_id + ".json")).exists():
                raise ReviewError("duplicate_attempt")
            pending_attempt.mkdir(mode=0o700)
            attempt = pending_attempt
            candidate = workspace.materialize(spec.request_id, base, 1, (), None).resolve()
            _deadline_checkpoint()
            if not Path(candidate).is_dir() or candidate.is_symlink():
                raise ReviewError("foreign_candidate_path")
            with _attempt_lock(attempt, spec):
                (attempt / "candidate-path").write_text(str(candidate), encoding="utf-8")
                request_file = attempt / "executor-request.json"
                atomic_write_text(request_file, canonical(spec.as_dict()).decode("utf-8"), encoding="utf-8")
                remaining_before_child = spec.budget.seconds - (self._clock() - started)
                if remaining_before_child <= 0:
                    raise ReviewError("executor_deadline_exceeded")
                child_deadline = time.monotonic() + remaining_before_child
                (attempt / "child-deadline").write_text(repr(child_deadline), encoding="ascii")
                token = CancelToken()
                env = _child_environment(attempt)
                command = [sys.executable, "-I", "-B", "-c",
                           "import sys; sys.path[:0]=" + repr(env["PYTHONPATH"].split(os.pathsep))
                           + "; from sqwidix.nextgen_executor import _child_main; raise SystemExit(_child_main(sys.argv[1]))",
                           str(request_file)]
                with _private_capture(attempt, "builder.stdout") as stdout, _private_capture(attempt, "builder.stderr") as stderr:
                    proc = self._spawn(command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       cwd=candidate, env=env, shell=False, start_new_session=True)
                    self._run_child(spec, proc, deadline, child_deadline, token, stdout, stderr)
                observation = BudgetObservation(allocated_seconds=spec.budget.seconds,
                                                remaining_seconds=max(0.0, spec.budget.seconds - (self._clock() - started)),
                                                allocated_cycles=spec.budget.cycles, remaining_cycles=spec.budget.cycles,
                                                remaining_steps=spec.budget.steps)
                if proc.returncode != 0:
                    _deadline_checkpoint()
                    child_error = _child_error_kind(attempt)
                    reason = "profile_unavailable" if child_error == "AdapterUnavailable" else child_error if child_error in {
                        "executor_deadline_exceeded", "journal_evidence_exceeded", "journal_evidence_unreadable"
                    } else "adapter_failed"
                    raise ReviewError(reason)
                raw, _result_digest, _result_info = safe_open_read_bytes(attempt, "child-result.json", max_bytes=MAX_RESULT_BYTES)
                obj = mapping(json.loads(raw), {"format", "reports", "journals", "provider_identity", "model_identity", "model_routes", "steps", "cycles"}, "child_result")
                body, steps, cycles = _builder_body(spec, obj, attempt, _git(candidate, "rev-parse", "HEAD", text=True).strip())
                _deadline_checkpoint()
                observation = BudgetObservation(allocated_seconds=spec.budget.seconds,
                                                remaining_seconds=max(0.0, spec.budget.seconds - (self._clock() - started)),
                                                allocated_cycles=spec.budget.cycles, remaining_cycles=spec.budget.cycles - cycles,
                                                steps_reported=steps, remaining_steps=spec.budget.steps - steps)
                snapshot = CandidateSnapshot.capture(source, candidate, request_id=spec.request_id, parent_sha=base,
                                                     builder_body=body, readonly=True)
                _deadline_checkpoint()
                artifact = ReviewArtifact.create(attempt / "artifact", snapshot)
                sealed = True  # create returned a complete immutable artifact
                _deadline_checkpoint()
                result = self._result(spec, "candidate_ready", "real_run_task_finished", observation,
                                      artifact_path=str(artifact.path), candidate_sha=snapshot.candidate_sha,
                                      builder_provider_identity=obj["provider_identity"], builder_model_identity=obj["model_identity"])
                # A sealed artifact must survive an expired later return path;
                # its bytes, hashes, and input are opened for validation.
                artifact.validated_read()
                _deadline_checkpoint()
                return self._finish(spec.request_id, result, attempt=attempt, candidate=candidate, sealed=True, spec=spec)
        except ReviewError as exc:
            observation = BudgetObservation(allocated_seconds=observation.allocated_seconds,
                                            remaining_seconds=max(0.0, deadline - self._clock()),
                                            allocated_cycles=observation.allocated_cycles,
                                            remaining_cycles=observation.remaining_cycles,
                                            steps_reported=observation.steps_reported,
                                            remaining_steps=observation.remaining_steps,
                                            stop_reason=exc.code)
            reason = {"source_dirty": "source_dirty", "missing_sha": "missing_sha",
                      "foreign_candidate_path": "foreign_candidate_path"}.get(exc.code, exc.code)
            _record_executor_diagnostic(attempt, spec.request_id, exc)
            result = self._result(spec, exc.status, reason, observation)
            return self._finish(spec.request_id, result, attempt=attempt, candidate=candidate,
                                sealed=sealed, spec=spec)
        except subprocess.TimeoutExpired:
            result = self._result(spec, "inconclusive", "builder_timeout", observation)
            return self._finish(spec.request_id, result, attempt=attempt, candidate=candidate, sealed=sealed, spec=spec)
        except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
            _record_executor_diagnostic(attempt, spec.request_id, exc)
            result = self._result(spec, "inconclusive", "builder_failed", observation)
            return self._finish(spec.request_id, result, attempt=attempt, candidate=candidate, sealed=sealed, spec=spec)
        finally:
            scope.__exit__(None, None, None)


__all__ = ["AdapterUnavailable", "Budget", "ExecutionResult", "ExecutorSpec", "NextGenExecutor", "configured_builder", "unconfigured_builder"]


if __name__ == "__main__":
    raise SystemExit(_child_main(sys.argv[1]))
