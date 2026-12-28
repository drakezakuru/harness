"""Integration tests: actual ReviewerSession + VerificationRunner, sealed git inputs."""
from __future__ import annotations

import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from sqwidix.model import ModelReply
from sqwidix.nextgen_review_artifact import CandidateSnapshot, ChildExitObservation, ReviewArtifact, make_read_only
from sqwidix.nextgen_review_models import Budget, Finding, PipelineResult, ReviewDecision, ReviewError, ReviewerProfile, RouteIdentity, read_result
from sqwidix.review_pipeline import (
    ReviewCall, ReviewPipeline, ReviewProcess, ReviewSpec, RouteReply, SessionReviewer, TrustedCheck,
)


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@localhost", *args],
                   cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def repository(tmp):
    root = tmp / "repository"
    root.mkdir()
    git(root, "init")
    (root / "fixture.txt").write_text("base\n")
    git(root, "add", "fixture.txt")
    git(root, "commit", "-m", "base")
    return root, subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def candidate(repo, tmp, name, *, parent=None, content="base\nnew\n"):
    parent = parent or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    root = tmp / name
    git(repo, "worktree", "add", "--detach", str(root), parent)
    (root / "fixture.txt").write_text(content)
    git(root, "add", "fixture.txt")
    git(root, "commit", "-m", name)
    snap = CandidateSnapshot.capture(repo, root, request_id=name, parent_sha=parent, builder_body="complete builder report")
    return ReviewArtifact.create(tmp / (name + "-artifact"), snap)


class LocalConfiguredGateway:
    """Two configured fixture routes; they are NOT claimed independent providers."""
    def __init__(self, modes=None, unavailable=(), *, control_path="", observed=None, observed_fallbacks=None):
        self.modes = dict(modes or {})
        self.unavailable = set(unavailable)
        self.control_path = control_path
        self.observed = dict(observed or {})
        self.observed_fallbacks = dict(observed_fallbacks or {})
        self.calls = []
        self.read_only = []

    def available(self, profile):
        return profile.profile_id not in self.unavailable

    def complete(self, profile, messages, *, remaining_seconds):
        assert sys.dont_write_bytecode is True
        self.calls.append((profile.profile_id, remaining_seconds))
        self.read_only.append(("fresh", tuple(messages)))
        if self.control_path and Path(self.control_path).is_file():
            self.modes.clear()
        if self.modes.get("technical" if profile.view == "technical" else profile.view) == "timeout":
            raise TimeoutError("local fixture timeout")
        if remaining_seconds <= 0:
            raise ReviewError("deadline")
        payload = json.loads(messages[1]["content"])
        source = payload["review_input"]
        mode = self.modes.get(profile.view, "pass")
        if mode == "truncate":
            return RouteReply(ModelReply("{broken", finish_reason="length"),
                              profile.provider_identity, profile.model_identity)
        if mode == "bad":
            return RouteReply(ModelReply(""), profile.provider_identity, profile.model_identity)
        finish_reason = None
        if mode.startswith("finish:"):
            finish_reason = mode.removeprefix("finish:")
            mode = "pass"
        findings = []
        if mode == "reject":
            mode = "fail"
            findings.append({"finding_id": "fixture-defect", "severity": "high", "title": "Fixture defect",
                             "reason": "input fixture", "evidence": "fixture.txt:new", "suggested_fix": "repair fixture"})
        if mode == "empty-reject":
            mode = "fail"
        if mode == "owner":
            findings = [{"finding_id": "owner-scope", "severity": "info", "title": "Owner scope", "reason": "scope",
                         "evidence": "artifact scope", "source_role": "owner"}]
            mode = "pass"
        if mode == "unsupported":
            findings = [{"finding_id": "unsupported", "severity": "high", "title": "No evidence", "reason": "assertion"}]
            mode = "pass"
        row = {"schema": "nextgen.review.v1", "schema_version": 1, "read_only": True,
               "candidate_sha": source["candidate_sha"],
               "input_sha256": source["input_sha256"] if "input_sha256" in source else "",
               "body_sha256": source.get("body_sha256", ""), "tail_sha256": source.get("tail_sha256", ""),
               "whole_body_read": True, "tail_read": source["tail"] is not None,
               "checks_run": source["required_checks"], "view": source["view"], "verdict": mode,
               "findings": findings, "summary": "local configured review"}
        # Sealed-byte hashes are supplied by the immutable input, not recomputed
        # from its provider projection after trusted-local identities are omitted.
        # Production still compares these replies to the reopened original artifact.
        artifact = find_artifact(source)
        row["input_sha256"] = artifact["input_sha256"]
        row["body_sha256"] = artifact["body_sha256"]
        row["tail_sha256"] = artifact["tail_sha256"]
        provider, model = self.observed.get(profile.view,
                                            (profile.provider_identity, profile.model_identity))
        return RouteReply(ModelReply(json.dumps(row), finish_reason=finish_reason), provider, model,
                          self.observed_fallbacks.get(profile.view, (
                              (RouteIdentity("configured.client", "fallback.client"),)
                              if profile.view == "client" else ())))


def find_artifact(source):
    return {name: source[name] for name in ("input_sha256", "body_sha256", "tail_sha256")}


def fixture_repair_builder(request):
    """Real bounded builder, invoked inside the review repair subprocess."""
    from test_nextgen_executor import spec as executor_spec
    from sqwidix.nextgen_executor import NextGenExecutor
    # First repair still has one immutable original input. ``derive`` preserves
    # that body while adding the replacement candidate in a separate tail.
    assert request.original.path == request.current.path
    assert "fixture-defect" in " ".join(request.instructions)
    assert 0 < request.remaining_seconds < 20
    current = request.current.validated_read()
    repository = Path(current.candidate.common_git_dir).parent
    root = request.original.path.parents[3]
    replacement_spec = executor_spec(
        (repository, current.candidate.candidate_sha, root / "unused-check.py"),
        "review-repair", seconds=min(12, request.remaining_seconds))
    built = NextGenExecutor().run(replacement_spec)
    assert built.status == "candidate_ready", built.as_dict()
    (root / "repair-completed").write_text("complete", encoding="utf-8")
    replacement = ReviewArtifact(Path(built.artifact_path)).validated_read().candidate
    return request.original.derive(request.artifacts_root / "whole-repair", replacement)


def _expected_provider_body(body):
    projection = json.loads(json.dumps(body))
    for name in ("candidate_path", "worktree_gitdir", "common_git_dir"):
        projection["snapshot"][name] = "<trusted-local-path-not-disclosed>"
    return projection


class CallbackRecordingGateway(LocalConfiguredGateway):
    """Retain the exact messages supplied to each real child's gateway boundary."""
    def __init__(self, capture_root, modes=None, *, control_path=""):
        super().__init__(modes=modes, control_path=control_path)
        self.capture_root = Path(capture_root)

    def complete(self, profile, messages, *, remaining_seconds):
        self.capture_root.mkdir(mode=0o700, exist_ok=True)
        path = self.capture_root / (profile.view + "-" + uuid.uuid4().hex + ".json")
        record = {"view": profile.view, "messages": messages,
                  "remaining_seconds": remaining_seconds}
        path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        return super().complete(profile, messages, remaining_seconds=remaining_seconds)


class SyntheticChildOutputGateway(LocalConfiguredGateway):
    """Sentinel-only child output with an explicitly inherited readiness pipe."""

    def __init__(self, *, stage="complete", ready_fd=0, ignore_term=False):
        super().__init__()
        self.stage, self.ready_fd, self.ignore_term = stage, ready_fd, ignore_term

    def complete(self, profile, messages, *, remaining_seconds):
        # This synthetic detector marker is deliberately never printed by tests.
        os.write(1, b"sk-" + b"Aa0" * 10)
        if self.stage != "complete":
            import signal
            if self.ignore_term:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if self.ready_fd:
                os.write(self.ready_fd, b"R")
                os.close(self.ready_fd)
            # Real process-group cleanup, not a mutable monotonic clock, wakes this fixture.
            signal.pause()
            raise AssertionError("unreachable bounded synthetic-output fixture")
        return super().complete(profile, messages, remaining_seconds=remaining_seconds)


class FailedLeaderWithOwnedWorker:
    """A failed child cannot make a surviving member of its own PGID look reaped."""
    def __init__(self, observation_file):
        self.observation_file = observation_file

    def available(self, profile):
        return True

    def complete(self, profile, messages, *, remaining_seconds):
        from test_nextgen_executor import _write_owned_worker_pid
        root = Path(self.observation_file + "-" + profile.profile_id + "-tmp")
        root.mkdir(mode=0o700, exist_ok=True)
        observation = _write_owned_worker_pid(root)
        Path(self.observation_file + "-" + profile.profile_id + ".json").write_text(
            json.dumps(observation), encoding="ascii")
        raise RuntimeError("private synthetic failed leader")


class HangingGateway:
    """Local-only hang fixture; parent ReviewProcess must enforce its deadline."""
    def __init__(self, stage="complete", *, ignore_term=False, ready_fd=0,
                 output_bytes=2 * 1024 * 1024 + 1):
        self.stage = stage
        self.ignore_term = ignore_term
        self.ready_fd = ready_fd
        self.output_bytes = output_bytes

    def _hang(self):
        import signal
        if self.ignore_term:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if self.ready_fd:
            os.write(self.ready_fd, b"R")
            os.close(self.ready_fd)
        # Never mistake a patched time source for signal-driven process termination.
        signal.pause()

    def available(self, profile):
        if self.stage == "available":
            self._hang()
        return True

    def complete(self, profile, messages, *, remaining_seconds):
        if self.stage == "output":
            os.write(1, b"x" * self.output_bytes)
            self._hang()
            raise AssertionError("unreachable oversized fixture")
        if self.stage == "complete":
            self._hang()
        raise AssertionError("unreachable hang fixture")


def fixture_hanging_callable(call):
    """Opaque configured callable must not bypass the real process boundary."""
    return SessionReviewer(HangingGateway())(call)


def spawn_after_child_ready(read_fd, write_fd, children, *, on_ready=None, setup_clock=None):
    """Return an ordinary Popen only after its own FD-level readiness handshake.

    ``pass_fds`` is test-private, while the production spawn still owns a new
    session/PGID. EOF and a bounded selector are failures, never inferred
    readiness. Cleanup on a fixture failure targets only the confirmed child.
    """
    import selectors
    inherited = (write_fd,) + (() if setup_clock is None else (setup_clock.fd,))

    def spawn(*args, **kwargs):
        child = None
        try:
            if setup_clock is not None:
                setup_clock.freeze()
                command = list(args[0])
                script_index = command.index("-c") + 1
                command[script_index] = setup_clock.child_prelude() + command[script_index]
                args = (command, *args[1:])
            child = subprocess.Popen(*args, **kwargs, pass_fds=inherited)
            children.append(child)
            os.close(write_fd)
            if child.pid != os.getpgid(child.pid):
                raise AssertionError("fixture child did not own its process group")
            with selectors.DefaultSelector() as selector:
                selector.register(read_fd, selectors.EVENT_READ)
                events = selector.select(timeout=3)
                if not events:
                    if child.poll() is not None:
                        # A real child can type its own deadline error before the
                        # promised readiness callback. Return the actual Popen so
                        # production retains its result and exit/group evidence.
                        return child
                    raise AssertionError("child readiness pipe did not establish sentinel/signal state")
                value = os.read(read_fd, 2)
                if value != b"R":
                    if value == b"":
                        try:
                            child.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            pass
                        if child.poll() is not None:
                            # Terminal EOF is not readiness and not success. Adopt
                            # the exact exited process so _poll can retain its typed
                            # result and prove the original group empty.
                            return child
                    raise AssertionError("child terminated without its promised readiness byte")
            if child.poll() is not None:
                raise AssertionError("child exited before the test could trigger its adverse path")
            if on_ready is not None:
                on_ready()
            return child
        except BaseException:
            if child is not None and child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=3)
            raise
        finally:
            if setup_clock is not None:
                # Ordinary readiness, terminal EOF and fixture exceptions all
                # return to one continuously advancing absolute fixture clock.
                setup_clock.release()
            for descriptor in (read_fd, write_fd):
                try:
                    os.close(descriptor)
                except OSError:
                    pass

    return spawn


def assert_owned_group_empty_and_clean(child):
    from test_nextgen_executor import _assert_exact_group_empty
    try:
        _assert_exact_group_empty(child.pid)
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=3)


def spec(tmp, path, *, checks=None, cycles=1, request_id="review"):
    check = TrustedCheck("hidden", (sys.executable, "-c", "import sys; sys.exit(0)"), timeout_s=3)
    return ReviewSpec(request_id, "parent-correlation", str(tmp / "state"),
                      ReviewerProfile("tech", "technical", "configured.tech", "model.tech", "trusted-config-tech"),
                      ReviewerProfile("client", "client", "configured.client", "model.client", "trusted-config-client",
                                      (RouteIdentity("configured.client", "fallback.client"),)),
                      checks or (check,), budget=Budget(seconds=20, steps=12, cycles=cycles))


@pytest.fixture
def fixture(tmp_path):
    repo, base = repository(tmp_path)
    artifact = candidate(repo, tmp_path, "first")
    return tmp_path, repo, artifact


def test_two_fresh_read_only_sessions_and_actual_checks_accept(fixture):
    tmp, repo, artifact = fixture
    gateway = LocalConfiguredGateway()
    pipeline = ReviewPipeline(SessionReviewer(gateway))
    result = pipeline.review(spec(tmp, artifact.path), artifact)
    assert result.status == "accepted", (result.reasons, [a.as_dict() for a in result.attempts])

    assert result.mountable
    assert len(list((tmp / "state" / "review" / "sessions").glob("*.json"))) == 2
    assert gateway.read_only == []
    for claim in (tmp / "state" / "review" / "sessions").glob("*.json"):
        recorded = json.loads(claim.read_text(encoding="utf-8"))
        assert recorded["state"] == "complete"
        assert Path(recorded["process_receipt"]).is_file()
    assert result.attempts[0].technical.provider_identity == "configured.tech"
    assert result.attempts[0].client.provider_identity == "configured.client"
    assert result.attempts[0].client.fallback_identities == (RouteIdentity("configured.client", "fallback.client"),)
    assert result.attempts[0].observed_checks[0].ok
    assert result.attempts[0].observed_checks[0].detail.startswith("verify-")
    resumed = ReviewPipeline(SessionReviewer(gateway)).review(spec(tmp, artifact.path), artifact)
    assert resumed.as_dict() == result.as_dict()
    assert len(list((tmp / "state" / "review" / "sessions").glob("*.json"))) == 2


@pytest.mark.parametrize("mode", ["reject", "owner", "model"])
def test_one_reject_owner_or_inconclusive_never_accepts(fixture, mode):
    tmp, repo, artifact = fixture
    modes = {"technical": "reject" if mode == "reject" else "owner" if mode == "owner" else "bad"}
    result = ReviewPipeline(SessionReviewer(LocalConfiguredGateway(modes))).review(spec(tmp, artifact.path), artifact)
    assert result.status == ("repair_required" if mode == "reject" else "blocked_owner" if mode == "owner" else "inconclusive")


def test_unknown_terminal_finish_is_inconclusive_at_combined_mount_boundary(fixture):
    tmp, repo, artifact = fixture
    gateway = LocalConfiguredGateway({"technical": "finish:provider-future-terminal"})
    configuration = spec(tmp, artifact.path, cycles=3)
    pipeline = ReviewPipeline(SessionReviewer(gateway))

    result = pipeline.review(configuration, artifact)

    assert result.status == "inconclusive"
    assert not result.mountable
    assert "technical:review_output_finish_unknown" in result.reasons
    process_root = tmp / "state" / "review" / "processes"
    claims = list((tmp / "state" / "review" / "sessions").glob("*.json"))
    assert len(claims) == 1
    assert len(list(process_root.iterdir())) == 1
    assert result.budget.steps_reported == 1 and result.budget.remaining_cycles == 2
    claim = json.loads(claims[0].read_text(encoding="utf-8"))
    assert claim["state"] == "failed" and claim["reason"] == "review_output_finish_unknown"
    resumed = pipeline.review(configuration, artifact)
    assert resumed.as_dict() == result.as_dict()
    assert len(list(process_root.iterdir())) == 1


@pytest.mark.parametrize("finish_reason", ["stop", "safety", "recitation", "content_filter", "blocklist"])
def test_recognized_terminal_finish_preserves_valid_combined_acceptance(fixture, finish_reason):
    tmp, repo, artifact = fixture
    gateway = LocalConfiguredGateway({
        "technical": "finish:" + finish_reason,
        "client": "finish:" + finish_reason,
    })
    result = ReviewPipeline(SessionReviewer(gateway)).review(spec(tmp, artifact.path), artifact)
    assert result.status == "accepted", result.reasons
    assert result.mountable


@pytest.mark.parametrize("finish_reason", ["length", "model_max", "tool_calls"])
def test_recognized_truncating_finish_preserves_typed_nonpass(fixture, finish_reason):
    tmp, repo, artifact = fixture
    gateway = LocalConfiguredGateway({"technical": "finish:" + finish_reason})
    result = ReviewPipeline(SessionReviewer(gateway)).review(spec(tmp, artifact.path), artifact)
    assert result.status == "inconclusive"
    assert not result.mountable
    assert "technical:review_output_truncated" in result.reasons


def test_both_reject_and_both_pass_with_hidden_failure_are_not_accepted(fixture):
    tmp, repo, artifact = fixture
    bad = TrustedCheck("hidden", (sys.executable, "-c", "import sys; sys.exit(9)"), timeout_s=3)
    for modes in ({"technical": "reject", "client": "reject"}, {}):
        result = ReviewPipeline(SessionReviewer(LocalConfiguredGateway(modes))).review(spec(tmp, artifact.path, checks=(bad,)), artifact)
        assert result.status != "accepted"
        assert result.attempts[0].observed_checks[0].exit_code == 9


def test_malformed_empty_truncated_unavailable_and_unsupported_inputs_fail_closed(fixture):
    tmp, repo, artifact = fixture
    for mode, code in (("truncate", "review_output_truncated"), ("bad", "review_output_malformed"),
                       ("unsupported", "unsupported_finding")):
        result = ReviewPipeline(SessionReviewer(LocalConfiguredGateway({"technical": mode}))).review(
            spec(tmp, artifact.path, request_id="review-" + mode), artifact)
        assert result.status == "inconclusive"
        assert ("technical:" + code) in result.reasons
    result = ReviewPipeline(SessionReviewer(LocalConfiguredGateway(unavailable=("tech",)))).review(
        spec(tmp, artifact.path, request_id="review-unavailable"), artifact)
    assert result.status == "inconclusive"
    assert "technical:profile_unavailable" in result.reasons


def test_timeout_gets_fresh_session_then_can_complete(fixture):
    tmp, repo, artifact = fixture
    gateway = LocalConfiguredGateway({"technical": "timeout"})
    result = ReviewPipeline(SessionReviewer(gateway)).review(spec(tmp, artifact.path, cycles=2), artifact)
    assert result.status != "accepted"
    assert len(list((tmp / "state" / "review" / "sessions").glob("*.json"))) >= 3
    gateway.modes.clear()
    old_spec = spec(tmp, artifact.path, cycles=1)
    result = ReviewPipeline(SessionReviewer(gateway)).review(old_spec, artifact)
    assert result.status == "inconclusive"
    gateway.modes.clear()
    first_sessions = sorted((tmp / "state" / "review" / "sessions").glob("*.json"))
    assert len(first_sessions) == 4
    replay = ReviewPipeline(SessionReviewer(gateway)).review(old_spec, artifact)
    assert replay.status == "inconclusive"
    assert len(list((tmp / "state" / "review" / "sessions").glob("*.json"))) == 4
    retry = ReviewPipeline(SessionReviewer(gateway)).review(old_spec, artifact, retry_inconclusive=True)
    assert retry.status == "accepted"
    # Two timed-out rounds = four distinct sessions; explicit non-pass retry =
    # two more fresh sessions. Replaying a durable acceptance creates none.
    assert len(list((tmp / "state" / "review" / "sessions").glob("*.json"))) == 6
    saved = ReviewPipeline(SessionReviewer(gateway)).review(old_spec, artifact)
    assert saved.status == "accepted"
    assert len(list((tmp / "state" / "review" / "sessions").glob("*.json"))) == 6


def test_stale_artifact_never_reuses_accepted_verdict(fixture):
    tmp, repo, artifact = fixture
    assert ReviewPipeline(SessionReviewer(LocalConfiguredGateway())).review(spec(tmp, artifact.path), artifact).status == "accepted"
    # An accepted result remains idempotent only after complete revalidation.
    same = ReviewPipeline(SessionReviewer(LocalConfiguredGateway())).review(spec(tmp, artifact.path), artifact,
                                                                          retry_inconclusive=True)
    assert same.status == "accepted"
    # A new sealed candidate cannot inherit the old input/verdict.
    other = candidate(repo, tmp, "second")
    spec2 = spec(tmp, artifact.path)
    spec2 = ReviewSpec("other", spec2.parent_correlation_id, spec2.state_root, spec2.technical, spec2.client,
                       spec2.required_checks, spec2.budget)
    assert ReviewPipeline(SessionReviewer(LocalConfiguredGateway())).review(spec2, other).status == "accepted"


def test_bounded_repair_requires_original_body_and_new_tail(fixture):
    tmp, repo, _manual_artifact = fixture
    from test_nextgen_executor import spec as executor_spec
    from sqwidix.nextgen_executor import NextGenExecutor

    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    request = executor_spec((repo, base, tmp / "unused-check.py"), "review-base", seconds=12)
    built = NextGenExecutor().run(request)
    assert built.status == "candidate_ready", built.as_dict()
    # Reopen the sealed executor artifact without rewriting its envelope.
    original = ReviewArtifact(Path(built.artifact_path))
    gateway = LocalConfiguredGateway({"technical": "reject"}, control_path=str(tmp / "repair-completed"))
    pipeline = ReviewPipeline(SessionReviewer(gateway))

    first = pipeline.review(spec(tmp, original.path, cycles=2), original, repair=fixture_repair_builder)
    assert first.status == "accepted", first.as_dict()
    assert pipeline.escalator_invoked
    assert len(first.attempts) == 2
    processes = list((tmp / "state" / "review" / "processes").iterdir())
    assert len(processes) == 5  # four reviewer sessions plus one bounded repair
    assert len([path for path in processes if path.name.startswith("repair-")]) == 1
    final = ReviewArtifact(Path(first.artifact_ref)).validated_read()
    assert final.tail is not None
    assert final.body["snapshot"]["candidate_sha"] != first.candidate_sha
    assert first.attempts[-1].technical.tail_read and first.attempts[-1].client.tail_read
    with pytest.raises(ReviewError, match="repair_chain_not_supported"):
        ReviewArtifact(Path(first.artifact_ref)).derive(tmp / "nested-repair", final.candidate)


def test_real_gateway_callbacks_omit_local_paths_and_keep_body_and_tail(fixture):
    tmp, repo, artifact = fixture
    captured_phases = []
    for phase in ("original", "repair"):
        capture_root = tmp / ("callback-" + phase)
        if phase == "original":
            current = artifact
        else:
            previous = artifact.validated_read().candidate
            replacement = candidate(repo, tmp, "callback-replacement", parent=previous.candidate_sha,
                                    content="base\nnew\nrepaired\n").validated_read().candidate
            current = artifact.derive(tmp / "callback-tail-artifact", replacement)
        view = current.validated_read()
        assert view.tail is not None if phase == "repair" else view.tail is None
        configuration = spec(tmp, artifact.path, request_id="callback-" + phase)
        result = ReviewPipeline(SessionReviewer(CallbackRecordingGateway(capture_root))).review(
            configuration, current)
        assert result.status == "accepted", result.as_dict()
        decisions = {result.attempts[-1].technical.view: result.attempts[-1].technical,
                     result.attempts[-1].client.view: result.attempts[-1].client}
        assert len({decision.session_id for decision in decisions.values()}) == 2
        assert current.validated_read().body == view.body
        assert current.validated_read().tail == view.tail
        assert current.validated_read().candidate == view.candidate

        callbacks = [json.loads(path.read_text(encoding="utf-8")) for path in capture_root.iterdir()]
        assert {callback["view"] for callback in callbacks} == {"technical", "client"}
        for callback in callbacks:
            messages = callback["messages"]
            assert len(messages) == 2
            for document in (view.body, view.tail) if view.tail is not None else (view.body,):
                for name in ("candidate_path", "worktree_gitdir", "common_git_dir"):
                    absolute = document["snapshot"][name]
                    assert Path(absolute).is_absolute()
                    assert absolute == getattr(CandidateSnapshot.parse(document["snapshot"]), name)
                    assert all(absolute not in message["content"] for message in messages)
            payload = json.loads(messages[-1]["content"])
            source = payload["review_input"]
            assert source["view"] == callback["view"]
            assert source["input_sha256"] == view.input_sha256
            assert source["body_sha256"] == view.body_sha256
            assert source["tail_sha256"] == view.tail_sha256
            assert source["candidate_sha"] == view.candidate.candidate_sha
            assert source["required_checks"] == ["hidden"]
            # Body/tail projections retain every other field, including the
            # complete diffs, repository-relative files and builder evidence.
            assert source["original_body"] == _expected_provider_body(view.body)
            assert source["tail"] == (_expected_provider_body(view.tail) if view.tail is not None else None)
            if view.tail is not None:
                assert source["tail"]["diff_from_rejected_base64"] == view.tail["diff_from_rejected_base64"]
            decision = decisions[callback["view"]]
            assert decision.session_id and decision.review_id == decision.session_id + "-decision"
            assert decision.parent_correlation_id == configuration.parent_correlation_id
            assert decision.candidate_sha == view.candidate.candidate_sha
            assert decision.input_sha256 == view.input_sha256
            assert decision.body_sha256 == view.body_sha256
            assert decision.tail_sha256 == view.tail_sha256
            assert decision.whole_body_read and decision.tail_read == (view.tail is not None)
            assert decision.verdict == "pass"
            assert callback["remaining_seconds"] > 0
        captured_phases.append(callbacks)
    assert len(captured_phases) == 2


def test_session_claims_reject_duplicate_ids(tmp_path):
    tmp = tmp_path
    repo, _base = repository(tmp)
    artifact = candidate(repo, tmp, "candidate")
    ids = iter("same-session" for _ in range(2))
    result = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()), id_factory=lambda: next(ids)).review(
        spec(tmp, artifact.path), artifact)
    assert result.status != "accepted"
    assert "client:duplicate_review_session" in result.reasons


@pytest.mark.parametrize("change", ["profile", "receipt"])
def test_saved_acceptance_binds_profile_and_exact_verification_receipt(fixture, change):
    tmp, repo, artifact = fixture
    initial = spec(tmp, artifact.path, request_id="bound-" + change)
    gateway = LocalConfiguredGateway()
    pipeline = ReviewPipeline(SessionReviewer(gateway))
    accepted = pipeline.review(initial, artifact)
    assert accepted.status == "accepted"
    if change == "profile":
        changed = ReviewSpec(initial.request_id, initial.parent_correlation_id, initial.state_root,
                             initial.technical,
                             ReviewerProfile("client", "client", "configured.client", "model.client", "different-config"),
                             initial.required_checks, initial.budget)
    else:
        changed = initial
        proof = Path(accepted.attempts[-1].verification_receipt)
        proof.write_bytes(proof.read_bytes()[:-1])
    replayed = ReviewPipeline(SessionReviewer(gateway)).resume(changed, artifact)
    assert replayed is not None
    assert replayed.status == "inconclusive"
    assert "verification_receipt_mismatch" in replayed.reasons
    assert len(list((initial.state_root / initial.request_id / "sessions").glob("*.json"))) == 2


def test_integrator_facing_gate_rechecks_the_actual_hidden_check(fixture):
    from sqwidix.nextgen_review_models import read_result

    tmp, repo, artifact = fixture
    marker = tmp / "hidden-check-now-fails"
    command = "from pathlib import Path; import sys; sys.exit(9 if Path(" + repr(str(marker)) + ").exists() else 0)"
    hidden = TrustedCheck("hidden", (sys.executable, "-c", command), timeout_s=3)
    configuration = spec(tmp, artifact.path, checks=(hidden,), request_id="integrator-gate")
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()))
    accepted = pipeline.review(configuration, artifact)
    assert accepted.status == "accepted"
    path = tmp / "state" / configuration.request_id / (configuration.request_id + ".json")
    restored = pipeline.require_accepted(configuration, path, artifact)
    assert restored == read_result(path, artifact)
    marker.write_text("fail the already trusted command, without changing a model opinion", encoding="utf-8")
    with pytest.raises(ReviewError, match="fresh_verification_failed") as failure:
        pipeline.require_accepted(configuration, path, artifact)
    assert failure.value.status == "verification_required"


def test_repair_result_is_reconstructed_from_parent_validated_mounted_evidence(fixture):
    from sqwidix.review_pipeline import _reconstruct_repair_result

    tmp, repo, original = fixture
    replacement = candidate(repo, tmp, "repair-mount",
                            parent=original.validated_read().candidate.candidate_sha,
                            content="base\nnew\nrepaired\n")
    mount = tmp / "delegated-output"
    repaired = original.derive(mount / "valid", replacement.validated_read().candidate)
    view = repaired.validated_read()
    declaration = {"candidate_sha": view.candidate.candidate_sha,
                   "body_sha256": view.body_sha256, "tail_sha256": view.tail_sha256,
                   "input_sha256": view.input_sha256}
    result = {"format": "nextgen.repair-result.v1",
              "artifact_ref": str(repaired.path), "declaration": declaration}
    opened = _reconstruct_repair_result(result, mount)
    assert opened.path == repaired.path
    assert opened.validated_read().tail == view.tail
    for mutant in ({**result, "artifact_path": result["artifact_ref"]},
                   {**result, "declaration": {**declaration, "body_sha256": "0" * 64}},
                   {**result, "artifact_ref": str(original.path)}):
        with pytest.raises(ReviewError, match="repair_result|repair_artifact"):
            _reconstruct_repair_result(mutant, mount)
    assert original.path.is_file()  # No mount accepted/adopted the foreign original.
    with pytest.raises(ReviewError, match="repair_artifact"):
        _reconstruct_repair_result({**result, "artifact_ref": str(mount / "missing" / "envelope.json")}, mount)
    link = mount / "symlink"
    link.symlink_to(mount / "valid", target_is_directory=True)
    with pytest.raises(ReviewError, match="repair_artifact_mount_invalid"):
        _reconstruct_repair_result({**result, "artifact_ref": str(link / "envelope.json")}, mount)
    symlink_root = tmp / "delegated-symlink"
    symlink_root.symlink_to(mount, target_is_directory=True)
    with pytest.raises(ReviewError, match="repair_artifact_mount_invalid"):
        _reconstruct_repair_result(
            {**result, "artifact_ref": str(symlink_root / "valid" / "envelope.json")}, symlink_root)


def test_repair_reconstruction_rejects_truncated_reopened_body(fixture):
    from sqwidix.review_pipeline import _reconstruct_repair_result

    tmp, _repo, original = fixture
    mount = tmp / "truncated-mount"
    sealed = ReviewArtifact.create(mount / "sealed", original.validated_read().candidate)
    view = sealed.validated_read()
    declaration = {"candidate_sha": view.candidate.candidate_sha,
                   "body_sha256": view.body_sha256, "tail_sha256": view.tail_sha256,
                   "input_sha256": view.input_sha256}
    (mount / "sealed").chmod(0o700)
    (mount / "sealed" / "body.json").chmod(0o600)
    (mount / "sealed" / "body.json").write_bytes(
        (mount / "sealed" / "body.json").read_bytes()[:-1])
    with pytest.raises(ReviewError, match="artifact|repair"):
        _reconstruct_repair_result({"format": "nextgen.repair-result.v1", "artifact_ref": str(sealed.path),
                                   "declaration": declaration}, mount)


def _assert_synthetic_output_is_redacted(receipt: Path, raw_marker: bytes) -> dict:
    raw = receipt.read_bytes()
    proof = json.loads(raw)
    assert raw_marker not in raw
    import base64
    assert base64.b64encode(raw_marker) not in raw
    stdout = next(item for item in proof["files"] if item["path"] == "stdout")
    assert stdout == {"path": "stdout", "state": "redacted", "code": "secret_content_unreviewable",
                      "bytes": len(raw_marker), "mode": stat.S_IMODE(receipt.parent.joinpath("stdout").stat().st_mode)}
    assert proof["redactions"] == {"stdout": "secret_content_unreviewable"}
    assert proof["evidence_state"] == "redacted"
    assert "sha256" not in stdout and "content_base64" not in stdout
    # The private source proves that this is a positive sentinel emission,
    # not a secret-free fixture whose absence happens to pass the assertion.
    assert receipt.parent.joinpath("stdout").read_bytes() == raw_marker
    # Its exact 0600 mode is proved by the completed-child positive test.
    return proof


def test_bounded_receipt_scanner_matches_whole_text_secret_and_safe_controls():
    from sqwidix.review_pipeline import _assert_reviewable_receipt_bytes
    from sqwidix.nextgen_review_artifact import assert_reviewable_bytes
    from sqwidix.safety import _SECRET_PATTERNS

    marker = b"sk-" + b"Aa0" * 10
    for value in (b"x" * 4097 + b"\n" + marker + b"\n" + b"y" * 5000,
                  b"https://fixture-user:fixture-hidden-value@localhost",
                  b"x" * 5000 + b"\nhttps://fixture-user:fixture-hidden-value@localhost"):
        with pytest.raises(ReviewError, match="secret_content_unreviewable"):
            assert_reviewable_bytes(value)
        with pytest.raises(ReviewError, match="secret_content_unreviewable"):
            _assert_reviewable_receipt_bytes(value)
    for value in (b"x" * (4096 + 1), b"fixture evidence\n" * 4000,
                  b"https://fixture-host.example/review/evidence/" + b"x" * 5000):
        assert not re.search(rb"sk-[A-Za-z0-9_-]{16,}", value)
        _assert_reviewable_receipt_bytes(value)
    uri = next(pattern for pattern, replacement in _SECRET_PATTERNS
               if replacement == r"\1[секрет вырезан]@")
    assert uri.search("https://fixture-user:fixture-hidden-value@localhost")


def _assert_private_raw_files(root: Path) -> None:
    import stat
    for name in {"stdout", "stderr"}:
        path = root / name
        assert path.stat().st_mode == stat.S_IFREG | 0o600


def test_raw_process_outputs_are_0600_even_under_permissive_umask(fixture):
    tmp, _repo, artifact = fixture
    previous = os.umask(0)
    try:
        result = ReviewPipeline(SessionReviewer(LocalConfiguredGateway())).review(spec(tmp, artifact.path), artifact)
        assert result.status == "accepted", result.reasons
        roots = list((tmp / "state" / "review" / "processes").iterdir())
        assert len(roots) == 2
        for root in roots:
            _assert_private_raw_files(root)
    finally:
        os.umask(previous)


def test_normal_completed_sentinel_stdout_is_never_encoded_into_receipts(fixture):
    from sqwidix.review_pipeline import _read_process_receipt

    tmp, _repo, artifact = fixture
    result = ReviewPipeline(SessionReviewer(SyntheticChildOutputGateway())).review(spec(tmp, artifact.path), artifact)
    assert result.status == "inconclusive"
    assert "technical:secret_content_unreviewable" in result.reasons
    assert "client:secret_content_unreviewable" in result.reasons
    receipts = sorted((tmp / "state" / "review" / "processes").glob("*/process-receipt.json"))
    assert len(receipts) == 2
    marker = b"sk-" + b"Aa0" * 10
    view = artifact.validated_read()
    for receipt in receipts:
        proof = _assert_synthetic_output_is_redacted(receipt, marker)
        _assert_private_raw_files(receipt.parent)
        assert proof["reason"] == "review_process_complete"
        assert proof["termination"]["termination_proof"] == "wait_exit_proof"
        safe = next(item for item in proof["files"] if item["path"] == "child-result.json")
        assert safe["state"] == "scanned_safe" and "content_base64" not in safe
        with pytest.raises(ReviewError, match="secret_content_unreviewable"):
            _read_process_receipt(receipt.parent, view, kind="review", session_id=receipt.parent.name)
        assert receipt.stat().st_mode & 0o177 == 0
    for body in (tmp / "state" / "review").glob("**/*.json"):
        assert marker not in body.read_bytes()


@pytest.mark.parametrize("kind", ["timeout", "cancel"])
def test_synthetic_stdout_timeout_and_cancel_keep_typed_diagnostics_without_export(fixture, kind):
    from sqwidix.review_pipeline import ReviewProcess, _read_process_receipt
    from sqwidix.stop import CancelToken
    tmp, _repo, artifact = fixture
    base = spec(tmp, artifact.path)
    configuration = ReviewSpec("synthetic-" + kind, "parent", tmp / (kind + "-state"),
                               base.technical, base.client, base.required_checks,
                               Budget(seconds=1.5 if kind == "timeout" else 15, steps=12, cycles=1))
    cancel = CancelToken()
    children = []
    ready_read, ready_write = os.pipe()
    gateway = SyntheticChildOutputGateway(stage="hang", ignore_term=True, ready_fd=ready_write)
    on_ready = None if kind == "timeout" else lambda: cancel.request(
        "interrupt", reason="synthetic cancellation after readiness")
    setup_clock = PairSetupClock() if kind == "timeout" else None
    real_clock = time.monotonic
    if setup_clock is not None:
        time.monotonic = setup_clock
    started = time.monotonic()
    try:
        process = ReviewProcess(spawn=spawn_after_child_ready(
            ready_read, ready_write, children, on_ready=on_ready, setup_clock=setup_clock))
        result = ReviewPipeline(SessionReviewer(gateway), cancel=cancel, process=process,
                                clock=setup_clock or real_clock).review(configuration, artifact)
    finally:
        time.monotonic = real_clock
        try:
            for child in children:
                assert_owned_group_empty_and_clean(child)
        finally:
            if setup_clock is not None:
                setup_clock.close()
    assert len(children) == 1
    assert time.monotonic() - started < 4
    reason = "review_timeout" if kind == "timeout" else "review_cancelled"
    assert result.status == "inconclusive" and any(item.endswith(":" + reason) for item in result.reasons)
    receipt_path = next((configuration.state_root / configuration.request_id / "processes").glob("*/process-receipt.json"))
    proof = _assert_synthetic_output_is_redacted(receipt_path, b"sk-" + b"Aa0" * 10)
    assert proof["reason"] == reason
    assert proof["termination"]["termination_proof"] == "wait_exit_proof"
    with pytest.raises(ReviewError, match="secret_content_unreviewable"):
        _read_process_receipt(receipt_path.parent, artifact.validated_read(), kind="review", session_id=receipt_path.parent.name)
    saved = ReviewPipeline(SessionReviewer(gateway), cancel=cancel).resume(configuration, artifact)
    assert saved is not None and saved.status == "inconclusive"
    if kind == "timeout":
        # Keep parent-expiry distinct from the already-exited child's typed
        # result. This direct ordering control fails if the deadline branch
        # again skips _result: the old sequence emits only the fallback error.
        from types import SimpleNamespace
        from sqwidix.review_pipeline import _ProcessOperation
        ordering_process = ReviewProcess()
        operation = _ProcessOperation({}, tmp, time.monotonic() - 1)
        operation.process = SimpleNamespace(returncode=2)
        proof = ChildExitObservation("wait_exit_proof", pid=children[0].pid)

        class ExitedChild:
            def exited(self):
                return True

            def terminate(self):
                return proof

        operation.child = ExitedChild()
        operation.started = True
        operation.out = (tmp / "ordering-stdout").open("w+b")
        operation.err = (tmp / "ordering-stderr").open("w+b")
        events = []

        def typed_result(_directory):
            events.append(("result", "review_timeout"))
            return {"format": "nextgen.review-child-return.v1",
                    "error": "ReviewError", "code": "review_timeout"}

        def record_failure(_operation, exc):
            error = ordering_process._coerce_error(exc)
            events.append(("failure", error.code))
            return error

        ordering_process._result = typed_result
        ordering_process._fail = record_failure
        try:
            assert ordering_process._poll(operation, CancelToken()) is True
        finally:
            ordering_process._close_captures(operation)
        assert events == [("result", "review_timeout"), ("failure", "review_timeout")]
        terminal_children = []
        terminal_read, terminal_write = os.pipe()
        terminal = spawn_after_child_ready(terminal_read, terminal_write, terminal_children)(
            [sys.executable, "-c", "raise SystemExit(2)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            assert terminal_children == [terminal]
            assert terminal.poll() == 2
            assert_owned_group_empty_and_clean(terminal)
        finally:
            if terminal.poll() is None:
                os.killpg(terminal.pid, signal.SIGKILL)
                terminal.wait(timeout=3)


def test_receipt_rejects_unreadable_and_redacted_rows_without_encoding_their_content(fixture):
    import base64
    from sqwidix.review_pipeline import _read_process_receipt
    from sqwidix.nextgen_review_artifact import ChildExitObservation

    tmp, _repo, artifact = fixture
    configuration = spec(tmp, artifact.path, request_id="typed-receipt-states")
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()))
    accepted = pipeline.review(configuration, artifact)
    assert accepted.status == "accepted"
    session_id = accepted.attempts[-1].technical.session_id
    session_claim = json.loads((configuration.state_root / configuration.request_id / "sessions" /
                                (session_id + ".json")).read_text(encoding="utf-8"))
    source = Path(session_claim["process_receipt"]).parent
    assert (source / "process-receipt.json").is_file()
    directory = tmp / session_id
    directory.mkdir()
    (directory / "home").mkdir()
    for name in ("whole-input.json", "request.json", "deadline", "stdout", "stderr", "child-result.json"):
        (directory / name).write_bytes((source / name).read_bytes())
    marker = b"sk-" + b"Aa0" * 10
    (directory / "stdout").write_bytes(marker)
    receipt_path = directory / "process-receipt.json"
    review_process = type(pipeline._process)
    review_process._receipt(directory, directory / "request.json", (directory / "whole-input.json").read_bytes(),
                           "review_process_complete", ChildExitObservation("wait_exit_proof", pid=os.getpid()))
    proof = _assert_synthetic_output_is_redacted(receipt_path, marker)
    assert proof["reason"] == "review_process_complete"
    directory.chmod(0o700)
    (directory / "stderr").unlink()
    (directory / "stderr").symlink_to(directory / "stdout")
    directory.chmod(0o700)
    (directory / "process-receipt.json").unlink()
    review_process._receipt(directory, directory / "request.json", (directory / "whole-input.json").read_bytes(),
                           "review_process_complete", ChildExitObservation("wait_exit_proof", pid=os.getpid()))
    raw = receipt_path.read_bytes()
    proof = json.loads(raw)
    stderr = next(item for item in proof["files"] if item["path"] == "stderr")
    assert stderr["state"] == "unreadable"
    assert proof["evidence_state"] == "redacted"
    assert marker not in raw and base64.b64encode(marker) not in raw
    with pytest.raises(ReviewError, match="secret_content_unreviewable"):
        _read_process_receipt(directory, artifact.validated_read(), kind="review", session_id=session_id)
    (directory / "stdout").write_bytes((source / "stdout").read_bytes())
    directory.chmod(0o700)
    (directory / "process-receipt.json").unlink()
    review_process._receipt(directory, directory / "request.json", (directory / "whole-input.json").read_bytes(),
                           "review_process_complete", ChildExitObservation("wait_exit_proof", pid=os.getpid()))
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["evidence_state"] == "unreadable"
    with pytest.raises(ReviewError, match="review_process_evidence_unreadable"):
        _read_process_receipt(directory, artifact.validated_read(), kind="review", session_id=session_id)
    directory.chmod(0o700)
    proof = json.loads(receipt_path.read_text(encoding="utf-8"))
    removed = next(item for item in proof["files"] if item["path"] == "child-result.json")
    proof["files"].remove(removed)
    receipt_path.write_text(json.dumps(proof, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    with pytest.raises(ReviewError, match="review_process_receipt_mismatch"):
        _read_process_receipt(directory, artifact.validated_read(), kind="review",
                              session_id=session_id, require_result=True)
    directory.chmod(0o700)
    (directory / "stderr").unlink()
    (directory / "stderr").write_bytes((source / "stderr").read_bytes())
    review_process._receipt(directory, directory / "request.json", (directory / "whole-input.json").read_bytes(),
                           "review_process_complete", ChildExitObservation("wait_exit_proof", pid=os.getpid()))
    proof = json.loads(receipt_path.read_text(encoding="utf-8"))
    proof["files"].remove(next(item for item in proof["files"] if item["path"] == "child-result.json"))
    directory.chmod(0o700)
    receipt_path.write_text(json.dumps(proof, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    with pytest.raises(ReviewError, match="review_process_receipt_mismatch"):
        _read_process_receipt(directory, artifact.validated_read(), kind="review",
                              session_id=session_id, require_result=True)


@pytest.mark.parametrize("attack", ["valid", "over_limit", "symlink", "hardlink", "replacement", "growth", "growth_over_limit"])
def test_verification_receipt_replay_is_bounded_and_identity_checked(fixture, attack, monkeypatch):
    import sqwidix.atomic_write as atomic_io
    import sqwidix.review_pipeline as module
    from sqwidix.atomic_write import safe_open_read_bytes as real_safe_open

    tmp, _repo, artifact = fixture
    configuration = spec(tmp, artifact.path, request_id="bounded-verification-" + attack)
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()))
    accepted = pipeline.review(configuration, artifact)
    assert accepted.status == "accepted"
    attempt = accepted.attempts[-1]
    proof = Path(attempt.verification_receipt)
    backup = tmp / ("saved-" + attack + ".json")
    backup.write_bytes(proof.read_bytes())
    view = artifact.validated_read()
    capacity = 1024 * 1024
    reads = []
    observed = []
    opened = []
    real_open, real_read = atomic_io.os.open, atomic_io.os.read
    grown = []

    def open_target(name, flags, **kwargs):
        descriptor = real_open(name, flags, **kwargs)
        if "dir_fd" in kwargs and stat.S_ISREG(os.fstat(descriptor).st_mode):
            opened.append(descriptor)
        return descriptor

    if attack in {"over_limit", "growth_over_limit"}:
        with proof.open("wb") as stream:
            stream.truncate(capacity + (1 if attack == "over_limit" else 0))
    elif attack == "symlink":
        proof.unlink()
        proof.symlink_to(backup)
    elif attack == "hardlink":
        proof.unlink()
        os.link(backup, proof)
    elif attack == "replacement":
        replacement = tmp / "replacement.json"
        replacement.write_bytes(backup.read_bytes())

        def replace_before_open(name, flags, **kwargs):
            if name == proof.name and "dir_fd" in kwargs:
                os.replace(replacement, proof)
            return real_open(name, flags, **kwargs)

        monkeypatch.setattr(atomic_io.os, "open", replace_before_open)
    def grow_target_descriptor(descriptor, count):
        raw = real_read(descriptor, count)
        reads.append(len(raw))
        if descriptor in opened and not grown:
            with proof.open("ab") as stream:
                stream.write(b" growth-during-read")
            grown.append(True)
        return raw

    if attack in {"growth", "growth_over_limit"}:
        monkeypatch.setattr(atomic_io.os, "open", open_target)
        monkeypatch.setattr(atomic_io.os, "read", grow_target_descriptor)

    def observed_safe_open(root, rel_path, *, max_bytes):
        observed.append((rel_path, max_bytes))
        return real_safe_open(root, rel_path, max_bytes=max_bytes)

    monkeypatch.setattr(module, "safe_open_read_bytes", observed_safe_open)

    def forbid_unbounded_path_read(_path):
        raise AssertionError("unbounded Path.read_bytes escaped the replay boundary")

    monkeypatch.setattr(Path, "read_bytes", forbid_unbounded_path_read)
    if attack == "valid":
        replayed = pipeline._read_verification_proof(attempt, view, configuration)
        assert replayed == json.loads(backup.read_text(encoding="utf-8"))
        assert pipeline.resume(configuration, artifact).status == "accepted"
    else:
        with pytest.raises(ReviewError, match="^verification_receipt_mismatch$"):
            pipeline._read_verification_proof(attempt, view, configuration)
    proof_reads = [item for item in observed if item[0] == proof.name]
    assert proof_reads and set(proof_reads) == {(proof.name, capacity)}
    if attack == "over_limit":
        assert reads == []
    if attack in {"growth", "growth_over_limit"}:
        assert grown and reads and sum(reads) <= capacity + 1


def test_observed_primary_and_declared_fallback_are_required(fixture):
    tmp, _repo, artifact = fixture
    for view, identity in (("technical", ("wrong.tech", "wrong.model")),
                           ("client", ("wrong.client", "wrong.model"))):
        gateway = LocalConfiguredGateway(observed={view: identity})
        result = ReviewPipeline(SessionReviewer(gateway)).review(
            spec(tmp, artifact.path, request_id="wrong-primary-" + view), artifact)
        assert result.status == "inconclusive"
        assert view + ":model_identity_mismatch" in result.reasons
    bad_fallback = LocalConfiguredGateway(observed_fallbacks={
        "client": (RouteIdentity("configured.client", "undeclared.fallback"),)})
    result = ReviewPipeline(SessionReviewer(bad_fallback)).review(
        spec(tmp, artifact.path, request_id="wrong-fallback"), artifact)
    assert result.status == "inconclusive"
    assert "client:model_identity_mismatch" in result.reasons
    allowed = LocalConfiguredGateway(
        observed={"client": ("configured.client", "fallback.client")},
        observed_fallbacks={"client": (RouteIdentity("configured.client", "fallback.client"),)})
    positive = ReviewPipeline(SessionReviewer(allowed)).review(
        spec(tmp, artifact.path, request_id="correct-fallback"), artifact)
    assert positive.status == "accepted", positive.as_dict()
    underreported = LocalConfiguredGateway(
        observed={"client": ("configured.client", "fallback.client")},
        observed_fallbacks={"client": ()})
    negative = ReviewPipeline(SessionReviewer(underreported)).review(
        spec(tmp, artifact.path, request_id="unreported-fallback"), artifact)
    assert negative.status == "inconclusive"
    assert "client:model_identity_mismatch" in negative.reasons


def test_callable_reviewer_cannot_bypass_real_process_deadline(fixture):
    tmp, _repo, artifact = fixture
    # Keep real trusted verification while avoiding unrelated user/site imports
    # in that setup subprocess. The short real-process budget, hanging callable,
    # and timeout/one-process-receipt assertions all remain unchanged.
    setup_check = TrustedCheck(
        "hidden", (sys.executable, "-I", "-S", "-c", "raise SystemExit(0)"), timeout_s=3)
    base = spec(tmp, artifact.path, checks=(setup_check,))
    configuration = ReviewSpec("callable-hang", "parent", tmp / "callable-timeout",
                               base.technical, base.client, base.required_checks,
                               Budget(seconds=0.5, steps=12, cycles=1))
    started = time.monotonic()
    result = ReviewPipeline(fixture_hanging_callable).review(configuration, artifact)
    assert result.status == "inconclusive"
    assert "review_timeout" in result.reasons
    assert time.monotonic() - started < 4
    assert len(list((configuration.state_root / configuration.request_id / "processes").iterdir())) == 1


@pytest.mark.parametrize("raw", [
    b'{"format":', b"\xff\xd8", b"[]", b'{"format":"wrong","value":{}}',
])
def test_child_result_reader_rejects_malformed_undecodable_and_schema_tampering(tmp_path, raw):
    (tmp_path / "child-result.json").write_bytes(raw)
    with pytest.raises(ReviewError, match="^review_result_unreadable$"):
        ReviewProcess._result(tmp_path)


@pytest.mark.parametrize("failure", [
    json.JSONDecodeError("truncated fixture", "{", 1),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "fixture"),
    OSError("reader fixture"),
    ValueError("schema reader fixture"),
])
def test_child_result_reader_failures_stay_typed(tmp_path, monkeypatch, failure):
    import sqwidix.review_pipeline as module

    def fail_reader(*args, **kwargs):
        raise failure

    monkeypatch.setattr(module, "safe_open_read_bytes", fail_reader)
    with pytest.raises(ReviewError, match="^review_result_unreadable$"):
        ReviewProcess._result(tmp_path)


def test_real_completed_child_truncated_result_seals_receipt_and_typed_nonpass(fixture):
    from sqwidix.review_pipeline import _read_process_receipt

    tmp, _repo, artifact = fixture
    configuration = spec(tmp, artifact.path, request_id="truncated-real-child")
    children = []
    original_children = []
    real_spawn = subprocess.Popen

    class TruncateCompletedResult:
        def __init__(self, process, request_file):
            self._process = process
            self._request_file = Path(request_file)
            self._truncated = False

        @property
        def pid(self):
            return self._process.pid

        @property
        def returncode(self):
            return self._process.returncode

        def poll(self):
            code = self._process.poll()
            if code is not None and not self._truncated:
                result_file = self._request_file.with_name("child-result.json")
                original = result_file.read_bytes()
                assert code == 0 and original.startswith(b'{"format":')
                result_file.write_bytes(original[:10])
                self._truncated = True
            return code

        def wait(self, *args, **kwargs):
            return self._process.wait(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._process, name)

    def spawn(command, **kwargs):
        child = real_spawn(command, **kwargs)
        original_children.append(child)
        wrapped = TruncateCompletedResult(child, command[-1])
        children.append(wrapped)
        return wrapped

    try:
        result = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()),
                                process=ReviewProcess(spawn=spawn)).review(configuration, artifact)
        assert result.status == "inconclusive"
        assert result.reasons == ("review_evidence_nonpass", "technical:review_result_unreadable",
                                  "client:review_result_unreadable")
        assert len(children) == len(original_children) == 2
        assert all(child._truncated and child.returncode == 0 for child in children)
        assert all(Owner.pid == Wrapped.pid for Owner, Wrapped in zip(original_children, children, strict=True))

        process_root = configuration.state_root / configuration.request_id / "processes"
        receipt_paths = sorted(process_root.glob("*/process-receipt.json"))
        assert len(receipt_paths) == 2
        claim_paths = sorted((configuration.state_root / configuration.request_id / "sessions").glob("*.json"))
        assert len(claim_paths) == 2
        claims = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in claim_paths}
        process_receipts = {session_id: Path(claim["process_receipt"]) for session_id, claim in claims.items()}
        pids_by_session = {child._request_file.parent.name: child.pid for child in children}
        assert set(pids_by_session) == set(process_receipts)
        view = artifact.validated_read()
        for path in receipt_paths:
            proof = json.loads(path.read_text(encoding="utf-8"))
            assert path == process_receipts[path.parent.name]
            assert proof["reason"] == "review_result_unreadable"
            assert proof["termination"]["termination_proof"] == "wait_exit_proof"
            assert proof["termination"]["pid"] == pids_by_session[path.parent.name]
            assert proof["evidence_state"] == "redacted"
            assert proof["redactions"] == {"child-result.json": "review_result_unreadable"}
            row = next(item for item in proof["files"] if item["path"] == "child-result.json")
            assert row["state"] == "redacted" and row["code"] == "review_result_unreadable"
            assert row["bytes"] == 10 and not {"content_base64", "sha256"} & set(row)
            assert b'{"format":' not in path.read_bytes()
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o500
            assert stat.S_IMODE((path.parent / "home").stat().st_mode) == 0o500
            _assert_private_raw_files(path.parent)
            with pytest.raises(ReviewError, match="^review_result_unreadable$"):
                _read_process_receipt(path.parent, view, kind="review", session_id=path.parent.name)

        for claim in claims.values():
            assert claim["state"] == "failed" and claim["reason"] == "review_result_unreadable"
            process_receipt = Path(claim["process_receipt"])
            assert process_receipt in receipt_paths
            assert claim["process_receipt_sha256"] == __import__("hashlib").sha256(process_receipt.read_bytes()).hexdigest()
        result_path = configuration.state_root / configuration.request_id / (configuration.request_id + ".json")
        assert read_result(result_path, artifact).as_dict() == result.as_dict()
        assert ReviewPipeline(SessionReviewer(LocalConfiguredGateway())).resume(
            configuration, artifact).as_dict() == result.as_dict()
    finally:
        for child in original_children:
            assert_owned_group_empty_and_clean(child)


def test_replay_revalidates_process_receipt_integrity(fixture):
    from sqwidix.review_pipeline import ReviewProcess

    tmp, _repo, artifact = fixture
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()))
    configuration = spec(tmp, artifact.path, request_id="replayed-process-proof")
    assert pipeline.review(configuration, artifact).status == "accepted"
    assert pipeline.resume(configuration, artifact).status == "accepted"
    session = next((configuration.state_root / configuration.request_id / "sessions").glob("*.json"))
    claim = json.loads(session.read_text(encoding="utf-8"))
    receipt = Path(claim["process_receipt"])
    parent = receipt.parent
    parent.chmod(0o700)
    original = receipt.read_bytes()
    result_path = pipeline._result_path(configuration)
    saved_result = result_path.read_bytes()
    receipt.write_bytes(original.replace(b"review_process_complete", b"review_process_corrupt!"))
    resumed = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()), process=ReviewProcess()).resume(
        configuration, artifact)
    assert resumed is not None
    assert resumed.status == "inconclusive"
    assert any("process_receipt" in reason or "session_receipt" in reason for reason in resumed.reasons)
    with pytest.raises(ReviewError):
        ReviewPipeline(SessionReviewer(LocalConfiguredGateway())).require_accepted(
            configuration, pipeline._result_path(configuration), artifact)
    receipt.write_bytes(original)
    result_path.write_bytes(saved_result)
    assert ReviewPipeline(SessionReviewer(LocalConfiguredGateway())).resume(configuration, artifact).status == "accepted"
    from sqwidix.nextgen_review_artifact import ChildExitObservation

    marker = b"sk-" + b"Aa0" * 10
    (parent / "stdout").write_bytes(marker)
    type(pipeline._process)._receipt(
        parent, parent / "request.json", (parent / "whole-input.json").read_bytes(),
        "review_process_complete", ChildExitObservation("wait_exit_proof", pid=os.getpid()))
    _assert_synthetic_output_is_redacted(receipt, marker)
    redacted = ReviewPipeline(SessionReviewer(LocalConfiguredGateway())).resume(configuration, artifact)
    assert redacted is not None and redacted.status == "inconclusive"
    assert redacted.reasons == ("secret_content_unreviewable",)
    parent.chmod(0o500)


def test_real_review_subprocess_enforces_half_second_deadline(fixture):
    tmp, _repo, artifact = fixture
    base = spec(tmp, artifact.path)
    configuration = ReviewSpec("hanging-review", "parent", tmp / "timeout-state",
                               base.technical, base.client, base.required_checks,
                               Budget(seconds=0.5, steps=12, cycles=2))
    started = time.monotonic()
    result = ReviewPipeline(SessionReviewer(HangingGateway())).review(configuration, artifact)
    elapsed = time.monotonic() - started
    assert result.status == "inconclusive"
    assert "review_timeout" in result.reasons
    assert result.budget.remaining_seconds == 0
    assert 0.1 <= elapsed < 4.0
    processes = list((configuration.state_root / configuration.request_id / "processes").iterdir())
    assert len(processes) == 1
    receipt = json.loads((processes[0] / "process-receipt.json").read_text(encoding="utf-8"))
    assert receipt["reason"] == "review_timeout"
    assert receipt["termination"]["termination_proof"] == "wait_exit_proof"
    assert not (processes[0] / "liveness.json").exists()
    assert any(item["path"] == "whole-input.json" and item["content_base64"]
               for item in receipt["files"])
    assert {item["path"] for item in receipt["files"]} >= {"stdout", "stderr"}

@pytest.mark.parametrize("stage", ["available", "complete", "output"])
def test_review_timeout_covers_hanging_availability_and_completion(fixture, stage):
    tmp, _repo, artifact = fixture
    base = spec(tmp, artifact.path)
    configuration = ReviewSpec("hanging-" + stage, "parent", tmp / ("timeout-" + stage),
                               base.technical, base.client, base.required_checks,
                               Budget(seconds=0.5, steps=12, cycles=1))
    started = time.monotonic()
    result = ReviewPipeline(SessionReviewer(HangingGateway(stage, output_bytes=1024))).review(
        configuration, artifact)
    elapsed = time.monotonic() - started
    assert result.status == "inconclusive"
    assert "review_timeout" in result.reasons
    assert result.budget.remaining_seconds == 0
    assert 0.1 <= elapsed < 4.0


def test_child_output_cap_cancels_and_records_the_reason(fixture):
    from sqwidix.review_pipeline import _read_process_receipt
    tmp, _repo, artifact = fixture
    base = spec(tmp, artifact.path)
    configuration = ReviewSpec("oversized-output", "parent", tmp / "output-state",
                               base.technical, base.client, base.required_checks,
                               Budget(seconds=15, steps=12, cycles=1))
    started = time.monotonic()
    result = ReviewPipeline(SessionReviewer(HangingGateway("output", ignore_term=True))).review(
        configuration, artifact)
    assert result.status == "inconclusive"
    assert "technical:review_output_exceeded" in result.reasons
    assert time.monotonic() - started < 4
    processes = list((configuration.state_root / configuration.request_id / "processes").iterdir())
    assert len(processes) == 1
    receipt = processes[0] / "process-receipt.json"
    proof = json.loads(receipt.read_text(encoding="utf-8"))
    assert proof["reason"] == "review_output_exceeded"
    assert proof["termination"]["termination_proof"] == "wait_exit_proof"
    stdout = next(item for item in proof["files"] if item["path"] == "stdout")
    assert stdout["state"] == "redacted" and stdout["code"] == "review_output_exceeded"
    assert stdout["bytes"] > 2 * 1024 * 1024
    assert not {"sha256", "content_base64"} & set(stdout)
    assert proof["redactions"]["stdout"] == "review_output_exceeded"
    with pytest.raises(ReviewError, match="review_output_exceeded"):
        _read_process_receipt(receipt.parent, artifact.validated_read(),
                              kind="review", session_id=receipt.parent.name)
    resumed = ReviewPipeline(SessionReviewer(HangingGateway("output", ignore_term=True))).resume(configuration, artifact)
    assert resumed is not None and resumed.as_dict() == result.as_dict()


def test_concurrent_cancel_kills_and_reaps_the_review_child(fixture):
    import signal
    import threading
    from sqwidix.stop import CancelToken

    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group

    tmp, _repo, artifact = fixture
    base = spec(tmp, artifact.path)
    configuration = ReviewSpec("cancel-review", "parent", tmp / "cancel-state",
                               base.technical, base.client, base.required_checks,
                               Budget(seconds=15, steps=12, cycles=1))
    cancel = CancelToken()
    children = []
    ready_read, ready_write = os.pipe()

    def cancel_after_child_readiness():
        # Cancel only after the real child has installed SIGTERM resistance and
        # confirmed its own readiness; a pre-spawn timer proves no child cleanup.
        cancel.request("interrupt", reason="test_concurrent_cancel")

    started = time.monotonic()
    try:
        result = ReviewPipeline(
            SessionReviewer(HangingGateway(ignore_term=True, ready_fd=ready_write)), cancel=cancel,
            process=ReviewProcess(spawn=spawn_after_child_ready(
                ready_read, ready_write, children, on_ready=cancel_after_child_readiness))).review(
                    configuration, artifact)
        assert result.status == "inconclusive"
        assert any(reason.endswith(":review_cancelled") for reason in result.reasons)
        assert time.monotonic() - started < 4
        assert len(children) == 1
        assert children[0].returncode == -signal.SIGKILL
        _assert_exact_group_empty(children[0].pid)
        processes = list((configuration.state_root / configuration.request_id / "processes").iterdir())
        assert len(processes) == 1
        receipt = processes[0] / "process-receipt.json"
        proof = json.loads(receipt.read_text(encoding="utf-8"))
        assert proof["reason"] == "review_cancelled"
        assert proof["termination"]["termination_proof"] == "wait_exit_proof"
    finally:
        for child in children:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=3)
            _cleanup_exact_group(child.pid)


def test_failed_sigkill_retains_live_ownership_and_durable_liveness(fixture):
    from sqwidix.review_pipeline import ReviewProcess
    from sqwidix.stop import CancelToken
    import signal

    tmp, _repo, artifact = fixture
    base = spec(tmp, artifact.path)
    configuration = ReviewSpec("failed-kill-review", "parent", tmp / "failed-kill-state",
                               base.technical, base.client, base.required_checks,
                               Budget(seconds=15, steps=12, cycles=1))
    children = []
    ready_read, ready_write = os.pipe()
    ready = {"observed": False}
    cancel = CancelToken()

    def trigger_cancellation_after_readiness():
        # A separate ample scenario deadline leaves time to distinguish the
        # injected signal failure from a conventional reviewer timeout.
        ready["observed"] = True
        cancel.request("interrupt", reason="trigger failed SIGKILL after readiness")

    def signal_group(pgid, sig):
        assert ready["observed"], "stopped the child before it established TERM resistance"
        assert children and os.getpgid(children[0].pid) == children[0].pid
        if sig == signal.SIGKILL:
            raise PermissionError("injected SIGKILL failure")
        os.killpg(pgid, sig)

    started = time.monotonic()
    try:
        result = ReviewPipeline(
            SessionReviewer(HangingGateway(ignore_term=True, ready_fd=ready_write)), cancel=cancel,
            process=ReviewProcess(spawn=spawn_after_child_ready(
                ready_read, ready_write, children, on_ready=trigger_cancellation_after_readiness),
                                  signal_group=signal_group)).review(configuration, artifact)
        assert result.status == "inconclusive"
        assert "technical:termination_unconfirmed" in result.reasons
        assert time.monotonic() - started < 4
        assert len(children) == 1 and children[0].poll() is None
        assert os.getpgid(children[0].pid) == children[0].pid
        liveness = next((configuration.state_root / configuration.request_id / "processes").glob("*/liveness.json"))
        state = json.loads(liveness.read_text(encoding="utf-8"))
        assert state["state"] == "unknown"
        assert state["pid"] == children[0].pid
        assert state["reason"] == "termination_signal_unconfirmed"
    finally:
        for child in children:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=3)

def test_real_review_leader_failure_cleans_descendants_without_liveness_omission(fixture):
    from sqwidix.review_pipeline import _read_process_receipt
    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group

    tmp, _repo, artifact = fixture
    observations = tmp / "failed-leader-observation"
    configuration = spec(tmp, artifact.path, request_id="real-leader-failure", checks=())
    result = ReviewPipeline(SessionReviewer(FailedLeaderWithOwnedWorker(str(observations)))).review(
        configuration, artifact)
    assert result.status == "inconclusive"
    assert result.reasons == ("review_evidence_nonpass", "technical:reviewer_call_failed",
                              "client:reviewer_call_failed"), result.reasons
    records = sorted(tmp.glob("failed-leader-observation-*.json"))
    assert len(records) == 2
    try:
        for record in records:
            observation = json.loads(record.read_text(encoding="ascii"))
            assert observation["pgid"] != os.getpgrp()
            _assert_exact_group_empty(observation["pgid"])
        claims = (configuration.state_root / configuration.request_id / "sessions").glob("*.json")
        receipts = [json.loads(claim.read_text(encoding="utf-8"))["process_receipt"] for claim in claims]
        assert len(receipts) == 2 == len(set(receipts))
        for receipt in receipts:
            proof = json.loads(Path(receipt).read_text(encoding="utf-8"))
            assert proof["reason"] == "reviewer_call_failed"
            assert proof["termination"]["termination_proof"] == "wait_exit_proof"
            assert not (Path(receipt).parent / "liveness.json").exists()
            with pytest.raises(ReviewError, match="reviewer_call_failed"):
                _read_process_receipt(Path(receipt).parent, artifact.validated_read(),
                                      kind="review", session_id=Path(receipt).parent.name)
    finally:
        for record in records:
            _cleanup_exact_group(json.loads(record.read_text(encoding="ascii"))["pgid"])


@pytest.mark.parametrize("value", [None, "not-bytes", 5, bytearray(b"https://fixture.invalid @" * 500)])
def test_receipt_scanner_rejects_malformed_buffer_types(value):
    import sqwidix.review_pipeline as module
    with pytest.raises(ReviewError, match="secret_detection_failed"):
        module._assert_reviewable_receipt_bytes(value)



def test_scanner_result_is_rejected_when_owned_group_cleanup_is_unknown(tmp_path, monkeypatch):
    import sqwidix.review_pipeline as module
    from sqwidix.nextgen_review_artifact import ChildExitObservation
    from test_nextgen_executor import _cleanup_exact_group
    children = []
    def spawn(*args, **kwargs):
        process = real_spawn([sys.executable, "-I", "-c", "print('reviewable')"],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        children.append(process)
        return process
    real_child = module.OwnedChild
    real_spawn = module.subprocess.Popen
    class UnknownTermination(real_child):
        def terminate(self):
            return ChildExitObservation("unknown", "termination_unconfirmed", self.process.pid)

    class FailedTermination(real_child):
        def terminate(self):
            raise ReviewError("termination_signal_unconfirmed")

    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(module, "OwnedChild", UnknownTermination)
    try:
        with pytest.raises(ReviewError, match="termination_unconfirmed"):
            module._assert_reviewable_receipt_bytes(b"ordinary synthetic evidence @ ://" * 250)
        monkeypatch.setattr(module, "OwnedChild", FailedTermination)
        with pytest.raises(ReviewError, match="secret_detection_failed"):
            module._assert_reviewable_receipt_bytes(b"ordinary synthetic evidence @ ://" * 250)
    finally:
        for process in children:
            if process.poll() is None:
                os.killpg(process.pid, __import__("signal").SIGKILL)
            process.wait(timeout=3)
            _cleanup_exact_group(process.pid)



@pytest.mark.parametrize("caller", ["review", "builder"])
def test_shared_stop_does_not_repeat_failed_live_leader_construction(tmp_path, monkeypatch, caller):
    """A failed ownership constructor must not become the finalizer's retry loop."""
    import select
    import signal
    import sqwidix.review_pipeline as module
    from sqwidix.nextgen_review_artifact import OwnedChild
    from sqwidix.nextgen_executor import _stop_owned
    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group

    class FailedLiveLeaderConstructor(OwnedChild):
        def __init__(self, process, **kwargs):
            assert process.poll() is None
            raise ReviewError("child_ownership_unknown")

    monkeypatch.setattr(module, "OwnedChild", FailedLiveLeaderConstructor)
    read_fd, write_fd = os.pipe()
    process = None
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-c",
             "import os,signal,sys; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
             "os.write(int(sys.argv[1]),b'R'); signal.pause()", str(write_fd)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, pass_fds=(write_fd,), close_fds=True)
        os.close(write_fd)
        write_fd = -1
        assert select.select([read_fd], [], [], 3)[0], "owned child readiness timed out"
        assert os.read(read_fd, 1) == b"R" and process.poll() is None
        assert os.getpgid(process.pid) == process.pid != os.getpgrp()
        started = time.monotonic()
        if caller == "review":
            observation = module._stop_owned_process(process)
            assert observation.termination_proof == "wait_exit_proof", observation
        else:
            stopped, reason = _stop_owned(process)
            assert stopped, reason
        assert time.monotonic() - started < 4
        assert process.poll() == -signal.SIGKILL
        _assert_exact_group_empty(process.pid)
    finally:
        for descriptor in (read_fd, write_fd):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        if process is not None:
            # Test cleanup remains valid whether the adverse assertion passed or
            # the old constructor failure leaked a live TERM-resistant child.
            observation = OwnedChild._from_new_session(process).terminate()
            assert observation.termination_proof == "wait_exit_proof", observation
            _cleanup_exact_group(process.pid)



def test_scanner_constructor_failure_stops_real_owned_group(monkeypatch):
    import sqwidix.review_pipeline as module
    from sqwidix.nextgen_review_artifact import OwnedChild
    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group
    import select
    children = []
    observed = []
    real_spawn = module.subprocess.Popen

    def spawn(_args, **kwargs):
        child = None
        read_fd, write_fd = os.pipe()
        try:
            environment = {**kwargs["env"], "SYNTHETIC_READY_FD": str(write_fd)}
            child = real_spawn([sys.executable, "-I", "-c",
                                "import os,sys; os.write(int(os.environ['SYNTHETIC_READY_FD']),b'R'); "
                                "sys.stdin.buffer.read()"],
                               **{**kwargs, "env": environment, "pass_fds": (write_fd,)})
            children.append(child)
            os.close(write_fd)
            write_fd = -1
            assert child.pid == os.getpgid(child.pid) != os.getpgrp()
            assert select.select([read_fd], [], [], 3)[0], "scanner child readiness timed out"
            assert os.read(read_fd, 1) == b"R" and child.poll() is None
            return child
        finally:
            for descriptor in (read_fd, write_fd):
                if descriptor >= 0:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass

    def failed_constructor(process):
        assert process.poll() is None
        observed.append({"pid": process.pid, "pgid": os.getpgid(process.pid)})
        raise ReviewError("child_ownership_unknown")

    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(module, "OwnedChild", failed_constructor)
    process = None
    try:
        with pytest.raises(ReviewError, match="child_ownership_unknown"):
            module._assert_reviewable_receipt_bytes(b"ordinary synthetic evidence @ ://" * 250)
        assert len(children) == 1
        assert len(observed) == 1
        process = children[0]
        assert observed == [{"pid": process.pid, "pgid": process.pid}]
        assert process.pid != os.getpgrp()
        assert process.poll() is not None
        _assert_exact_group_empty(process.pid)
    finally:
        for child in children:
            # A failed test must reap its direct leader too: SIGKILL alone can
            # leave a zombie whose reaping is required for PGID emptiness.
            proof = OwnedChild._from_new_session(child).terminate()
            assert proof.termination_proof == "wait_exit_proof", proof
            assert child.poll() is not None
            _cleanup_exact_group(child.pid)


@pytest.mark.parametrize("observed_at", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("role", ["technical", "client"])
def test_immediate_transport_rejects_nonfinite_timestamp_after_real_child_exit(fixture, role, observed_at):
    """A real review child returns first; mutate only its transport evidence."""
    class NonfiniteTimestampProcess(ReviewProcess):
        def call(self, request, directory, deadline, cancel):
            output = super().call(request, directory, deadline, cancel)
            proof_before = json.loads((directory / "process-receipt.json").read_bytes())
            termination = ChildExitObservation(**proof_before["termination"])
            assert termination.termination_proof == "wait_exit_proof"
            target = output["decision"]
            if target["view"] == role:
                target["observed_at"] = observed_at
                envelope = {"format": "nextgen.review-child-return.v1", "value": output}
                raw = json.dumps(envelope).encode("utf-8")
                directory.chmod(0o700)
                (directory / "home").chmod(0o700)
                result_path = directory / "child-result.json"
                result_path.write_bytes(raw)
                assert stat.S_IMODE(result_path.stat().st_mode) == 0o600
                self._receipt(directory, directory / "request.json",
                              (directory / "whole-input.json").read_bytes(),
                              "review_process_complete", termination)
            return output

    tmp, _repo, artifact = fixture
    control_spec = spec(tmp, artifact.path, request_id="finite-transport-" + role + repr(observed_at))
    control = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()))
    accepted = control.review(control_spec, artifact)
    assert accepted.status == "accepted"
    control_path = control._result_path(control_spec)
    original = control_path.read_bytes()
    assert control.resume(control_spec, artifact).status == "accepted"
    assert control_path.read_bytes() == original

    configuration = spec(tmp, artifact.path, request_id="nonfinite-transport-" + role + repr(observed_at))
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()), process=NonfiniteTimestampProcess())
    result = pipeline.review(configuration, artifact)
    assert result.status != "accepted"
    assert role + ":decision_timestamp_missing" in result.reasons
    for attempt in result.attempts:
        for view in (attempt.technical, attempt.client):
            assert view is None or math.isfinite(view.observed_at)
    proofs = sorted(configuration.state_root.glob(configuration.request_id + "/processes/*/process-receipt.json"))
    assert proofs
    records = [(path, json.loads(path.read_bytes())) for path in proofs]
    assert all(proof["termination"]["termination_proof"] == "wait_exit_proof" for _path, proof in records)
    rejected = [(path, proof) for path, proof in records
                if "review_result_unreadable" in proof["redactions"].values()]
    assert len(rejected) == 1
    rejected_path, proof = rejected[0]
    with pytest.raises(ReviewError, match="^review_result_unreadable$"):
        ReviewProcess._result(rejected_path.parent)


@pytest.mark.parametrize("entry", ["construct", "resume", "require_accepted"])
@pytest.mark.parametrize("observed_at", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("role", ["technical", "client"])
def test_saved_decision_rejects_nonfinite_timestamp_at_pipeline_entries(fixture, entry, observed_at, role):
    """Reject nonfinite times in the typed model before any acceptance fence."""
    tmp, _repo, artifact = fixture
    configuration = spec(tmp, artifact.path, request_id="finite-time-" + entry + repr(observed_at))
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()))
    accepted = pipeline.review(configuration, artifact)
    assert accepted.status == "accepted"
    path = pipeline._result_path(configuration)
    assert pipeline.require_accepted(configuration, path, artifact).status == "accepted"
    original = path.read_bytes()
    assert pipeline.resume(configuration, artifact).status == "accepted"
    assert path.read_bytes() == original
    raw = json.loads(original)
    for view in (role,):
        raw["attempts"][0][view]["observed_at"] = observed_at
    path.write_text(json.dumps(raw), encoding="utf-8")
    if entry == "construct":
        with pytest.raises(ReviewError, match="^decision_timestamp_missing$"):
            PipelineResult.parse(raw, artifact=artifact)
    elif entry == "resume":
        saved = pipeline.resume(configuration, artifact)
        assert saved is not None
        assert saved.status != "accepted"
        assert "result_unreadable" in saved.reasons
    else:
        with pytest.raises(ReviewError, match="^result_unreadable$"):
            pipeline.require_accepted(configuration, path, artifact)


@pytest.mark.parametrize("field", ["body_sha256", "tail_sha256"])
@pytest.mark.parametrize("entry", ["construct", "resume", "require_accepted"])
def test_each_decision_binds_to_the_reopened_body_and_exact_tail(fixture, field, entry):
    tmp, _repo, artifact = fixture
    configuration = spec(tmp, artifact.path, request_id="proof-binding-" + entry + "-" + field)
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()))
    accepted = pipeline.review(configuration, artifact)
    assert accepted.status == "accepted"
    path = pipeline._result_path(configuration)
    assert pipeline.resume(configuration, artifact).status == "accepted"
    raw = json.loads(path.read_text(encoding="utf-8"))
    for view in ("technical", "client"):
        raw["attempts"][0][view][field] = "0" * 64
    assert raw["attempts"][0]["body_sha256"] == accepted.attempts[-1].body_sha256
    assert raw["attempts"][0]["tail_sha256"] == accepted.attempts[-1].tail_sha256
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ReviewError, match="decision_artifact_binding"):
        if entry == "construct":
            PipelineResult.parse(raw, artifact=artifact)
        elif entry == "resume":
            saved = pipeline.resume(configuration, artifact)
            assert saved is not None
            raise ReviewError(saved.reasons[-1])
        else:
            pipeline.require_accepted(configuration, path, artifact)


class RealPairGateway(LocalConfiguredGateway):
    """Real child gateways coordinated only by inherited FD readiness."""

    def __init__(self, descriptors, *, modes=None, wait_exit="", capture_root="", event_fd=0):
        super().__init__(modes=modes)
        self.descriptors = dict(descriptors)
        self.wait_exit = wait_exit
        self.capture_root = str(capture_root)
        self.event_fd = event_fd

    def _event(self, profile, event):
        if self.event_fd:
            row = {"event": event, "view": profile.view, "pid": os.getpid(),
                   "monotonic": time.monotonic()}
            os.write(self.event_fd, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))

    @staticmethod
    def _wait_readable(descriptor, timeout):
        import select
        if timeout <= 0:
            raise ReviewError("review_timeout")
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise ReviewError("review_timeout")
            # A subsecond fixture clock may be paused only during real child
            # setup. The wait still observes the shared absolute fake deadline
            # once that clock resumes; it is not refreshed by each poll.
            if select.select([descriptor], [], [], min(left, 0.025))[0]:
                return

    def _wait_peer_exit(self, peer_pid, remaining_seconds):
        # Linux PIDFD readiness is actual process-exit evidence, not a timer or
        # a patched clock. The PID itself arrived from the peer's os.getpid().
        descriptor = os.pidfd_open(peer_pid)
        try:
            self._wait_readable(descriptor, remaining_seconds)
        finally:
            os.close(descriptor)

    def complete(self, profile, messages, *, remaining_seconds):
        if self.capture_root:
            root = Path(self.capture_root)
            root.mkdir(mode=0o700, exist_ok=True)
            record = {"view": profile.view, "pid": os.getpid(), "messages": messages,
                      "remaining_seconds": remaining_seconds, "entered_monotonic": time.monotonic()}
            (root / (profile.view + ".json")).write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
            self._event(profile, "callback-captured")
        mode = self.modes.get(profile.view, "pass")
        if mode == "hang":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        write_fd = self.descriptors["t2c_w"] if profile.view == "technical" else self.descriptors["c2t_w"]
        read_fd = self.descriptors["c2t_r"] if profile.view == "technical" else self.descriptors["t2c_r"]
        # Both model invocations advertise their real PID before either adverse
        # result. A sequential driver cannot satisfy this two-way barrier.
        os.write(write_fd, str(os.getpid()).encode("ascii"))
        self._wait_readable(read_fd, remaining_seconds)
        peer_pid = int(os.read(read_fd, 64))
        assert peer_pid > 1 and peer_pid != os.getpid()
        os.kill(peer_pid, 0)
        self._event(profile, "overlap")
        if self.wait_exit == profile.view:
            self._wait_peer_exit(peer_pid, remaining_seconds)
            self._event(profile, "peer-exited")
        if mode == "safe-stdout":
            os.write(1, b"ordinary child diagnostics\n")
            mode = "pass"
        elif mode == "secret":
            os.write(1, b"sk-" + b"Aa0" * 10)
            mode = "pass"
        if mode == "hang":
            signal.pause()
            raise AssertionError("unreachable bounded pair fixture")
        previous = self.modes.get(profile.view)
        self.modes[profile.view] = mode
        try:
            reply = super().complete(profile, messages, remaining_seconds=remaining_seconds)
        finally:
            if previous is None:
                self.modes.pop(profile.view, None)
            else:
                self.modes[profile.view] = previous
        self._event(profile, "model-complete")
        return reply


class PairSetupClock:
    """Shared test-only monotonic gate around real child process setup.

    Time is real until the first spawn, frozen only while the required real
    gateway callbacks are established, then continues from the same absolute
    instant. Neither the configured budget nor its common deadline is changed.
    """

    def __init__(self):
        import mmap
        import struct
        self._struct = struct
        self._real = time.monotonic
        self.fd = os.memfd_create("nextgen-review-test-clock")
        os.ftruncate(self.fd, 24)
        self._memory = mmap.mmap(self.fd, 24)
        self._struct.pack_into("<ddd", self._memory, 0, 0.0, 0.0, 0.0)

    def _state(self):
        return self._struct.unpack_from("<ddd", self._memory)

    def __call__(self):
        mode, frozen, resumed = self._state()
        if mode == 0.0:
            return self._real()
        if mode == 1.0:
            return frozen
        return frozen + max(0.0, self._real() - resumed)

    def freeze(self):
        mode, frozen, resumed = self._state()
        if mode == 0.0:
            self._struct.pack_into("<ddd", self._memory, 0, 1.0, self._real(), resumed)

    def release(self):
        mode, frozen, _resumed = self._state()
        if mode == 1.0:
            self._struct.pack_into("<ddd", self._memory, 0, 2.0, frozen, self._real())

    def close(self):
        self._memory.close()
        os.close(self.fd)

    def child_prelude(self):
        # The real Popen command remains a fresh interpreter/session/PGID. Only
        # its monotonic function reads this inherited shared test clock.
        return (
            "import mmap as _pair_mmap, struct as _pair_struct, time as _pair_time\n"
            "_pair_real_clock = _pair_time.monotonic\n"
            "_pair_clock_map = _pair_mmap.mmap(" + str(self.fd) + ", 24)\n"
            "def _pair_setup_clock():\n"
            "    mode, frozen, resumed = _pair_struct.unpack_from('<ddd', _pair_clock_map)\n"
            "    if mode == 0.0:\n"
            "        return _pair_real_clock()\n"
            "    if mode == 1.0:\n"
            "        return frozen\n"
            "    return frozen + max(0.0, _pair_real_clock() - resumed)\n"
            "_pair_time.monotonic = _pair_setup_clock\n"
        )


def pair_descriptors():
    t2c_r, t2c_w = os.pipe()
    c2t_r, c2t_w = os.pipe()
    event_r, event_w = os.pipe()
    return {"t2c_r": t2c_r, "t2c_w": t2c_w, "c2t_r": c2t_r, "c2t_w": c2t_w,
            "event_r": event_r, "event_w": event_w,
            # Metadata is deliberately not an inherited OS descriptor. Complete
            # rows and partial bytes survive a particular spawn's readiness wait.
            "event_buffer": {"received": bytearray(), "events": []}}


def close_pair_descriptors(descriptors):
    for descriptor in descriptors.values():
        if type(descriptor) is not int:
            continue
        try:
            os.close(descriptor)
        except OSError:
            pass


def pair_spawn(descriptors, children, identities, *, setup_clock=None, ready_children=0):
    inherited = tuple(descriptor for descriptor in descriptors.values() if type(descriptor) is int)
    inherited += () if setup_clock is None else (setup_clock.fd,)
    real_spawn = subprocess.Popen
    event_buffer = descriptors["event_buffer"]
    received = event_buffer["received"]
    captured = event_buffer["events"]

    def wait_callback(child, view):
        import select
        pidfd = os.pidfd_open(child.pid)
        try:
            outer = setup_clock._real() + 10.0
            while True:
                left = outer - setup_clock._real()
                if left <= 0:
                    raise AssertionError("real child callback readiness was not established")
                readable, _writable, _exceptional = select.select(
                    [descriptors["event_r"], pidfd], [], [], min(0.1, left))
                if descriptors["event_r"] in readable:
                    received.extend(os.read(descriptors["event_r"], 65536))
                    ready = False
                    while b"\n" in received:
                        line, _separator, remainder = received.partition(b"\n")
                        received[:] = remainder
                        event = json.loads(line)
                        # A readiness read owns the raw FD bytes, not just its
                        # target. Retain every complete row before any return.
                        captured.append(event)
                        if (event.get("event"), event.get("view")) == ("callback-captured", view):
                            ready = True
                    if ready:
                        return
                if pidfd in readable and child.poll() is not None:
                    raise AssertionError("child exited before its required gateway callback")
        finally:
            os.close(pidfd)

    def spawn(command, **kwargs):
        if setup_clock is not None:
            setup_clock.freeze()
            command = list(command)
            script_index = command.index("-c") + 1
            command[script_index] = setup_clock.child_prelude() + command[script_index]
        child = real_spawn(command, **kwargs, pass_fds=inherited)
        children.append(child)
        proc_stat = Path("/proc") / str(child.pid) / "stat"
        identities.append({"pid": child.pid, "pgid": os.getpgid(child.pid),
                           "start_ticks": proc_stat.read_text(encoding="ascii").split()[21],
                           "session_id": Path(command[-1]).parent.name})
        if setup_clock is not None:
            request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
            view = json.loads(request["whole_input"]["input"])["view"]
            wait_callback(child, view)
            if len(children) == ready_children:
                setup_clock.release()
        return child

    return spawn


def pair_events(descriptors):
    event_buffer = descriptors["event_buffer"]
    received = event_buffer["received"]
    captured = event_buffer["events"]
    events = list(captured)
    captured.clear()
    os.set_blocking(descriptors["event_r"], False)
    while True:
        try:
            block = os.read(descriptors["event_r"], 65536)
        except BlockingIOError:
            break
        if not block:
            break
        received.extend(block)
    while b"\n" in received:
        line, _separator, remainder = received.partition(b"\n")
        received[:] = remainder
        events.append(json.loads(line))
    return events


def assert_pair_processes_reaped(children, identities):
    from test_nextgen_executor import _assert_exact_group_empty
    assert len(children) == len(identities) == 2
    for child, identity in zip(children, identities, strict=True):
        assert child.returncode is not None
        assert identity["pid"] == child.pid
        assert identity["pgid"] == child.pid != os.getpgrp()
        _assert_exact_group_empty(child.pid)


def finish_pair_children(children):
    for child in children:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=3)


def pair_budget_configuration(tmp, artifact, request_id, seconds):
    base = spec(tmp, artifact.path, request_id=request_id)
    return ReviewSpec(request_id, "parent-correlation", tmp / "state", base.technical, base.client,
                      base.required_checks, Budget(seconds=seconds, steps=2, cycles=1))


class InterruptOnFirstReceipt(ReviewProcess):
    """Deliver one genuine SIGINT to this test process at the first seal."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.signals_sent = 0

    def _receipt(self, directory, request_file, whole_bytes, reason, termination=None):
        if not self.signals_sent:
            self.signals_sent += 1
            os.kill(os.getpid(), signal.SIGINT)
        return super()._receipt(directory, request_file, whole_bytes, reason, termination)


class InterruptFirstUnknownClose(ReviewProcess):
    """Strike capture close only after real group cleanup returned UNKNOWN."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.signals_sent = 0
        self.close_calls = 0
        self.operations = []
        self.interrupted_close = None

    def _start(self, operation):
        self.operations.append(operation)
        return super()._start(operation)

    def _close_captures(self, operation):
        self.close_calls += 1
        if self.signals_sent == 0:
            child = operation.child
            assert child is not None
            assert operation.termination is not None
            assert operation.termination.termination_proof == "unknown"
            os.killpg(child.pgid, 0)
            self.interrupted_close = {
                "pid": child.process.pid,
                "pgid": child.pgid,
                "leader_returncode": child.process.poll(),
                "termination": operation.termination.__dict__,
            }
            self.signals_sent += 1
            os.kill(os.getpid(), signal.SIGINT)
        return super()._close_captures(operation)


def interrupt_owned_identity(child, command):
    stat_row = (Path("/proc") / str(child.pid) / "stat").read_text(encoding="ascii").split()
    return {"pid": child.pid, "pgid": os.getpgid(child.pid), "os_session_id": os.getsid(child.pid),
            "start_ticks": stat_row[21], "session_id": Path(command[-1]).parent.name}


def interrupt_pair_spawn(descriptors, children, identities):
    spawn = pair_spawn(descriptors, children, identities)

    def recorded_spawn(command, **kwargs):
        child = spawn(command, **kwargs)
        identities[-1]["os_session_id"] = os.getsid(child.pid)
        return child

    return recorded_spawn


def interrupt_cleanup_evidence(children, identities):
    """Prove only the known synthetic groups exited; never scan host processes."""
    from test_nextgen_executor import _assert_exact_group_empty

    assert len(children) == len(identities)
    records = []
    for child, identity in zip(children, identities, strict=True):
        assert identity["pid"] == identity["pgid"] == identity["os_session_id"] == child.pid != os.getpgrp()
        returncode = child.wait(timeout=3)
        _assert_exact_group_empty(identity["pgid"])
        records.append({**identity, "returncode": returncode,
                        "leader_wait": "wait_exit_proof", "owned_group": "empty"})
    return records


def finish_interrupt_children(children, identities):
    from test_nextgen_executor import _cleanup_exact_group

    for child, identity in zip(children, identities, strict=True):
        if child.poll() is None:
            try:
                os.killpg(identity["pgid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait(timeout=3)
    for identity in identities:
        _cleanup_exact_group(identity["pgid"])


def write_interrupt_report(path, process, cancel, records, **extra):
    path.write_text(json.dumps({"signals_sent": process.signals_sent,
                                "keyboard_interrupt_propagated": True,
                                "durable_owner_stop_set": cancel.is_set,
                                "owned_children": records, **extra}, indent=2, sort_keys=True),
                    encoding="utf-8")


def test_default_public_sigint_during_receipt_never_starts_client(fixture):
    from sqwidix.stop import CancelToken

    tmp, _repo, artifact = fixture
    configuration = pair_budget_configuration(tmp, artifact, "default-sigint-receipt", 15.0)
    children, identities = [], []

    def spawn(command, **kwargs):
        child = subprocess.Popen(command, **kwargs)
        children.append(child)
        identities.append(interrupt_owned_identity(child, command))
        return child

    cancel = CancelToken()
    process = InterruptOnFirstReceipt(spawn=spawn)
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()), cancel=cancel, process=process)
    try:
        with pytest.raises(KeyboardInterrupt):
            # No pair executor: this is the unchanged public sequential wiring.
            pipeline.review(configuration, artifact)
        assert process.signals_sent == 1
        assert len(children) == len(identities) == 1
        records = interrupt_cleanup_evidence(children, identities)
        assert records[0]["returncode"] == 0
        assert not cancel.is_set
        claims = list((configuration.state_root / configuration.request_id / "sessions").glob("*.json"))
        assert len(claims) == 1
        assert json.loads(claims[0].read_text(encoding="utf-8"))["state"] == "pending"
        assert not list((configuration.state_root / configuration.request_id / "processes").glob(
            "*/process-receipt.json"))
        assert not pipeline._result_path(configuration).exists()
        write_interrupt_report(tmp / "default-sigint-receipt-cleanup.json", process, cancel, records,
                               public_pair_executor_injected=False, child_count=len(children))
    finally:
        finish_interrupt_children(children, identities)


def test_default_sigint_cleanup_error_preserves_interrupt(fixture, monkeypatch):
    from sqwidix.stop import CancelToken

    tmp, _repo, artifact = fixture
    configuration = pair_budget_configuration(tmp, artifact, "default-sigint-close-error", 15.0)
    children, identities, captures = [], [], []

    def spawn(command, **kwargs):
        child = subprocess.Popen(command, **kwargs)
        children.append(child)
        identities.append(interrupt_owned_identity(child, command))
        return child

    cancel = CancelToken()
    process = ReviewProcess(spawn=spawn)
    process.signals_sent = 0

    def interrupt_result(directory):
        process.signals_sent += 1
        os.kill(os.getpid(), signal.SIGINT)
        return ReviewProcess._result(directory)

    real_close = process._close_captures
    close_failure = [True]

    def fail_first_close(operation):
        captures.append(operation)
        if close_failure[0]:
            close_failure[0] = False
            raise OSError("synthetic capture close failure during SIGINT cleanup")
        return real_close(operation)

    monkeypatch.setattr(process, "_result", interrupt_result)
    monkeypatch.setattr(process, "_close_captures", fail_first_close)
    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()), cancel=cancel, process=process)
    try:
        with pytest.raises(KeyboardInterrupt):
            pipeline.review(configuration, artifact)
        assert process.signals_sent == 1 and not close_failure[0]
        assert len(children) == len(identities) == 1
        records = interrupt_cleanup_evidence(children, identities)
        assert records[0]["returncode"] == 0
        assert not cancel.is_set
        assert not pipeline._result_path(configuration).exists()
        write_interrupt_report(tmp / "default-sigint-close-error-cleanup.json", process, cancel, records,
                               capture_close_failure_observed=True)
    finally:
        for operation in captures:
            real_close(operation)
        finish_interrupt_children(children, identities)


class InterruptDescendantGateway(RealPairGateway):
    """A TERM-resistant real descendant confirms readiness before technical returns."""

    def available(self, profile):
        if profile.view == "client":
            source = (
                "import json,os,signal,sys; from pathlib import Path; "
                "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                "row={'pid':os.getpid(),'pgid':os.getpgid(0),'ppid':os.getppid(),"
                "'os_session_id':os.getsid(0),'start_ticks':Path('/proc/self/stat').read_text().split()[21]}; "
                "os.write(int(sys.argv[1]),json.dumps(row,sort_keys=True).encode('ascii')); signal.pause()"
            )
            subprocess.Popen([sys.executable, "-I", "-c", source, str(self.descriptors["descendant_w"])],
                             stdin=subprocess.DEVNULL, close_fds=True,
                             pass_fds=(self.descriptors["descendant_w"],))
        return True

    def complete(self, profile, messages, *, remaining_seconds):
        if profile.view == "technical":
            self._wait_readable(self.descriptors["descendant_r"], remaining_seconds)
            row = json.loads(os.read(self.descriptors["descendant_r"], 4096))
            assert row["pgid"] != os.getpid() and row["os_session_id"] == row["pgid"]
            root = Path(self.capture_root)
            root.mkdir(mode=0o700, exist_ok=True)
            (root / "descendant.json").write_text(json.dumps(row, sort_keys=True), encoding="ascii")
        return super().complete(profile, messages, remaining_seconds=remaining_seconds)


def test_pair_sigint_during_receipt_propagates_and_reaps_descendant(fixture):
    from test_nextgen_executor import _assert_exact_group_empty
    from sqwidix.stop import CancelToken

    tmp, _repo, artifact = fixture
    descendant_r, descendant_w = os.pipe()
    descriptors = {**pair_descriptors(), "descendant_r": descendant_r, "descendant_w": descendant_w}
    children, identities = [], []
    configuration = pair_budget_configuration(tmp, artifact, "pair-sigint-receipt", 15.0)
    capture = tmp / "pair-sigint-capture"
    gateway = InterruptDescendantGateway(descriptors, modes={"technical": "pass", "client": "hang"},
                                         capture_root=capture, event_fd=descriptors["event_w"])
    cancel = CancelToken()
    process = InterruptOnFirstReceipt(spawn=interrupt_pair_spawn(descriptors, children, identities))
    pipeline = ReviewPipeline(SessionReviewer(gateway), cancel=cancel, process=process)
    try:
        with pytest.raises(KeyboardInterrupt):
            pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
        assert process.signals_sent == 1
        assert len(children) == len(identities) == 2
        records = interrupt_cleanup_evidence(children, identities)
        assert [row["returncode"] for row in records] == [0, -signal.SIGKILL]
        assert not cancel.is_set
        descendant = json.loads((capture / "descendant.json").read_text(encoding="ascii"))
        assert descendant["pgid"] == descendant["os_session_id"] == identities[1]["pgid"]
        assert descendant["ppid"] == children[1].pid
        _assert_exact_group_empty(descendant["pgid"])
        proofs = [json.loads(path.read_text(encoding="utf-8")) for path in
                  (configuration.state_root / configuration.request_id / "processes").glob("*/process-receipt.json")]
        assert len(proofs) == 1
        assert proofs[0]["reason"] == "review_cancelled"
        assert proofs[0]["termination"] == {"termination_proof": "wait_exit_proof", "reason": "",
                                             "pid": children[1].pid}
        assert not pipeline._result_path(configuration).exists()
        write_interrupt_report(tmp / "pair-sigint-receipt-cleanup.json", process, cancel, records,
                               public_pair_executor_injected=True, descendant=descendant,
                               receipt_count=len(proofs))
    finally:
        finish_interrupt_children(children, identities)
        close_pair_descriptors(descriptors)


@pytest.mark.parametrize("interrupt_child", [1, 2])
def test_pair_sigint_during_incomplete_registration_cleans_started_children(
        fixture, monkeypatch, interrupt_child):
    import sqwidix.review_pipeline as module
    from sqwidix.stop import CancelToken

    tmp, _repo, artifact = fixture
    descriptors = pair_descriptors()
    children, identities = [], []
    configuration = pair_budget_configuration(
        tmp, artifact, "pair-sigint-registration-" + str(interrupt_child), 15.0)
    gateway = RealPairGateway(descriptors, modes={"technical": "hang", "client": "hang"})
    cancel = CancelToken()
    process = InterruptOnFirstReceipt(spawn=interrupt_pair_spawn(descriptors, children, identities))
    pipeline = ReviewPipeline(SessionReviewer(gateway), cancel=cancel, process=process)
    real_owned_child = module.OwnedChild

    def incomplete_registration(child, **kwargs):
        owned = real_owned_child(child, **kwargs)
        if len(children) == interrupt_child:
            # Popen and OwnedChild construction succeeded, but assignment to the
            # operation has not completed when the genuine signal arrives.
            os.kill(os.getpid(), signal.SIGINT)
        return owned

    monkeypatch.setattr(module, "OwnedChild", incomplete_registration)
    try:
        with pytest.raises(KeyboardInterrupt):
            pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
        assert len(children) == len(identities) == interrupt_child
        records = interrupt_cleanup_evidence(children, identities)
        assert not cancel.is_set
        assert not pipeline._result_path(configuration).exists()
        write_interrupt_report(tmp / ("pair-sigint-registration-" + str(interrupt_child) + "-cleanup.json"),
                               process, cancel, records, interrupt_child=interrupt_child)
    finally:
        finish_interrupt_children(children, identities)
        close_pair_descriptors(descriptors)


@pytest.mark.parametrize("control_type", [SystemExit, GeneratorExit])
def test_seal_propagates_non_exception_control_flow(tmp_path, monkeypatch, control_type):
    from sqwidix.review_pipeline import _ProcessOperation

    operation = _ProcessOperation({}, tmp_path, time.monotonic() + 5)
    operation.request_file = tmp_path / "request.json"
    process = ReviewProcess()

    def interrupt_receipt(*_args, **_kwargs):
        raise control_type(19)

    monkeypatch.setattr(process, "_receipt", interrupt_receipt)
    with pytest.raises(control_type) as failure:
        process._seal(operation)
    assert failure.value.args == (19,)
    assert operation.done


@pytest.mark.parametrize("mode", ["default", "pair"])
def test_public_sigint_close_retains_unknown_liveness_and_drains(fixture, mode):
    import select
    from sqwidix.stop import CancelToken
    from test_nextgen_executor import _assert_exact_group_empty

    tmp, _repo, artifact = fixture
    configuration = pair_budget_configuration(tmp, artifact, "sigint-close-unknown-" + mode, 15.0)
    children, identities, signal_calls = [], [], []
    ready_r, ready_w = os.pipe()
    process = None
    report = {}

    def spawn(command, **kwargs):
        child = subprocess.Popen(command, **kwargs, pass_fds=(ready_w,))
        children.append(child)
        identities.append(interrupt_owned_identity(child, command))
        assert select.select([ready_r], [], [], 5)[0], "child readiness timeout"
        assert os.read(ready_r, 1) == b"R"
        assert child.poll() is None
        return child

    def signal_group(pgid, sig):
        signal_calls.append({"pgid": pgid, "signal": signal.Signals(sig).name,
                             "after_parent_interrupt": process.signals_sent > 0})
        if sig == signal.SIGKILL:
            raise PermissionError("injected real-PGID SIGKILL failure")
        os.killpg(pgid, sig)

    def group_alive(pgid):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        return True

    gateway = HangingGateway(stage="output", ignore_term=True, ready_fd=ready_w)
    cancel = CancelToken()
    process = InterruptFirstUnknownClose(spawn=spawn, signal_group=signal_group)
    pipeline = ReviewPipeline(SessionReviewer(gateway), cancel=cancel, process=process)
    result = None
    interrupted = False
    try:
        try:
            if mode == "pair":
                result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
            else:
                # No pair executor: the default remains one real sequential child.
                result = pipeline.review(configuration, artifact)
        except KeyboardInterrupt:
            interrupted = True

        process_root = configuration.state_root / configuration.request_id / "processes"
        process_dirs = {path.name: path for path in process_root.glob("*") if path.is_dir()}
        live = []
        for child, identity in zip(children, identities, strict=True):
            if group_alive(identity["pgid"]):
                live.append({**identity, "leader_returncode": child.poll()})
        liveness = {}
        receipts = {}
        for session_id, directory in process_dirs.items():
            liveness_path = directory / "liveness.json"
            receipt_path = directory / "process-receipt.json"
            if liveness_path.exists():
                liveness[session_id] = json.loads(liveness_path.read_text(encoding="utf-8"))
            if receipt_path.exists():
                receipts[session_id] = json.loads(receipt_path.read_text(encoding="utf-8"))
        claims = {}
        for path in (configuration.state_root / configuration.request_id / "sessions").glob("*.json"):
            claims[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        operations = [{
            "role": operation.role,
            "session_id": operation.directory.name,
            "done": operation.done,
            "error": None if operation.error is None else operation.error.code,
            "reason": operation.reason,
            "termination": None if operation.termination is None else operation.termination.__dict__,
            "captures_closed": all(stream is None or stream.closed for stream in (operation.out, operation.err)),
        } for operation in process.operations]
        live_sessions = {row["session_id"] for row in live}
        missing_liveness = [row["session_id"] for row in live if row["session_id"] not in liveness]
        typed_failure_live = [row["session_id"] for row in operations
                              if row["done"] and row["error"] == "reviewer_call_failed"
                              and row["session_id"] in live_sessions]
        post_interrupt_drains = {identity["pgid"]: sum(
            1 for row in signal_calls
            if row["pgid"] == identity["pgid"] and row["signal"] == "SIGKILL"
            and row["after_parent_interrupt"]) for identity in identities}
        report = {
            "case": mode,
            "signals_sent": process.signals_sent,
            "close_calls": process.close_calls,
            "interrupted_close": process.interrupted_close,
            "keyboard_interrupt_propagated": interrupted,
            "pipeline_result": None if result is None else result.as_dict(),
            "durable_pipeline_result_exists": pipeline._result_path(configuration).exists(),
            "durable_owner_stop_set": cancel.is_set,
            "child_count": len(children),
            "live_before_test_cleanup": live,
            "operations": operations,
            "liveness": liveness,
            "receipt_reasons": {key: value["reason"] for key, value in receipts.items()},
            "pending_claims": [key for key, value in claims.items() if value.get("state") == "pending"],
            "complete_claims": [key for key, value in claims.items() if value.get("state") == "complete"],
            "missing_liveness_for_live_owned_groups": missing_liveness,
            "typed_reviewer_call_failed_with_live_owned_group": typed_failure_live,
            "post_interrupt_sigkill_drain_attempts": post_interrupt_drains,
            "termination_signals_before_fixture_cleanup": signal_calls,
        }

        assert interrupted and process.signals_sent == 1
        assert result is None and not pipeline._result_path(configuration).exists()
        assert not cancel.is_set
        assert len(children) == len(identities) == (2 if mode == "pair" else 1)
        assert live_sessions == {identity["session_id"] for identity in identities}
        assert not report["complete_claims"]
        assert not typed_failure_live
        assert not missing_liveness
        assert post_interrupt_drains == {identity["pgid"]: 1 for identity in identities}
        assert all(row["captures_closed"] for row in operations)
        assert all(row["done"] and row["error"] == "termination_unconfirmed" for row in operations)
        assert all(row["termination"]["termination_proof"] == "unknown" for row in operations)
        for identity in identities:
            retained = liveness[identity["session_id"]]
            assert retained["state"] == "unknown"
            assert retained["reason"] == "termination_signal_unconfirmed"
            assert retained["pid"] == identity["pid"]
            assert retained["pgid"] == identity["pgid"]
            receipt = receipts.get(identity["session_id"])
            if receipt is not None:
                assert receipt["reason"] == "termination_unconfirmed"
                assert receipt["termination"]["termination_proof"] == "unknown"
                assert receipt["termination"]["pid"] == identity["pid"]
    finally:
        # This separate fixture cleanup never feeds the post-interrupt drain
        # assertions above. It targets only captured real descendant PGIDs.
        if process is not None:
            for operation in process.operations:
                ReviewProcess._close_captures(operation)
        for child, identity in zip(children, identities, strict=True):
            if group_alive(identity["pgid"]):
                os.killpg(identity["pgid"], signal.SIGKILL)
            child.wait(timeout=3)
        for identity in identities:
            _assert_exact_group_empty(identity["pgid"])
        for descriptor in (ready_r, ready_w):
            try:
                os.close(descriptor)
            except OSError:
                pass
        report["test_cleanup"] = {
            "child_returncodes": [child.returncode for child in children],
            "exact_owned_pgids_empty": [identity["pgid"] for identity in identities],
        }
        report_path = tmp / ("sigint-close-unknown-" + mode + "-cleanup.json")
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        report_path.chmod(0o600)


def test_pair_real_barrier_reverse_completion_order_and_fresh_identities(fixture):
    tmp, _repo, artifact = fixture
    prior_sessions, prior_pids = set(), set()
    real_clock = time.monotonic
    for iteration in range(2):
        descriptors = pair_descriptors()
        children, identities, lifecycle = [], [], []
        capture_root = tmp / ("pair-capture-" + str(iteration))
        gateway = RealPairGateway(descriptors, wait_exit="technical", capture_root=capture_root,
                                  event_fd=descriptors["event_w"])
        configuration = pair_budget_configuration(tmp, artifact, "pair-reverse-" + str(iteration), 5.0)
        setup_clock = PairSetupClock()
        try:
            # Freeze only real child setup through both actual FD callbacks.
            # The absolute D and configured 5.0 seconds are never recomputed;
            # pair_spawn releases into continuously advancing time before waits.
            time.monotonic = setup_clock
            pipeline = ReviewPipeline(
                SessionReviewer(gateway), clock=setup_clock,
                process=ReviewProcess(spawn=pair_spawn(
                    descriptors, children, identities, setup_clock=setup_clock, ready_children=2),
                    observe=lambda event, role, message: lifecycle.append((event, role, message))))
            entered = time.monotonic()
            result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
            assert result.status == "accepted", result.as_dict()
            assert result.budget.steps_reported == 2 and result.budget.remaining_steps == 0
            assert len(result.attempts) == 1
            assert lifecycle[:2] == [("start", "technical", "complete"),
                                     ("start", "client", "complete")]
            assert [item for item in lifecycle if item[0] == "result"] == [
                ("result", "client", "complete"), ("result", "technical", "complete")]
            assert_pair_processes_reaped(children, identities)
            assert {child.returncode for child in children} == {0}
            events = pair_events(descriptors)
            assert [row["event"] for row in events].count("overlap") == 2
            technical_exit = next(index for index, row in enumerate(events)
                                  if row["view"] == "technical" and row["event"] == "peer-exited")
            client_complete = next(index for index, row in enumerate(events)
                                   if row["view"] == "client" and row["event"] == "model-complete")
            assert client_complete < technical_exit

            attempt = result.attempts[0]
            decisions = (attempt.technical, attempt.client)
            assert [item.view for item in decisions] == ["technical", "client"]
            assert len({item.session_id for item in decisions}) == 2
            by_pid = {identity["session_id"]: identity for identity in identities}
            assert set(by_pid) == {item.session_id for item in decisions}
            assert len({identity["pid"] for identity in identities}) == 2
            assert len({identity["start_ticks"] for identity in identities}) == 2

            requests = {}
            for decision in decisions:
                directory = configuration.state_root / configuration.request_id / "processes" / decision.session_id
                requests[decision.view] = json.loads((directory / "request.json").read_text(encoding="utf-8"))
                claim = json.loads((configuration.state_root / configuration.request_id / "sessions" /
                                    (decision.session_id + ".json")).read_text(encoding="utf-8"))
                receipt_path = Path(claim["process_receipt"])
                assert receipt_path == directory / "process-receipt.json"
                proof = json.loads(receipt_path.read_text(encoding="utf-8"))
                identity = by_pid[decision.session_id]
                assert proof["termination"] == {"termination_proof": "wait_exit_proof", "reason": "",
                                                 "pid": identity["pid"]}
                assert not (directory / "liveness.json").exists()
            common_deadline = requests["technical"]["deadline"]
            assert requests["client"]["deadline"] == common_deadline
            assert entered - 5.0 < common_deadline < time.monotonic() + 5.0
            for name in ("body", "tail", "body_sha256", "tail_sha256", "input_sha256"):
                assert requests["technical"]["whole_input"][name] == requests["client"]["whole_input"][name]

            callbacks = {path.stem: json.loads(path.read_text(encoding="utf-8"))
                         for path in capture_root.iterdir()}
            assert set(callbacks) == {"technical", "client"}
            assert setup_clock._state()[0] == 2.0
            frozen_setup = setup_clock._state()[1]
            check_evidence = []
            for view, callback in callbacks.items():
                assert callback["pid"] == by_pid[decisions[0 if view == "technical" else 1].session_id]["pid"]
                assert 0 < callback["remaining_seconds"] < 5.0
                assert callback["entered_monotonic"] == frozen_setup
                assert callback["entered_monotonic"] + callback["remaining_seconds"] <= common_deadline + 0.001
                payload = json.loads(callback["messages"][1]["content"])
                assert payload["review_input"]["view"] == view
                assert payload["review_input"]["candidate_sha"] == attempt.candidate_sha
                assert payload["review_input"]["body_sha256"] == attempt.body_sha256
                assert payload["review_input"]["tail_sha256"] == attempt.tail_sha256
                assert len(callback["messages"]) == 2
                check_evidence.append(payload["trusted_check_evidence"])
            assert check_evidence[0] == check_evidence[1]
            assert not prior_sessions & {item.session_id for item in decisions}
            assert not prior_pids & {identity["pid"] for identity in identities}
            prior_sessions |= {item.session_id for item in decisions}
            prior_pids |= {identity["pid"] for identity in identities}
        finally:
            time.monotonic = real_clock
            finish_pair_children(children)
            close_pair_descriptors(descriptors)
            setup_clock.close()


def test_pair_event_stream_retains_real_child_rows_exactly_once(tmp_path):
    from test_nextgen_executor import _assert_exact_group_empty

    descriptors = pair_descriptors()
    control_r, control_w = os.pipe()
    descriptors.update(control_r=control_r, control_w=control_w)
    clock = PairSetupClock()
    children, identities = [], []
    request_dir = tmp_path / "session"
    request_dir.mkdir(mode=0o700)
    request = request_dir / "request.json"
    request.write_text(json.dumps({"whole_input": {"input": json.dumps({"view": "technical"})}}),
                       encoding="utf-8")
    child_source = (
        "import json,os,sys\n"
        "event_fd,control_fd=int(sys.argv[1]),int(sys.argv[2])\n"
        "def emit(rows):\n"
        "    raw=b''.join((json.dumps(row,sort_keys=True)+'\\n').encode() for row in rows)\n"
        "    assert os.write(event_fd,raw)==len(raw)\n"
        "pid=os.getpid()\n"
        "emit(["
        "{'event':'callback-captured','view':'technical','pid':pid,'sequence':1},"
        "{'event':'overlap','view':'client','pid':pid,'sequence':2},"
        "{'event':'model-complete','view':'client','pid':pid,'sequence':3}])\n"
        "assert os.read(control_fd,1)==b'x'\n"
        "emit(["
        "{'event':'overlap','view':'technical','pid':pid,'sequence':4},"
        "{'event':'model-complete','view':'technical','pid':pid,'sequence':5}])\n"
    )
    try:
        spawn = pair_spawn(descriptors, children, identities, setup_clock=clock, ready_children=1)
        child = spawn([sys.executable, "-I", "-c", child_source, str(descriptors["event_w"]),
                       str(control_r), str(request)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        assert child.pid == identities[0]["pid"] == identities[0]["pgid"]
        initial = [
            {"event": "callback-captured", "view": "technical", "pid": child.pid, "sequence": 1},
            {"event": "overlap", "view": "client", "pid": child.pid, "sequence": 2},
            {"event": "model-complete", "view": "client", "pid": child.pid, "sequence": 3},
        ]
        assert pair_events(descriptors) == initial
        assert pair_events(descriptors) == []
        os.write(control_w, b"x")
        assert child.wait(timeout=3) == 0
        later = [
            {"event": "overlap", "view": "technical", "pid": child.pid, "sequence": 4},
            {"event": "model-complete", "view": "technical", "pid": child.pid, "sequence": 5},
        ]
        assert pair_events(descriptors) == later
        assert pair_events(descriptors) == []
        _assert_exact_group_empty(child.pid)
    finally:
        finish_pair_children(children)
        close_pair_descriptors(descriptors)
        clock.close()
        for identity in identities:
            _assert_exact_group_empty(identity["pgid"])


def test_pair_event_stream_neighbor_callback_cannot_satisfy_requested_view(tmp_path):
    from test_nextgen_executor import _assert_exact_group_empty

    descriptors = pair_descriptors()
    clock = PairSetupClock()
    children, identities = [], []
    request_dir = tmp_path / "session"
    request_dir.mkdir(mode=0o700)
    request = request_dir / "request.json"
    request.write_text(json.dumps({"whole_input": {"input": json.dumps({"view": "technical"})}}),
                       encoding="utf-8")
    child_source = (
        "import json,os,signal,sys,time\n"
        "event_fd=int(sys.argv[1])\n"
        "pid=os.getpid()\n"
        "def write(rows):\n"
        "    raw=b''.join((json.dumps(row,sort_keys=True)+'\\n').encode() for row in rows)\n"
        "    assert os.write(event_fd,raw)==len(raw)\n"
        "write([{'event':'callback-captured','view':'client','pid':pid,'sequence':1}])\n"
        "time.sleep(0.2)\n"
        "write(["
        "{'event':'callback-captured','view':'technical','pid':pid,'sequence':2},"
        "{'event':'overlap','view':'technical','pid':pid,'sequence':3},"
        "{'event':'model-complete','view':'technical','pid':pid,'sequence':4}])\n"
        "signal.pause()\n"
    )
    try:
        spawn = pair_spawn(descriptors, children, identities, setup_clock=clock, ready_children=1)
        child = spawn([sys.executable, "-I", "-c", child_source, str(descriptors["event_w"]),
                       str(request)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        assert child.poll() is None
        expected = [
            {"event": "callback-captured", "view": "client", "pid": child.pid, "sequence": 1},
            {"event": "callback-captured", "view": "technical", "pid": child.pid, "sequence": 2},
            {"event": "overlap", "view": "technical", "pid": child.pid, "sequence": 3},
            {"event": "model-complete", "view": "technical", "pid": child.pid, "sequence": 4},
        ]
        assert pair_events(descriptors) == expected
        assert [row["sequence"] for row in pair_events(descriptors)] == []
    finally:
        finish_pair_children(children)
        close_pair_descriptors(descriptors)
        clock.close()
        for identity in identities:
            _assert_exact_group_empty(identity["pgid"])


def test_pair_barrier_sequential_control_cannot_satisfy_friend_readiness(fixture):
    tmp, _repo, artifact = fixture
    descriptors = pair_descriptors()
    children, identities = [], []
    configuration = pair_budget_configuration(tmp, artifact, "pair-sequential-control", 0.5)
    setup_clock = PairSetupClock()
    real_clock = time.monotonic
    try:
        time.monotonic = setup_clock
        pipeline = ReviewPipeline(SessionReviewer(RealPairGateway(
            descriptors, wait_exit="technical", capture_root=tmp / "sequential-capture",
            event_fd=descriptors["event_w"])), clock=setup_clock,
            process=ReviewProcess(spawn=pair_spawn(
                descriptors, children, identities, setup_clock=setup_clock, ready_children=1)))
        result = pipeline.review(configuration, artifact)
        assert result.status == "inconclusive"
        assert "technical:review_timeout" in result.reasons
        assert len(children) == 1 and len(identities) == 1
        assert len(list((configuration.state_root / configuration.request_id / "sessions").glob("*.json"))) == 1
        processes = list((configuration.state_root / configuration.request_id / "processes").iterdir())
        assert len(processes) == 1
        assert json.loads((processes[0] / "process-receipt.json").read_text())["reason"] == "review_timeout"
        assert {path.stem for path in (tmp / "sequential-capture").iterdir()} == {"technical"}
    finally:
        time.monotonic = real_clock
        finish_pair_children(children)
        close_pair_descriptors(descriptors)
        setup_clock.close()
        if identities:
            from test_nextgen_executor import _assert_exact_group_empty
            _assert_exact_group_empty(identities[0]["pgid"])


@pytest.mark.parametrize("bad_role", ["technical", "client"])
def test_pair_fatal_cancels_and_reaps_both_real_process_groups(fixture, bad_role):
    from test_nextgen_executor import _assert_exact_group_empty
    tmp, _repo, artifact = fixture
    descriptors = pair_descriptors()
    children, identities = [], []
    hang_role = "client" if bad_role == "technical" else "technical"
    configuration = pair_budget_configuration(tmp, artifact, "pair-fatal-" + bad_role, 15.0)
    gateway = RealPairGateway(descriptors, modes={bad_role: "bad", hang_role: "hang"})
    pipeline = ReviewPipeline(SessionReviewer(gateway),
                              process=ReviewProcess(spawn=pair_spawn(descriptors, children, identities)))
    started = time.monotonic()
    try:
        result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
        assert result.status == "inconclusive"
        assert bad_role + ":review_output_malformed" in result.reasons
        assert hang_role + ":review_cancelled" in result.reasons
        assert time.monotonic() - started < 4
        assert_pair_processes_reaped(children, identities)
        proofs = [json.loads(path.read_text(encoding="utf-8")) for path in
                  (configuration.state_root / configuration.request_id / "processes").glob("*/process-receipt.json")]
        assert len(proofs) == 2
        assert all(proof["termination"]["termination_proof"] == "wait_exit_proof" for proof in proofs)
        assert all(not (configuration.state_root / configuration.request_id / "processes" /
                        identity["session_id"] / "liveness.json").exists() for identity in identities)
        for identity in identities:
            _assert_exact_group_empty(identity["pgid"])
    finally:
        finish_pair_children(children)
        close_pair_descriptors(descriptors)


def test_pair_common_deadline_forwarded_without_refill(fixture):
    tmp, _repo, artifact = fixture
    descriptors = pair_descriptors()
    children, identities = [], []
    configuration = pair_budget_configuration(tmp, artifact, "pair-deadline", 0.75)
    capture = tmp / "deadline-capture"
    setup_clock = PairSetupClock()
    real_clock = time.monotonic
    try:
        time.monotonic = setup_clock
        pipeline = ReviewPipeline(SessionReviewer(RealPairGateway(
            descriptors, modes={"technical": "hang", "client": "hang"}, capture_root=capture,
            event_fd=descriptors["event_w"])), clock=setup_clock,
            process=ReviewProcess(spawn=pair_spawn(
                descriptors, children, identities, setup_clock=setup_clock, ready_children=2)))
        result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
        assert result.status == "inconclusive" and result.budget.remaining_seconds == 0
        assert "technical:review_timeout" in result.reasons
        assert "client:review_cancelled" in result.reasons
        requests = {}
        for identity in identities:
            directory = configuration.state_root / configuration.request_id / "processes" / identity["session_id"]
            request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
            requests[json.loads(request["whole_input"]["input"])["view"]] = request
            assert json.loads((directory / "deadline").read_text()) == request["deadline"]
            proof = json.loads((directory / "process-receipt.json").read_text())
            assert proof["termination"]["termination_proof"] == "wait_exit_proof"
        assert set(requests) == {"technical", "client"}
        common_deadline = requests["technical"]["deadline"]
        assert requests["client"]["deadline"] == common_deadline
        for path in capture.iterdir():
            callback = json.loads(path.read_text(encoding="utf-8"))
            assert 0 < callback["remaining_seconds"] < 0.75
            assert callback["entered_monotonic"] + callback["remaining_seconds"] <= common_deadline + 0.001
        assert_pair_processes_reaped(children, identities)
    finally:
        time.monotonic = real_clock
        finish_pair_children(children)
        close_pair_descriptors(descriptors)
        setup_clock.close()


def test_pair_preserves_valid_technical_fail_before_client_transport_error(fixture):
    tmp, _repo, artifact = fixture
    descriptors = pair_descriptors()
    children, identities = [], []
    configuration = pair_budget_configuration(tmp, artifact, "pair-valid-fail-then-error", 5.0)
    gateway = RealPairGateway(descriptors, modes={"technical": "reject", "client": "bad"}, wait_exit="client")
    pipeline = ReviewPipeline(SessionReviewer(gateway),
                              process=ReviewProcess(spawn=pair_spawn(descriptors, children, identities)))
    try:
        result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
        assert result.status == "inconclusive"
        assert "client:review_output_malformed" in result.reasons
        technical = result.attempts[0].technical
        assert technical is not None and technical.rejected and technical.findings
        assert technical.findings[0].code == "fixture-defect"
        assert result.attempts[0].client is None
        assert_pair_processes_reaped(children, identities)
    finally:
        finish_pair_children(children)
        close_pair_descriptors(descriptors)


def test_pair_plain_safe_stdout_remains_valid_scanned_diagnostic(fixture):
    import base64
    tmp, _repo, artifact = fixture
    descriptors = pair_descriptors()
    children, identities = [], []
    configuration = pair_budget_configuration(tmp, artifact, "pair-safe-stdout", 5.0)
    gateway = RealPairGateway(descriptors, modes={"technical": "safe-stdout", "client": "safe-stdout"})
    pipeline = ReviewPipeline(SessionReviewer(gateway),
                              process=ReviewProcess(spawn=pair_spawn(descriptors, children, identities)))
    try:
        result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
        assert result.status == "accepted", result.as_dict()
        for identity in identities:
            directory = configuration.state_root / configuration.request_id / "processes" / identity["session_id"]
            proof = json.loads((directory / "process-receipt.json").read_text())
            assert proof["evidence_state"] == "scanned_safe"
            stdout = next(item for item in proof["files"] if item["path"] == "stdout")
            assert base64.b64decode(stdout["content_base64"]) == b"ordinary child diagnostics\n"
        assert_pair_processes_reaped(children, identities)
    finally:
        finish_pair_children(children)
        close_pair_descriptors(descriptors)


def test_pair_prestart_failure_reports_not_started_without_fake_pid(fixture):
    tmp, _repo, artifact = fixture
    configuration = pair_budget_configuration(tmp, artifact, "pair-prestart-failure", 5.0)
    calls = []

    def fail_first_spawn(command, **kwargs):
        calls.append(command)
        raise OSError("injected prestart failure")

    pipeline = ReviewPipeline(SessionReviewer(LocalConfiguredGateway()),
                              process=ReviewProcess(spawn=fail_first_spawn))
    result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
    assert result.status == "inconclusive"
    assert len(calls) == 1
    assert result.budget.steps_reported == 2
    assert "technical:review_process_failed" in result.reasons
    assert "client:not_started" in result.reasons
    claims = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in
              (configuration.state_root / configuration.request_id / "sessions").glob("*.json")}
    assert len(claims) == 2
    client_claim = next(claim for claim in claims.values() if claim["reason"] == "not_started")
    assert "process_receipt" not in client_claim and "pid" not in client_claim
    technical_claim = next(claim for claim in claims.values() if claim["reason"] == "review_process_failed")
    technical_proof = json.loads(Path(technical_claim["process_receipt"]).read_text())
    assert technical_proof["termination"] is None
    assert not list((configuration.state_root / configuration.request_id / "processes").glob("*/liveness.json"))


def test_pair_secret_stdout_cancels_peer_and_never_exports_sentinel(fixture):
    tmp, _repo, artifact = fixture
    descriptors = pair_descriptors()
    children, identities = [], []
    configuration = pair_budget_configuration(tmp, artifact, "pair-secret-stdout", 15.0)
    gateway = RealPairGateway(descriptors, modes={"technical": "secret", "client": "hang"})
    pipeline = ReviewPipeline(SessionReviewer(gateway),
                              process=ReviewProcess(spawn=pair_spawn(descriptors, children, identities)))
    try:
        result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
        assert result.status == "inconclusive"
        assert "technical:secret_content_unreviewable" in result.reasons
        assert "client:review_cancelled" in result.reasons
        marker = b"sk-" + b"Aa0" * 10
        receipts = list((configuration.state_root / configuration.request_id / "processes").glob("*/process-receipt.json"))
        assert len(receipts) == 2
        secret = next(path for path in receipts if json.loads(path.read_text())["redactions"])
        _assert_synthetic_output_is_redacted(secret, marker)
        for body in (configuration.state_root / configuration.request_id).glob("**/*.json"):
            assert marker not in body.read_bytes()
        assert_pair_processes_reaped(children, identities)
    finally:
        finish_pair_children(children)
        close_pair_descriptors(descriptors)


def test_pair_unknown_cleanup_retains_live_pid_without_false_confirmation(fixture):
    tmp, _repo, artifact = fixture
    descriptors = pair_descriptors()
    children, identities = [], []
    configuration = pair_budget_configuration(tmp, artifact, "pair-cleanup-unknown", 15.0)
    gateway = RealPairGateway(descriptors, modes={"technical": "hang", "client": "bad"})

    def signal_group(pgid, sig):
        if sig == signal.SIGKILL and identities and pgid == identities[0]["pgid"]:
            raise PermissionError("injected pair SIGKILL failure")
        os.killpg(pgid, sig)

    pipeline = ReviewPipeline(SessionReviewer(gateway), process=ReviewProcess(
        spawn=pair_spawn(descriptors, children, identities), signal_group=signal_group))
    try:
        result = pipeline.review(configuration, artifact, pair_executor=pipeline._review_pair)
        assert result.status == "inconclusive"
        assert "client:review_output_malformed" in result.reasons
        assert "technical:termination_unconfirmed" in result.reasons
        assert len(children) == 2 and children[0].poll() is None
        assert os.getpgid(children[0].pid) == identities[0]["pgid"]
        liveness = configuration.state_root / configuration.request_id / "processes" / identities[0]["session_id"] / "liveness.json"
        retained = json.loads(liveness.read_text(encoding="utf-8"))
        assert retained["state"] == "unknown" and retained["pid"] == children[0].pid
        proof = json.loads((liveness.parent / "process-receipt.json").read_text())
        assert proof["termination"]["termination_proof"] != "wait_exit_proof"
        assert proof["termination"]["pid"] == children[0].pid
    finally:
        finish_pair_children(children)
        close_pair_descriptors(descriptors)
    assert_pair_processes_reaped(children, identities)


_TERMINAL_RETURN_FORMAT = "nextgen.review-child-return.v1"
_TERMINAL_MALFORMED_BODIES = {
    "missing-code": {"format": _TERMINAL_RETURN_FORMAT, "error": "ReviewError"},
    "numeric-code": {"format": _TERMINAL_RETURN_FORMAT, "error": "ReviewError", "code": 7},
    "invalid-identity-code": {"format": _TERMINAL_RETURN_FORMAT, "error": "ReviewError",
                              "code": "not a valid code!"},
    "wrong-error-kind": {"format": _TERMINAL_RETURN_FORMAT, "error": "ArbitraryError",
                         "code": "review_timeout"},
    "success-shaped-nonzero": {"format": _TERMINAL_RETURN_FORMAT,
                               "value": {"unexpected": "not an error"}},
}


def _real_terminal_child(tmp_path, name, body, *, expired):
    """Let a fresh real child author its result and exit in its own PGID."""
    import sqwidix.review_pipeline as module

    directory = tmp_path / name
    process = ReviewProcess()
    deadline = time.monotonic() + (0.02 if expired else 5.0)
    operation = process._prepare({"whole_input": {"input": "{}"}}, directory, deadline, role="technical")
    child = None
    try:
        operation.out = (directory / "stdout").open("w+b")
        operation.err = (directory / "stderr").open("w+b")
        (directory / "stdout").chmod(0o600)
        (directory / "stderr").chmod(0o600)
        raw_result = None if body is None else body if isinstance(body, str) else json.dumps(body, sort_keys=True)
        child_source = (
            "import os,sys\n"
            "from pathlib import Path\n"
            "root=Path(sys.argv[1])\n"
            "raw=sys.argv[2]\n"
            "if raw:\n"
            "    path=root/'child-result.json'\n"
            "    path.write_text(raw,encoding='utf-8')\n"
            "    os.chmod(path,0o600)\n"
            "raise SystemExit(int(sys.argv[3]))\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", child_source, str(directory),
             "" if raw_result is None else raw_result, "2"],
            stdin=subprocess.DEVNULL, stdout=operation.out, stderr=operation.err,
            start_new_session=True, close_fds=True)
        # The exact Popen and its spawn-proven PGID are owned before any wait or
        # later pre-return operation can remove the caller's opportunity to clean.
        operation.process = child
        operation.child = module.OwnedChild(child)
        operation.started = True
        child.wait(timeout=5)
        if expired:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(remaining + 0.005)
        return process, operation, child
    except BaseException:
        try:
            if child is not None:
                if operation.child is not None:
                    termination = operation.child.terminate()
                    if termination.termination_proof != "wait_exit_proof":
                        raise AssertionError("real terminal test child cleanup was not confirmed")
                elif child.poll() is None:
                    # Constructor failure still leaves an explicitly captured
                    # Popen; signal only it, never a discovered process/group.
                    child.kill()
                child.wait(timeout=3)
        except BaseException:
            # Cleanup/reaping must never replace the genuine pre-return error.
            try:
                if child is not None and child.poll() is None:
                    child.kill()
                if child is not None:
                    child.wait(timeout=3)
            except BaseException:
                pass
        finally:
            try:
                process._close_captures(operation)
            except BaseException:
                pass
        raise


def test_real_terminal_wait_timeout_cleans_owned_child_and_closes_captures(tmp_path, monkeypatch):
    import threading
    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group

    captured = []
    operations = []
    observations = {}
    observed = threading.Event()
    real_popen = subprocess.Popen
    real_prepare = ReviewProcess._prepare
    body = {"format": _TERMINAL_RETURN_FORMAT, "error": "ReviewError", "code": "review_timeout", "frames": []}

    def prepare(process, *args, **kwargs):
        operation = real_prepare(process, *args, **kwargs)
        operations.append((process, operation))
        return operation

    def paused_child(command, **kwargs):
        command = list(command)
        final_exit = "raise SystemExit(int(sys.argv[3]))"
        script_index = command.index("-c") + 1
        assert command[script_index].count(final_exit) == 1
        command[script_index] = "import signal\n" + command[script_index].replace(final_exit, "signal.pause()")
        child = real_popen(command, **kwargs)
        captured.append(child)
        return child

    def observe_live_result():
        try:
            deadline = time.monotonic() + 4.0
            result = tmp_path / "paused-child/child-result.json"
            while time.monotonic() < deadline:
                if captured and result.is_file():
                    child = captured[0]
                    try:
                        result_bytes = result.read_bytes()
                        parsed = json.loads(result_bytes)
                    except (OSError, ValueError):
                        time.sleep(0.005)
                        continue
                    stat_tail = (Path("/proc") / str(child.pid) / "stat").read_text().rpartition(")")[2].split()
                    os.killpg(child.pid, 0)
                    observations.update({
                        "pid": child.pid,
                        "pgid": os.getpgid(child.pid),
                        "session": os.getsid(child.pid),
                        "start_ticks": int(stat_tail[19]),
                        "leader_returncode": child.poll(),
                        "live_before_helper_cleanup": child.poll() is None,
                        "result_bytes": result_bytes,
                        "result_body": parsed,
                    })
                    return
                time.sleep(0.005)
            observations["error"] = "real child result/live proof was not observed before its wait deadline"
        except BaseException as exc:
            observations["error"] = type(exc).__name__ + ": " + str(exc)
        finally:
            observed.set()

    monkeypatch.setattr(ReviewProcess, "_prepare", prepare)
    monkeypatch.setattr(subprocess, "Popen", paused_child)
    observer = threading.Thread(target=observe_live_result)
    observer.start()
    try:
        with pytest.raises(subprocess.TimeoutExpired) as failure:
            _real_terminal_child(tmp_path, "paused-child", body, expired=False)
        assert failure.value.timeout == 5
        assert observed.wait(timeout=1)
        observer.join(timeout=1)
        assert not observer.is_alive()
        assert "error" not in observations, observations
        assert len(captured) == len(operations) == 1
        child = captured[0]
        process, operation = operations[0]
        assert observations["result_body"] == body
        assert observations["pid"] == observations["pgid"] == observations["session"] == child.pid
        assert observations["live_before_helper_cleanup"] is True
        assert observations["leader_returncode"] is None
        assert child.returncode in {-signal.SIGTERM, -signal.SIGKILL}
        assert operation.process is child and operation.child is not None and operation.started
        assert operation.out.closed and operation.err.closed
        result = tmp_path / "paused-child/child-result.json"
        assert result.read_bytes() == observations["result_bytes"]
        _assert_exact_group_empty(child.pid)
    finally:
        observed.wait(timeout=1)
        observer.join(timeout=1)
        for process, operation in operations:
            process._close_captures(operation)
        for child in captured:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=3)
            _cleanup_exact_group(child.pid)
            _assert_exact_group_empty(child.pid)


def _assert_terminal_child_outcome(process, operation, child, expected, *, result_reads):
    from test_nextgen_executor import _assert_exact_group_empty
    from sqwidix.stop import CancelToken

    reads = []
    real_result = process._result

    def counted(path):
        reads.append(path)
        return real_result(path)

    process._result = counted
    try:
        assert child.returncode == 2
        assert process._poll(operation, CancelToken()) is True
        assert operation.done and operation.error is not None
        assert operation.error.code == operation.reason == expected
        assert operation.value is None
        assert len(reads) == result_reads
        assert operation.termination is not None
        assert operation.termination.__dict__ == {
            "termination_proof": "wait_exit_proof", "reason": "", "pid": child.pid}
        receipt = json.loads((operation.directory / "process-receipt.json").read_text(encoding="utf-8"))
        assert receipt["reason"] == expected
        assert receipt["termination"] == operation.termination.__dict__
        assert not (operation.directory / "liveness.json").exists()
        _assert_exact_group_empty(child.pid)
    finally:
        process._close_captures(operation)


@pytest.mark.parametrize("case", sorted(_TERMINAL_MALFORMED_BODIES))
def test_expired_malformed_nonzero_child_preserves_review_timeout(tmp_path, case):
    process, operation, child = _real_terminal_child(
        tmp_path, "expired-" + case, _TERMINAL_MALFORMED_BODIES[case], expired=True)
    assert time.monotonic() >= operation.deadline
    _assert_terminal_child_outcome(process, operation, child, "review_timeout", result_reads=1)


@pytest.mark.parametrize("case", sorted(_TERMINAL_MALFORMED_BODIES))
def test_unexpired_malformed_nonzero_child_preserves_original_fallback(tmp_path, case):
    process, operation, child = _real_terminal_child(
        tmp_path, "unexpired-" + case, _TERMINAL_MALFORMED_BODIES[case], expired=False)
    assert time.monotonic() < operation.deadline
    _assert_terminal_child_outcome(process, operation, child, "reviewer_call_failed", result_reads=1)


@pytest.mark.parametrize("code", ["review_output_malformed", "review_timeout"])
def test_expired_canonical_typed_child_error_preserves_code(tmp_path, code):
    body = {"format": _TERMINAL_RETURN_FORMAT, "error": "ReviewError", "code": code,
            "frames": [{"source": "fixture.py", "line": 1, "function": "typed_child_boundary"}]}
    process, operation, child = _real_terminal_child(
        tmp_path, "expired-canonical-" + code, body, expired=True)
    assert time.monotonic() >= operation.deadline
    _assert_terminal_child_outcome(process, operation, child, code, result_reads=1)
