from __future__ import annotations

import json
import os
import os
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

# This test module is also a deterministic, local-only builder adapter for the
# spawned process. It composes the *real* run_task with no HTTP model/provider.
from conftest import FakeModel, act, make_config, make_deps
from sqwidix.nextgen_executor import AdapterUnavailable, ExecutorSpec, NextGenExecutor
from sqwidix.nextgen_review_artifact import CandidateSnapshot, ReviewArtifact
from sqwidix.nextgen_review_models import Budget, ReviewError


def fixture_builder(spec: ExecutorSpec, candidate: Path, state: Path):
    # Production's -I -B children must not write bytecode. Direct _child tests
    # share this fixture inside ordinary pytest, outside that isolated contract.
    if sys.flags.isolated:
        assert sys.dont_write_bytecode is True
    cfg = make_config(state / "config-fixture",
                      instructions={"enabled": False}, git={"auto_commit": "per_task"})
    assert cfg.git.auto_commit == "per_task"
    value = "3" if "repair" in spec.request_id else "2"
    if "bounded-second-cycle" in spec.goal:
        cfg = replace(cfg, limits=replace(cfg.limits, steps=1))
    summary = "untrusted-test-report" if "report-marker" in spec.goal else "value fixture verified"
    model = FakeModel([act("write", path="fixture.py", content="value = " + value + "\n"),
                       act("read", path="fixture.py"),
                       act("finish", summary=summary, limitations="local fixture only"),
                       act("finish", summary="value fixture verified", limitations="local fixture only")])
    if "stream-evidence" in spec.goal:
        print("local stdout fixture", flush=True)
    return cfg, make_deps(model=model)[0]


def unavailable_builder(spec: ExecutorSpec, candidate: Path, state: Path):
    raise AdapterUnavailable("profile_unavailable")


def hanging_builder(spec: ExecutorSpec, candidate: Path, state: Path):
    # Parent owns the process-group timeout; no unbounded test wait is required.
    time.sleep(30)
    raise AssertionError("timeout should terminate this child")


def _write_owned_worker_pid(state: Path, observation_path: Path | None = None) -> dict[str, int]:
    """Local child fixture leaves a TERM-resistant member in its inherited PGID."""
    import select
    import signal
    read_fd, write_fd = os.pipe()
    worker = None
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        worker = subprocess.Popen(
            [sys.executable, "-I", "-c",
             "import os,signal,sys; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
             "os.write(int(sys.argv[1]), b'R'); import time; time.sleep(30)", str(write_fd)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=False, pass_fds=(write_fd,))
        os.close(write_fd)
        write_fd = -1
        assert select.select([read_fd], [], [], 5)[0], "owned worker did not become TERM-resistant"
        assert os.read(read_fd, 1) == b"R"
        assert worker.poll() is None and os.getpgid(worker.pid) == os.getpgrp() != os.getppid()
        observation = {"pgid": os.getpgrp(), "worker": worker.pid}
        os.chmod(state, 0o700)
        raw = json.dumps(observation)
        for path in (state / "worker.json", observation_path):
            if path is None:
                continue
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            descriptor = os.open(path, flags, 0o600)
            try:
                os.write(descriptor, raw.encode("ascii"))
            finally:
                os.close(descriptor)
        return observation
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
    return observation


def _record_worker_observation(state: Path, destination: Path) -> None:
    """Test-only callback reports real IDs outside the disposable allocation."""
    raw = json.loads((state / "worker.json").read_text(encoding="ascii"))
    assert raw["pgid"] == os.getpgrp() and raw["pgid"] != os.getppid()
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, json.dumps(raw).encode("ascii"))
    finally:
        os.close(descriptor)


def failed_leader_builder(spec: ExecutorSpec, candidate: Path, state: Path):
    assert spec.config_ref is not None
    observation = Path(json.loads(Path(spec.config_ref).read_text(encoding="utf-8"))["observation_path"])
    _write_owned_worker_pid(state)
    _record_worker_observation(state, observation)
    raise RuntimeError("private synthetic builder leader failure")


def successful_leader_with_worker_builder(spec: ExecutorSpec, candidate: Path, state: Path):
    from dataclasses import replace
    assert spec.config_ref is not None
    observation = Path(json.loads(Path(spec.config_ref).read_text(encoding="utf-8"))["observation_path"])
    _write_owned_worker_pid(state)
    cfg, deps = fixture_builder(spec, candidate, state)
    recorded = []
    def observe(_seq, _kind, _text):
        if not recorded:
            _record_worker_observation(state, observation)
            recorded.append(True)
    return cfg, replace(deps, observer=observe)


def git(argv: list[str], cwd: Path) -> str:
    return subprocess.check_output(argv, cwd=cwd, text=True,
                                  env={**os.environ, "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@invalid",
                                       "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@invalid"}).strip()


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, str, Path]:
    root = tmp_path / "repository"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "fixture.py").write_text("value = 1\n", encoding="utf-8")
    git(["git", "add", "fixture.py"], root)
    git(["git", "commit", "-qm", "base"], root)
    base = git(["git", "rev-parse", "HEAD"], root)
    check = tmp_path / "check.py"
    check.write_text("from pathlib import Path\nassert 'run_task' in Path('builder-report.json').read_text()\n", encoding="utf-8")
    return root, base, check


def spec(repository: tuple[Path, str, Path], name: str, *, seconds: float = 12,
         adapter: str = "test_nextgen_executor:fixture_builder") -> ExecutorSpec:
    root, base, _ = repository
    return ExecutorSpec(
        request_id=name, owner_id="executor-test", source_repository=str(root), parent_sha=base,
        goal="make a bounded local fixture change", work_root=str(root.parent / "work"),
        state_root=str(root.parent / (name + "-state")), budget=Budget(seconds=seconds, steps=8, cycles=1),
        runtime_adapter=adapter, expected_model_identity="local")


def test_real_run_task_produces_clean_read_only_candidate(repository):
    request = spec(repository, "happy")
    result = NextGenExecutor().run(request)
    assert result.status == "candidate_ready", result.as_dict()
    assert result.builder_model_identity == "local"
    assert result.builder_provider_identity.endswith("FakeModel")
    assert result.budget.steps_reported >= 1
    body = ReviewArtifact.load(Path(result.artifact_path))
    body.candidate.validate()
    candidate = Path(body.candidate.candidate_path)
    view = body
    assert view.candidate.parent_sha == request.parent_sha
    assert view.candidate.candidate_sha != request.parent_sha
    session = Path(request.state_root) / request.request_id / "runtime" / "sessions"
    assert session.is_dir()
    assert len(list(session.iterdir())) == 1


def test_real_isolated_child_disables_bytecode_with_environment_opt_in(repository):
    request = spec(repository, "bytecode-disabled")
    real_spawn = subprocess.Popen
    observed = []

    def spawn(command, **kwargs):
        assert command[1:4] == ["-I", "-B", "-c"]
        kwargs["env"]["PYTHONDONTWRITEBYTECODE"] = "0"
        assert kwargs["env"]["PYTHONNOUSERSITE"] == "1"
        observed.append(command)
        return real_spawn(command, **kwargs)

    result = NextGenExecutor(spawn=spawn).run(request)
    assert result.status == "candidate_ready", result.as_dict()
    assert len(observed) == 1
    view = ReviewArtifact.load(Path(result.artifact_path))
    candidate = Path(view.candidate.candidate_path)
    assert git(["git", "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching"], candidate) == ""


@pytest.mark.parametrize("untracked", [False, True])
def test_source_dirty_and_untracked_are_rejected_before_worktree(repository, untracked):
    root, _, _ = repository
    if untracked:
        (root / "mysterious.py").write_text("unreviewed = True\n", encoding="utf-8")
    else:
        (root / "fixture.py").write_text("value = 2\n", encoding="utf-8")
    result = NextGenExecutor().run(spec(repository, "dirty"))
    assert result.status == "rejected"
    assert result.reason == "source_dirty"
    assert not Path(spec(repository, "dirty").work_root).exists()


def test_missing_sha_and_foreign_candidate_path_are_typed(repository, tmp_path):
    request = spec(repository, "missing")
    request = ExecutorSpec.parse({**request.as_dict(), "parent_sha": "f" * 40,
                                 "runtime_adapter": "test_nextgen_executor:unavailable_builder"})
    result = NextGenExecutor().run(request)
    assert result.status == "rejected"
    # No foreign path cleanup, even if caller named a live directory.
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "important").write_text("do not remove", encoding="utf-8")
    candidate = foreign
    with pytest.raises(ReviewError):
        CandidateSnapshot.capture(repository[0], candidate, request_id="foreign", parent_sha=repository[1],
                                  builder_body="{}", readonly=False)
    assert (foreign / "important").is_file()


def test_unavailable_profile_is_inconclusive_not_candidate(repository):
    result = NextGenExecutor().run(spec(repository, "no-profile", adapter="test_nextgen_executor:definitely_missing_builder"))
    assert result.status == "inconclusive"
    assert result.reason == "profile_unavailable"


def test_explicit_adapter_unavailable_is_not_candidate(repository):
    result = NextGenExecutor().run(spec(repository, "no-profile", adapter="test_nextgen_executor:unavailable_builder"))
    assert result.status == "inconclusive"
    assert result.reason == "profile_unavailable"


def _assert_exact_group_empty(pgid: int) -> None:
    assert type(pgid) is int and pgid > 1 and pgid != os.getpgrp()
    with pytest.raises(ProcessLookupError):
        os.killpg(pgid, 0)


def _cleanup_exact_group(pgid: int) -> None:
    """Always clean only the unique group created by this private fixture."""
    assert type(pgid) is int and pgid > 1 and pgid != os.getpgrp()
    import signal
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return
    end = time.monotonic() + 5
    while time.monotonic() < end:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.025)
    raise AssertionError("private owned process-group cleanup did not empty")


@pytest.mark.parametrize(
    "adapter,expected_status,expected_reason",
    [("failed_leader_builder", "inconclusive", "adapter_failed"),
     ("successful_leader_with_worker_builder", "candidate_ready", "real_run_task_finished")],
)
def test_builder_leader_exit_accounts_for_whole_owned_group(repository, adapter, expected_status, expected_reason,
                                                            monkeypatch):
    root, _base, _check = repository
    request_root = root.parent
    fixture_config = request_root / "observed-fixture.json"
    observation_path = request_root / "owned-worker-observation.json"
    fixture_config.write_text(json.dumps({"observation_path": str(observation_path)}), encoding="utf-8")
    request = replace(spec(repository, "leader-" + expected_status,
                           adapter="test_nextgen_executor:" + adapter),
                      config_ref=str(fixture_config))
    pgid = None
    executor = NextGenExecutor()
    try:
        started = time.monotonic()
        result = executor.run(request)
        assert time.monotonic() - started < 8
        assert observation_path.is_file()
        observation = json.loads(observation_path.read_text(encoding="ascii"))
        assert set(observation) == {"pgid", "worker"}
        pgid = observation["pgid"]
        parent_groups = {os.getpgrp(), os.getpgid(os.getppid())}
        assert observation["pgid"] not in parent_groups
        assert observation["pgid"] != os.getppid()
        _assert_exact_group_empty(pgid)
        assert result.status == expected_status and result.reason == expected_reason, result.as_dict()
        assert request.request_id not in executor._running
        result_path = Path(result.execution_result_path)
        assert result_path.is_file()
        assert json.loads(result_path.read_text(encoding="utf-8"))["status"] == expected_status
        if expected_status == "inconclusive":
            proof = json.loads(Path(result.diagnostic_path).read_text(encoding="utf-8"))
            assert proof["execution_state"] == "terminated"
            assert not any(item["path"] == "child-liveness.json" for item in proof["files"])
    finally:
        if pgid is not None:
            _cleanup_exact_group(pgid)


def test_builder_monitor_exception_still_cleans_the_owned_group(repository, tmp_path):
    import select
    import signal
    from sqwidix.stop import CancelToken

    request = spec(repository, "builder-monitor-fault")
    observation_path = tmp_path / "builder-monitor-observation.json"
    paths = [str(Path(__file__).parents[1] / "src"), str(Path(__file__).parent)]
    read_fd, write_fd = os.pipe()
    command = ("import os,signal,sys; assert sys.dont_write_bytecode is True; sys.path[:0]=" + repr(paths)
               + "; from pathlib import Path; from test_nextgen_executor import _write_owned_worker_pid;"
               + "_write_owned_worker_pid(Path(" + repr(str(tmp_path / "runtime")) + "), Path("
               + repr(str(observation_path)) + ")); signal.signal(signal.SIGTERM, signal.SIG_IGN);"
               + "os.write(int(sys.argv[1]), b'R'); signal.pause()")
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", command, str(write_fd)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(write_fd,))
    os.close(write_fd)
    executor = NextGenExecutor()

    class FailedOutputObservation:
        def fileno(self):
            raise OSError("private synthetic output-monitor failure")

    try:
        assert select.select([read_fd], [], [], 5)[0], "builder worker did not become TERM-resistant"
        assert os.read(read_fd, 1) == b"R"
        assert json.loads(observation_path.read_text(encoding="ascii"))["pgid"] == proc.pid
        with pytest.raises(OSError, match="output-monitor"):
            executor._run_child(request, proc, time.monotonic() + 8, time.monotonic() + 8,
                                CancelToken(), FailedOutputObservation(), FailedOutputObservation())
        assert request.request_id not in executor._running
        _assert_exact_group_empty(proc.pid)
    finally:
        os.close(read_fd)
        _cleanup_exact_group(proc.pid)


def test_timeout_terminates_candidate_process_group(repository):
    request = spec(repository, "timeout", seconds=0.4, adapter="test_nextgen_executor:hanging_builder")
    result = NextGenExecutor().run(request)
    assert result.status == "inconclusive"
    assert result.reason in {"builder_timeout", "executor_deadline_exceeded"}
    assert not (Path(request.state_root) / request.request_id).exists()
    assert not (Path(request.work_root) / request.request_id).exists()
    proof = json.loads(Path(result.diagnostic_path).read_text(encoding="utf-8"))
    assert proof["execution_state"] == "terminated"


def test_cancel_before_and_during_builder(repository):
    token = threading.Event()
    token.set()
    before = NextGenExecutor(cancel_check=token.is_set)
    assert not before.cancel("cancel-before", "executor-test")
    result = before.run(spec(repository, "cancel-before"))
    assert result.status == "rejected"
    assert result.reason == "cancelled_before_start"
    executor = NextGenExecutor()
    outcome = []
    request = spec(repository, "cancel-running", seconds=10, adapter="test_nextgen_executor:hanging_builder")
    thread = threading.Thread(target=lambda: outcome.append(executor.run(request)))
    thread.start()
    deadline = time.monotonic() + 3
    while not executor._running and time.monotonic() < deadline:
        time.sleep(0.01)
    assert executor._running
    assert executor.cancel("cancel-running", "executor-test")
    thread.join(timeout=4)
    assert not thread.is_alive()
    assert outcome[0].status == "cancelled"
    assert outcome[0].reason == "cancelled"
    assert not (Path(request.state_root) / request.request_id).exists()
    assert not (Path(request.work_root) / request.request_id).exists()
    assert Path(outcome[0].diagnostic_path).is_file()


def test_direct_child_receives_real_remaining_deadline(repository, tmp_path, monkeypatch):
    """Reach the configured child directly; never use the unavailable seam as coverage."""
    import sqwidix.nextgen_executor as module
    from sqwidix.distributed.worktree import Workspace
    from sqwidix.nextgen_review_artifact import _git
    repo, base, _ = repository
    request = ExecutorSpec.parse({**spec(repository, "direct-deadline").as_dict(),
                                  "request_id": "direct-deadline", "goal": "bounded-second-cycle",
                                  "budget": {"seconds": 12, "steps": 8, "cycles": 2}})
    root = Workspace(repo.parent / "direct-work", git_repository=repo).materialize(
        request.request_id, base, 1, (), None).resolve()
    runtime = tmp_path / "direct-child-runtime"
    runtime.mkdir(mode=0o700)
    deadline = time.monotonic() + 20.0
    original, seen = module.run_task, []
    def checked_run_task(cfg, deps, goal, session_id):
        now = time.monotonic()
        # The runtime-call observation itself takes nonzero time; the bound must
        # match the deadline consumed immediately before entering run_task.
        assert 0 < cfg.limits.seconds <= deadline - now + 0.05
        seen.append((session_id, cfg.limits.seconds, now))
        return original(cfg, deps, goal, session_id)
    monkeypatch.setattr(module, "run_task", checked_run_task)
    result = module._child(request, root, runtime, deadline)
    assert result.cycles == 2
    assert [row[0] for row in seen] == ["builder-direct-deadline-0", "builder-direct-deadline-1"]
    assert seen[0][2] < seen[1][2] and seen[0][1] >= seen[1][1]
    assert _git(root, "rev-parse", "HEAD", text=True).strip() != base
    def unexpected_adapter(_):
        raise AssertionError("expired deadline must not invoke the configured adapter")
    monkeypatch.setattr(module, "_load_adapter", unexpected_adapter)
    with pytest.raises(ReviewError, match="executor_deadline_exceeded"):
        module._child(request, root, runtime, time.monotonic() - 0.001)


def test_raw_run_task_reports_journals_and_streams_are_preserved(repository):
    previous = os.umask(0)
    try:
        _raw_run_task_reports_journals_and_streams_are_preserved(repository)
    finally:
        os.umask(previous)


def _raw_run_task_reports_journals_and_streams_are_preserved(repository):
    import base64
    import hashlib

    request = ExecutorSpec.parse({**spec(repository, "raw-evidence").as_dict(),
                                  "goal": "bounded-second-cycle stream-evidence",
                                  "budget": {"seconds": 12, "steps": 8, "cycles": 2}})
    result = NextGenExecutor().run(request)
    assert result.status == "candidate_ready", result.as_dict()
    for name in ("builder.stdout", "builder.stderr"):
        raw = Path(request.state_root) / request.request_id / name
        assert raw.stat().st_mode == stat.S_IFREG | 0o600
    view = ReviewArtifact(Path(result.artifact_path)).validated_read()
    body = json.loads(view.candidate.builder_body)
    assert body["runner"] == "sqwidix.loop.run_task"
    assert len(body["cycle_reports"]) == 2
    assert [row["stop_reason"] for row in body["cycle_reports"]] == ["steps", "finish"]
    assert body["delegate"]["reports"] == body["cycle_reports"]
    child = json.loads((Path(request.state_root) / request.request_id / "child-result.json").read_text())
    assert child["reports"] == body["cycle_reports"]
    assert len(body["journals"]) == 6
    for journal in body["journals"]:
        raw = base64.b64decode(journal["content_base64"], validate=True)
        assert hashlib.sha256(raw).hexdigest() == journal["sha256"]
        assert len(raw) == journal["bytes"]
    session, observer, stdout = body["journals"][0], body["journals"][1], body["journals"][-2]
    assert base64.b64decode(session["content_base64"]).startswith(b"{")
    assert b'"kind"' in base64.b64decode(observer["content_base64"])
    assert base64.b64decode(stdout["content_base64"]) == b"local stdout fixture\n"


def test_goal_and_model_report_secret_content_fail_closed(repository, monkeypatch):
    def detector(value):
        return "untrusted-test-report" in value or "untrusted-test-goal" in value

    monkeypatch.setattr("sqwidix.nextgen_review_artifact.contains_secret", detector)
    goal = ExecutorSpec.parse({**spec(repository, "secret-goal").as_dict(), "goal": "untrusted-test-goal"})
    failed_goal = NextGenExecutor().run(goal)
    assert failed_goal.status == "rejected"
    assert failed_goal.reason == "secret_content_unreviewable"
    assert not Path(goal.state_root).exists()
    request = ExecutorSpec.parse({**spec(repository, "secret-report").as_dict(), "goal": "report-marker"})
    failed_report = NextGenExecutor().run(request)
    assert failed_report.status == "rejected", failed_report.as_dict()
    assert failed_report.reason == "secret_content_unreviewable"
    assert not (Path(request.state_root) / request.request_id).exists()
    assert not (Path(request.work_root) / request.request_id).exists()
    proof = json.loads(Path(failed_report.diagnostic_path).read_text(encoding="utf-8"))
    for row in proof["files"]:
        if "omitted_reason" in row:
            assert not {"sha256", "content_base64"} & set(row)
    assert any(row.get("omitted_reason") == "secret_content_unreviewable" for row in proof["files"])


def test_size_only_unreviewable_attempt_evidence_retains_no_digest_or_content(repository):
    from sqwidix.nextgen_executor import _persist_cleanup_evidence
    request = spec(repository, "size-only-evidence")
    state = Path(request.state_root)
    state.mkdir(mode=0o700)
    attempt = state / request.request_id
    attempt.mkdir(mode=0o700)
    (attempt / "oversized-child-result.json").write_bytes(b"x" * (16 * 1024 * 1024 + 1))
    proof = _persist_cleanup_evidence(request, attempt)
    body = json.loads(Path(proof).read_text(encoding="utf-8"))
    assert body["execution_state"] == "terminated"
    row = body["files"][0]
    assert row["bytes"] == 16 * 1024 * 1024 + 1
    assert row["omitted_reason"] == "artifact_text_unreviewable"
    assert not {"sha256", "content_base64", "digest"} & set(row)
    assert Path(proof).stat().st_mode & 0o177 == 0


def test_elapsed_deadline_after_candidate_seal_preserves_immutable_artifact(repository, monkeypatch):
    now = [1000.0]
    request = ExecutorSpec.parse({**spec(repository, "post-seal-timeout").as_dict(),
                                  "budget": {"seconds": 10, "steps": 8, "cycles": 1}})
    actual_create = ReviewArtifact.create

    def create_and_expire(root, snapshot):
        artifact = actual_create(root, snapshot)
        artifact.validated_read()  # The complete seal is independently readable.
        now[0] = 1010.0  # Expire after, not during, the immutable seal.
        return artifact

    monkeypatch.setattr("sqwidix.nextgen_executor.ReviewArtifact.create", create_and_expire)
    result = NextGenExecutor(clock=lambda: now[0]).run(request)
    assert result.status == "inconclusive", result.as_dict()
    assert result.reason == "executor_deadline_exceeded"
    assert result.budget.remaining_seconds <= 0
    artifact = Path(request.state_root) / request.request_id / "artifact" / "envelope.json"
    reopened = ReviewArtifact(artifact).validated_read()
    assert reopened.candidate.parent_sha == request.parent_sha
    assert Path(reopened.candidate.candidate_path).is_dir()
    assert not (Path(request.state_root) / "evidence" / (request.request_id + ".json")).exists()


def test_deadline_before_first_work_is_typed_and_leaves_source_untouched(repository, monkeypatch):
    request = ExecutorSpec.parse({**spec(repository, "pre-start-timeout").as_dict(),
                                  "budget": {"seconds": 1e-300, "steps": 8, "cycles": 1}})
    monkeypatch.setattr("sqwidix.nextgen_executor._load_adapter",
                        lambda _: (_ for _ in ()).throw(AssertionError("adapter must not be reached")))
    original = (Path(request.source_repository) / "fixture.py").read_bytes()
    result = NextGenExecutor(clock=lambda: 1000.0).run(request)
    assert result.status == "inconclusive"
    assert result.reason == "executor_deadline_exceeded"
    assert result.budget.remaining_seconds == 0
    assert (Path(request.source_repository) / "fixture.py").read_bytes() == original
    assert not Path(request.state_root).exists()


def test_child_error_read_is_bounded_and_symlink_safe(tmp_path: Path):
    from sqwidix.nextgen_executor import MAX_RESULT_BYTES, _child_error_kind

    result = tmp_path / "child-result.json"
    result.write_text('{"error": "AdapterUnavailable"}', encoding="utf-8")
    assert _child_error_kind(tmp_path) == "AdapterUnavailable"
    result.write_bytes(b"ordinary control")
    with result.open("ab") as stream:
        stream.truncate(MAX_RESULT_BYTES + 1)
    assert _child_error_kind(tmp_path) == ""
    result.unlink()
    outside = tmp_path.parent / "foreign-child-result.json"
    outside.write_text('{"error": "AdapterUnavailable"}', encoding="utf-8")
    result.symlink_to(outside)
    assert _child_error_kind(tmp_path) == ""


def test_real_worktree_git_uses_executor_deadline_not_fixed_timeout(repository, monkeypatch):
    import sqwidix.nextgen_executor as module

    bounded_git = module._bounded_git
    observed: list[float] = []

    def recording_git(root, args, timeout):
        if "worktree" in args and "add" in args:
            from sqwidix.nextgen_review_artifact import _runtime_deadline
            deadline = _runtime_deadline.get()
            assert deadline is not None
            observed.append(deadline - time.monotonic())
        return bounded_git(root, args, timeout)

    monkeypatch.setattr(module, "_bounded_git", recording_git)
    request = spec(repository, "bounded-worktree", seconds=6.0)
    result = NextGenExecutor().run(request)
    assert result.status == "candidate_ready", (result.status, result.reason)
    assert len(observed) == 1
    assert 0 < observed[0] < request.budget.seconds
    assert result.budget.remaining_seconds >= 0
    assert result.budget.allocated_seconds - result.budget.remaining_seconds <= request.budget.seconds


def test_expired_worktree_budget_fails_before_git(repository, tmp_path):
    from sqwidix.nextgen_executor import _BoundedWorkspace
    from sqwidix.nextgen_review_artifact import deadline_scope

    workspace = _BoundedWorkspace(tmp_path / "bounded-workspace", git_repository=repository[0])
    with deadline_scope(time.monotonic() - 0.01):
        with pytest.raises(ReviewError, match="executor_deadline_exceeded"):
            workspace._git("worktree", "list")


def test_sigterm_ignoring_real_child_needs_bounded_sigkill_and_reap(tmp_path):
    from sqwidix.nextgen_review_artifact import OwnedChild
    import signal

    read_fd, write_fd = os.pipe()
    proc = None
    try:
        proc = subprocess.Popen([sys.executable, "-I", "-c",
                                "import os,signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
                                "os.write(int(sys.argv[1]), b'R'); time.sleep(30)", str(write_fd)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, pass_fds=(write_fd,), close_fds=True)
        os.close(write_fd)
        import select
        assert select.select([read_fd], [], [], 5)[0], "owned fixture did not become ready"
        assert os.read(read_fd, 1) == b"R"
        child = OwnedChild(proc)
        started = time.monotonic()
        observation = child.terminate()
        elapsed = time.monotonic() - started
        assert observation.termination_proof == "wait_exit_proof"
        assert elapsed >= 0.4, "a SIGTERM-resistant child must reach the SIGKILL phase"
        assert elapsed < 3
        assert proc.returncode == -signal.SIGKILL
        assert proc.wait(timeout=0) == -signal.SIGKILL
        with pytest.raises(ProcessLookupError):
            os.getpgid(proc.pid)  # No live process remains: the child was reaped.
    finally:
        os.close(read_fd)
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)


def test_failed_kill_signal_preserves_owned_live_process_and_foreign_tree(tmp_path):
    from sqwidix.nextgen_review_artifact import OwnedChild
    import signal

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "important").write_text("preserved", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    try:
        def rejected_signal(_pgid, sig):
            raise PermissionError("deterministic signal-delivery fault, not a real OS credential")
        observation = OwnedChild(proc, signal_group=rejected_signal).terminate()
        assert observation.termination_proof == "unknown"
        assert observation.reason == "termination_signal_unconfirmed"
        assert observation.pid == proc.pid
        assert proc.poll() is None  # False was not converted into ownership release.
        assert (foreign / "important").read_text() == "preserved"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)


def test_failed_wait_preserves_live_ownership_and_does_not_escalate_false_proof(tmp_path, monkeypatch):
    from sqwidix.nextgen_review_artifact import OwnedChild
    import select
    import signal

    read_fd, write_fd = os.pipe()
    proc = None
    real_wait = None
    try:
        proc = subprocess.Popen([sys.executable, "-I", "-c",
                                 "import os,signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
                                 "os.write(int(sys.argv[1]), b'R'); time.sleep(30)", str(write_fd)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, pass_fds=(write_fd,), close_fds=True)
        os.close(write_fd)
        write_fd = -1
        assert os.getpgid(proc.pid) == proc.pid != os.getpgrp()
        assert select.select([read_fd], [], [], 5)[0], "owned fixture did not become TERM-resistant"
        ready = os.read(read_fd, 2)
        assert ready == b"R", f"owned fixture readiness was not exactly one byte: {ready!r}"
        os.close(read_fd)
        read_fd = -1
        real_wait = proc.wait

        def failed_wait(timeout):
            raise OSError("injected wait failure")

        monkeypatch.setattr(proc, "wait", failed_wait)
        child = OwnedChild(proc)
        observation = child.terminate()
        assert observation.termination_proof == "unknown"
        assert observation.reason == "child_exit_unconfirmed", observation.reason
        assert proc.poll() is None
        assert os.getpgid(proc.pid) == proc.pid
    finally:
        try:
            close_failure = None
            for descriptor in (read_fd, write_fd):
                if descriptor < 0:
                    continue
                try:
                    # Ownership of these raw FDs is retained: retry once, but
                    # preserve permanent faults until all cleanup has run.
                    for attempt in range(2):
                        try:
                            os.close(descriptor)
                            break
                        except OSError:
                            if attempt:
                                raise
                except OSError as exc:
                    close_failure = exc
            if close_failure is not None:
                raise close_failure
        finally:
            if proc is not None and proc.poll() is None:
                assert os.getpgid(proc.pid) == proc.pid != os.getpgrp()
                os.killpg(proc.pid, signal.SIGKILL)
                wait = proc.wait if real_wait is None else real_wait
                wait(timeout=3)



def test_workspace_subprocess_wait_is_clamped_decreases_and_expires(repository, tmp_path, monkeypatch):
    import sqwidix.nextgen_review_artifact as artifact
    from sqwidix.nextgen_executor import _BoundedWorkspace

    class Clock:
        value = 0.0

        def __call__(self):
            return self.value

        def advance(self, seconds):
            self.value += seconds

    clock = Clock()
    waits: list[float] = []
    finished = {"ratio": 0.5}

    class LocalGitProcess:
        def __init__(self):
            out_read, out_write = os.pipe()
            err_read, err_write = os.pipe()
            os.close(out_write)
            os.close(err_write)
            self.stdout = os.fdopen(out_read, "rb")
            self.stderr = os.fdopen(err_read, "rb")
            self.done = False

        def poll(self):
            return 0 if self.done else None

        def wait(self, timeout):
            waits.append(timeout)
            clock.advance(timeout * finished["ratio"] + finished.get("overrun", 0.0))
            self.done = True
            return 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.stdout.close()
            self.stderr.close()

    monkeypatch.setattr(artifact.subprocess, "Popen", lambda *args, **kwargs: LocalGitProcess())
    # This legacy clock test has no OS child. Supply its virtual process adapter
    # explicitly; real OwnedChild group-proof behavior is tested with real PGIDs
    # above and must not be inferred from this simulated wait sequence.
    class VirtualOwnedChild:
        def __init__(self, process):
            self.process = process
            self.pgid = 0
        def exited(self):
            return self.process.poll() is not None
        def wait(self, seconds):
            return self.process.wait(timeout=seconds)
        def terminate(self):
            if self.process.poll() != 0:
                raise ReviewError("child_exit_unconfirmed")
            return artifact.ChildExitObservation("wait_exit_proof")
    monkeypatch.setattr(artifact, "OwnedChild", VirtualOwnedChild)
    workspace = _BoundedWorkspace(tmp_path / "bounded-wait", git_repository=repository[0])
    with artifact.deadline_scope(0.25, clock):
        workspace._git("worktree", "list")
        workspace._git("worktree", "list")
        assert len(waits) == 2
        assert waits[0] <= 0.25
        assert waits[1] < waits[0]
        finished["ratio"] = 1.0
        finished["overrun"] = 0.001  # time consumed after the observed wait returns
        with artifact.deadline_scope(clock() + 0.25, clock):
            with pytest.raises(ReviewError, match="executor_deadline_exceeded"):
                workspace._git("worktree", "list")
    assert waits[-1] <= 0.25
