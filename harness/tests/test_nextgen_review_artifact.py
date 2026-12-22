from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from sqwidix.nextgen_review_artifact import (
    CandidateSnapshot, ReviewArtifact, _git, _private_capture,
    assert_reviewable_candidate_bytes, assert_reviewable_text, make_read_only,
)
from sqwidix.nextgen_review_models import ReviewError
from sqwidix.nextgen_review_artifact import sha_bytes


def test_private_capture_rejects_replacement_and_symlink_under_permissive_umask(tmp_path):
    import os
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    (root / "stdout").write_bytes(b"unchanged")
    (root / "target").write_bytes(b"unchanged")
    (root / "stderr").symlink_to(root / "target")
    previous = os.umask(0)
    try:
        for name in ("stdout", "stderr"):
            with pytest.raises(FileExistsError):
                _private_capture(root, name)
        stream = _private_capture(root, "builder.stdout")
        stream.close()
        assert (root / "builder.stdout").stat().st_mode & 0o777 == 0o600
        assert (root / "target").read_bytes() == b"unchanged"
        assert (root / "stdout").read_bytes() == b"unchanged"
    finally:
        os.umask(previous)


@pytest.mark.parametrize("codepoint", [0x1B, 0x202E, 0x2066])
def test_unicode_controls_are_not_silent_review_evidence(codepoint):
    hidden = "ordinary-prefix" + chr(codepoint) + "ordinary-suffix"
    with pytest.raises(ReviewError, match="unicode_control_unreviewable"):
        assert_reviewable_text(hidden)
    with pytest.raises(ReviewError, match="unicode_control_unreviewable"):
        assert_reviewable_candidate_bytes(hidden.encode("utf-8"))
    # Ordinary Unicode and permitted line separators are positive controls.
    assert_reviewable_text("ordinary\nРусский\t"
                           "text\r")


def test_printable_ascii_fast_path_preserves_control_boundaries():
    import unicodedata
    for codepoint in range(128):
        char = chr(codepoint)
        if unicodedata.category(char) in {"Cc", "Cf"} and char not in "\n\r\t":
            with pytest.raises(ReviewError, match="unicode_control_unreviewable"):
                assert_reviewable_text(char)
        else:
            assert_reviewable_text(char)
    assert_reviewable_text("".join(chr(codepoint) for codepoint in range(32, 127)) * 100)


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True,
                                   env={"PATH": "/usr/bin:/bin", "HOME": str(root),
                                        "GIT_CONFIG_NOSYSTEM": "1"}).strip()


def repository(tmp_path: Path) -> Path:
    root = tmp_path / "repository"
    root.mkdir()
    git(root, "init", "-q")
    (root / "fixture.txt").write_text("base\n", encoding="utf-8")
    git(root, "add", "fixture.txt")
    commit(root)
    return root


def commit(root: Path) -> str:
    git(root, "-c", "user.name=Local Fixture", "-c", "user.email=fixture@localhost",
        "-c", "core.hooksPath=/dev/null", "commit", "-qm", "local fixture")
    return git(root, "rev-parse", "HEAD")


def candidate(repository: Path, tmp_path: Path, name: str, *, parent: str | None = None,
              content: str = "verified\n", body: str | None = None) -> CandidateSnapshot:
    parent = parent or git(repository, "rev-parse", "HEAD")
    work = tmp_path / (name + "-candidate")
    git(repository, "worktree", "add", "--detach", str(work), parent)
    (work / "fixture.txt").write_text(content, encoding="utf-8")
    git(work, "add", "fixture.txt")
    sha = commit(work)
    # Capture starts with an ordinary writable detached candidate.
    assert work.stat().st_mode & 0o222
    document = body or json.dumps({"format": "nextgen.builder-body.v1", "goal": "test",
                                   "original": "root-prefix" + ("0123456789" * 600),
                                   "report": {"stop_reason": "finish", "partial": False}})
    result = CandidateSnapshot.capture(repository, work, request_id=name, parent_sha=parent,
                                       candidate_sha=sha, builder_body=document)
    assert not work.stat().st_mode & 0o222
    return result


def artifact_for(snapshot: CandidateSnapshot, tmp_path: Path) -> ReviewArtifact:
    return ReviewArtifact.create(tmp_path / (snapshot.request_id + "-artifact"), snapshot)


def _expected_provider_body(body):
    projection = json.loads(json.dumps(body))
    for name in ("candidate_path", "worktree_gitdir", "common_git_dir"):
        projection["snapshot"][name] = "<trusted-local-path-not-disclosed>"
    return projection


def test_full_body_explicit_tail_and_truncation_fail_closed(tmp_path: Path):
    repo = repository(tmp_path)
    original = candidate(repo, tmp_path, "one")
    first = artifact_for(original, tmp_path)
    view = first.validated_read()
    rendered_text = view.render(("hidden-test",), "technical")
    rendered = json.loads(rendered_text)
    assert view.body["snapshot"]["builder_body"] == original.builder_body
    assert rendered["original_body"] == _expected_provider_body(view.body)
    assert {key: rendered[key] for key in ("candidate_sha", "body_sha256", "tail_sha256", "input_sha256")} == {
        "candidate_sha": view.candidate.candidate_sha, "body_sha256": view.body_sha256,
        "tail_sha256": view.tail_sha256, "input_sha256": view.input_sha256,
    }
    assert "0123456789" * 600 in rendered_text
    assert view.tail is None
    assert first.body_sha256 == sha_bytes(first.body_bytes)
    replacement = candidate(repo, tmp_path, "two", parent=original.candidate_sha,
                            content="repaired\n", body=original.builder_body)
    repaired = first.derive(tmp_path / "repair-artifact", replacement)
    both = repaired.validated_read()
    assert both.body["snapshot"]["builder_body"] == original.builder_body
    assert both.candidate.candidate_sha == replacement.candidate_sha
    assert both.tail["original_body_sha256"] == first.body_sha256
    assert both.tail["original_input_sha256"] == first.input_sha256
    # Projections preserve the entire original and tail except the three
    # explicit local identities. Their hashes still refer to sealed bytes.
    projected = json.loads(both.render(("hidden-test",), "client"))
    assert projected["original_body"] == _expected_provider_body(both.body)
    assert projected["tail"] == _expected_provider_body(both.tail)
    assert projected["original_body"]["snapshot"]["builder_body"] == original.builder_body
    assert "diff_from_rejected_base64" in both.tail
    body = first.path.parent / "body.json"
    assert json.loads(first.body_bytes) == view.body
    raw = body.read_bytes()
    body.write_bytes(raw[:-3])
    with pytest.raises(ReviewError, match="artifact_truncated_or_changed"):
        ReviewArtifact.load(first.path)
    assert raw != b""


@pytest.mark.parametrize("damage", ["missing", "empty", "malformed", "too_large"])
def test_inaccessible_empty_malformed_and_bounded_reads_never_pass(tmp_path: Path, damage: str, monkeypatch: pytest.MonkeyPatch):
    first = artifact_for(candidate(repository(tmp_path), tmp_path, "case"), tmp_path)
    file = first.path.parent / "body.json"
    if damage == "missing":
        (first.path.parent / "body.json").unlink()
    elif damage == "empty":
        file.write_bytes(b"")
    elif damage == "malformed":
        file.write_text('{"format":', encoding="utf-8")
    else:
        import sqwidix.nextgen_review_artifact as module
        monkeypatch.setattr(module, "MAX_ARTIFACT_BYTES", 64)
    with pytest.raises(ReviewError):
        ReviewArtifact.load(first.path)


def test_dirty_candidate_stale_head_and_wrong_hash_cannot_be_reviewed(tmp_path: Path):
    repo = repository(tmp_path)
    snapshot = candidate(repo, tmp_path, "first")
    first = artifact_for(snapshot, tmp_path)
    root = Path(snapshot.candidate_path)
    import os
    root.chmod(0o755)
    for base, directories, files in os.walk(root):
        for name in directories:
            (Path(base) / name).chmod(0o755)
        for name in files:
            (Path(base) / name).chmod(0o644)
    (root / "untracked.txt").write_text("not reviewed\n", encoding="utf-8")
    with pytest.raises(ReviewError, match="dirty_untracked_or_ignored_candidate"):
        first.validated_read()
    (root / "untracked.txt").unlink()
    (root / "fixture.txt").write_text("changed\n", encoding="utf-8")
    with pytest.raises(ReviewError, match="dirty_untracked_or_ignored_candidate"):
        first.validated_read()
    git(root, "add", "fixture.txt")
    commit(root)
    make_read_only(root)
    with pytest.raises(ReviewError, match="stale_candidate"):
        first.validated_read()


def test_candidate_clean_at_capture_becomes_rejected_when_new_untracked_appears(tmp_path: Path):
    repo = repository(tmp_path)
    root = tmp_path / "dirty-candidate"
    parent = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "--detach", str(root), parent)
    (root / "fixture.txt").write_text("commit\n", encoding="utf-8")
    git(root, "add", "fixture.txt")
    sha = commit(root)
    (root / "untracked.txt").write_text("invisible if policy is wrong", encoding="utf-8")
    with pytest.raises(ReviewError, match="dirty_untracked_or_ignored_candidate"):
        CandidateSnapshot.capture(repo, root, request_id="dirty", parent_sha=parent, candidate_sha=sha,
                                  builder_body="full evidence")


def test_repair_rejects_a_merge_even_with_the_rejected_commit_as_first_parent(tmp_path: Path):
    repo = repository(tmp_path)
    original = candidate(repo, tmp_path, "rejected")
    side = tmp_path / "side-candidate"
    git(repo, "worktree", "add", "--detach", str(side), original.parent_sha)
    (side / "side.txt").write_text("independent side commit\n", encoding="utf-8")
    git(side, "add", "side.txt")
    side_sha = commit(side)
    merged_root = tmp_path / "merge-candidate"
    git(repo, "worktree", "add", "--detach", str(merged_root), original.candidate_sha)
    git(merged_root, "-c", "user.name=Local Fixture", "-c", "user.email=fixture@localhost",
        "-c", "core.hooksPath=/dev/null", "merge", "--no-ff", "--no-edit", side_sha)
    merged_sha = git(merged_root, "rev-parse", "HEAD")
    assert git(merged_root, "rev-list", "--parents", "-n", "1", merged_sha).split()[1:] == [
        original.candidate_sha, side_sha,
    ]
    # Ancestor-only validation would accept this two-parent candidate. Repair
    # must preserve the original body and only one exact incremental tail.
    # Initial capture is just as strict as repair: two parents are not a linear candidate.
    with pytest.raises(ReviewError, match="candidate_must_have_exactly_one_parent"):
        CandidateSnapshot.capture(repo, merged_root, request_id="merge", parent_sha=original.candidate_sha,
                                       candidate_sha=merged_sha, builder_body="merged builder report")
    original_artifact = artifact_for(original, tmp_path)
    # A normal descendant with an explicit tail is the positive control.
    replacement = candidate(repo, tmp_path, "one-parent-repair", parent=original.candidate_sha,
                            content="single-parent repaired\n")
    assert original_artifact.derive(tmp_path / "valid-repair-artifact", replacement).validated_read().tail is not None
    # Forge a merge only at the parent-index boundary after a valid positive control.
    import sqwidix.nextgen_review_artifact as module
    original_git = module._git
    def forged_parent(root, *args, **kwargs):
        if args[:4] == ("rev-list", "--parents", "-n", "1"):
            return args[4] + " " + original.candidate_sha + " " + side_sha + "\n"
        return original_git(root, *args, **kwargs)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "_git", forged_parent)
        with pytest.raises(ReviewError):
            original_artifact.derive(tmp_path / "forged-repair-artifact", replacement)


def test_snapshot_rejects_malformed_paths_gitlinks_and_unsafe_types(tmp_path: Path):
    snapshot = candidate(repository(tmp_path), tmp_path, "schema")
    data = json.loads(json.dumps(snapshot.as_dict()))
    data["files"][0]["git_mode"] = 100644
    with pytest.raises(ReviewError):
        CandidateSnapshot.parse(data)
    data = json.loads(json.dumps(snapshot.as_dict()))
    data["files"][0]["kind"] = "commit"
    with pytest.raises(ReviewError):
        CandidateSnapshot.parse(data)
    with pytest.raises(ReviewError):
        CandidateSnapshot.parse({"format": "nextgen.candidate-snapshot.v1"})


def test_ignored_capture_and_ignored_mutation_are_rejected_with_positive_control(tmp_path: Path):
    repo = repository(tmp_path)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text(exclude.read_text(encoding="utf-8") + "ignored-helper.py\nignored-dir/\n", encoding="utf-8")
    root = tmp_path / "ignored-candidate"
    parent = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "--detach", str(root), parent)
    (root / "fixture.txt").write_text("committed fixture\n", encoding="utf-8")
    git(root, "add", "fixture.txt")
    sha = commit(root)
    (root / "ignored-helper.py").write_text("x = 1\n", encoding="utf-8")
    (root / "ignored-dir").mkdir()
    (root / "ignored-dir" / "hidden.py").write_text("y = 2\n", encoding="utf-8")
    status = _git(root, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching", text=True)
    assert "ignored-helper.py" in status and "ignored-dir/" in status, status
    with pytest.raises(ReviewError, match="dirty_untracked_or_ignored_candidate"):
        CandidateSnapshot.capture(repo, root, request_id="ignored", parent_sha=parent,
                                  candidate_sha=sha, builder_body="complete builder report")
    (root / "ignored-helper.py").unlink()
    (root / "ignored-dir" / "hidden.py").unlink()
    (root / "ignored-dir").rmdir()
    snapshot = CandidateSnapshot.capture(repo, root, request_id="ignored", parent_sha=parent,
                                         candidate_sha=sha, builder_body="positive control")
    artifact = artifact_for(snapshot, tmp_path)
    artifact.validated_read()
    root.chmod(0o755)
    (root / "ignored-helper.py").write_text("postfreeze mutation\n", encoding="utf-8")
    with pytest.raises(ReviewError, match="dirty_untracked_or_ignored_candidate"):
        artifact.validated_read()


def test_safe_read_rejects_final_and_directory_symlinks_even_with_matching_data(tmp_path: Path):
    artifact = artifact_for(candidate(repository(tmp_path), tmp_path, "safe-io"), tmp_path)
    assert ReviewArtifact.load(artifact.path).body_sha256 == artifact.body_sha256
    assert artifact.validated_read().body_sha256 == artifact.body_sha256
    bundle = artifact.path.parent
    body = bundle / "body.json"
    original = body.read_bytes()
    outside = tmp_path / "foreign-body.json"
    outside.write_bytes(original)
    body.unlink()
    body.symlink_to(outside)
    with pytest.raises(ReviewError, match="artifact_unreadable|artifact_file_symlink"):
        artifact.validated_read()
    body.unlink()
    body.write_bytes(original)
    assert artifact.validated_read().body_sha256 == artifact.body_sha256
    sealed = tmp_path / "retained-directory"
    bundle.rename(sealed)
    bundle.symlink_to(sealed, target_is_directory=True)
    with pytest.raises(ReviewError, match="artifact_path_symlink"):
        artifact.validated_read()


def test_candidate_content_secrets_are_rejected_before_seal(tmp_path: Path, monkeypatch):
    repo = repository(tmp_path)
    root = tmp_path / "secret-candidate"
    parent = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "--detach", str(root), parent)
    (root / "fixture.txt").write_text("fixture-secret-marker\n", encoding="utf-8")
    git(root, "add", "fixture.txt")
    sha = commit(root)
    monkeypatch.setattr("sqwidix.nextgen_review_artifact.contains_secret",
                        lambda value: "fixture-secret-marker" in value)
    with pytest.raises(ReviewError, match="secret_content_unreviewable"):
        CandidateSnapshot.capture(repo, root, request_id="secret-diff", parent_sha=parent,
                                  candidate_sha=sha, builder_body="ordinary builder report")
    assert root.stat().st_mode & 0o222
    monkeypatch.setattr("sqwidix.nextgen_review_artifact.contains_secret", lambda value: False)
    snapshot = CandidateSnapshot.capture(repo, root, request_id="secret-diff", parent_sha=parent,
                                         candidate_sha=sha, builder_body="ordinary builder report")
    assert not root.stat().st_mode & 0o222
    assert "fixture-secret-marker" in snapshot.diff.decode("utf-8")


def test_binary_candidate_secret_is_found_before_freeze(tmp_path: Path, monkeypatch):
    repo = repository(tmp_path)
    root = tmp_path / "binary-candidate"
    parent = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "--detach", str(root), parent)
    (root / "fixture.bin").write_bytes(b"\xff\x00fixture-raw-binary-secret-marker\n")
    git(root, "add", "fixture.bin")
    sha = commit(root)
    monkeypatch.setattr("sqwidix.nextgen_review_artifact.contains_secret",
                        lambda value: "fixture-raw-binary-secret-marker" in value)
    with pytest.raises(ReviewError, match="secret_content_unreviewable"):
        CandidateSnapshot.capture(repo, root, request_id="binary-secret", parent_sha=parent,
                                  candidate_sha=sha, builder_body="local marker fixture")
    assert root.stat().st_mode & 0o222
    monkeypatch.setattr("sqwidix.nextgen_review_artifact.contains_secret", lambda value: False)
    snapshot = CandidateSnapshot.capture(repo, root, request_id="binary-secret", parent_sha=parent,
                                         candidate_sha=sha, builder_body="local marker fixture positive control")
    assert not root.stat().st_mode & 0o222
    assert len(snapshot.diff) > 0
    snapshot.as_dict()


def test_changed_file_secret_scope_uses_blob_ids_not_reverting_patch_text(tmp_path: Path, monkeypatch):
    repo = repository(tmp_path)
    (repo / "fixture.txt").write_text("fixture-local-sensitive-marker\nbase\n", encoding="utf-8")
    git(repo, "add", "fixture.txt")
    commit(repo)
    (repo / "fixture.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", "fixture.txt")
    commit(repo)
    parent = git(repo, "rev-parse", "HEAD")
    import sqwidix.nextgen_review_artifact as module
    monkeypatch.setattr(module, "contains_secret",
                        lambda value: "fixture-local-sensitive-marker" in value)
    root = tmp_path / "no-diff-linked"
    git(repo, "worktree", "add", "--detach", str(root), parent)
    (root / "new.txt").write_text("new ordinary content\n", encoding="utf-8")
    git(root, "add", "new.txt")
    sha = commit(root)
    snapshot = CandidateSnapshot.capture(repo, root, request_id="changed-scope",
                                         parent_sha=parent, candidate_sha=sha,
                                         builder_body="ordinary local report")
    assert not root.stat().st_mode & 0o222
    assert "fixture-local-sensitive-marker" not in snapshot.diff.decode("utf-8")
    # A deleted line is not evidence of a newly submitted secret. Raw diff and
    # added/modified file content still use the real detector in other cases.
    fixup = tmp_path / "changed-scope-candidate"
    git(repo, "worktree", "add", "--detach", str(fixup), parent)
    (fixup / "fixture.txt").write_text("fixture-local-sensitive-marker\n", encoding="utf-8")
    git(fixup, "add", "fixture.txt")
    sha = commit(fixup)
    with pytest.raises(ReviewError, match="secret_content_unreviewable"):
        CandidateSnapshot.capture(repo, fixup, request_id="changed-scope-bad",
                                  parent_sha=parent, candidate_sha=sha, builder_body="ordinary local report")


def _real_exited_owned_group(tmp_path: Path, exit_code: int = 17):
    import os
    import signal
    import sys
    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group

    class Fixture:
        pass
    fixture = Fixture()
    fixture.pgid = None
    fixture.cleanup = _cleanup_exact_group
    fixture.assert_empty = _assert_exact_group_empty
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    paths = [str(Path(__file__).parents[1] / "src"), str(Path(__file__).parent)]
    command = ("import sys; sys.path[:0]=" + repr(paths)
               + "; from pathlib import Path;"
               "from test_nextgen_executor import _write_owned_worker_pid;"
               "_write_owned_worker_pid(Path(" + repr(str(runtime)) + "), Path(" + repr(str(tmp_path / "owned-worker-observation.json")) + "));"
               "raise SystemExit(" + str(exit_code) + ")")
    fixture.process = subprocess.Popen(
        [sys.executable, "-I", "-c", command], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, start_new_session=True)
    fixture.process.wait(timeout=5)
    data = tmp_path.joinpath("owned-worker-observation.json")
    assert data.is_file()
    fixture.observation = json.loads(data.read_text(encoding="ascii"))
    fixture.pgid = fixture.observation["pgid"]
    assert fixture.pgid == fixture.process.pid != os.getpgrp()
    assert fixture.process.returncode == exit_code
    with pytest.raises(ProcessLookupError):
        os.getpgid(fixture.process.pid)
    return fixture


def _finish_owned_group_fixture(fixture) -> None:
    if fixture.process.stdout is not None:
        fixture.process.stdout.close()
    if fixture.process.stderr is not None:
        fixture.process.stderr.close()
    if fixture.pgid is not None:
        fixture.cleanup(fixture.pgid)


def test_owned_child_reaped_leader_still_terminates_owned_descendant(tmp_path):
    from sqwidix.nextgen_review_artifact import OwnedChild
    fixture = _real_exited_owned_group(tmp_path)
    try:
        started = __import__("time").monotonic()
        observation = OwnedChild(fixture.process).terminate()
        assert observation.termination_proof == "wait_exit_proof", observation
        assert __import__("time").monotonic() - started < 4
        fixture.assert_empty(fixture.pgid)
    finally:
        _finish_owned_group_fixture(fixture)


def test_owned_child_rejects_failed_group_signal_and_inaccessible_membership(tmp_path):
    from sqwidix.nextgen_review_artifact import OwnedChild
    import errno
    import signal
    fixture = _real_exited_owned_group(tmp_path)
    try:
        def denied_signal(_pgid, _sig):
            raise PermissionError(errno.EPERM, "synthetic group signal denied")
        observation = OwnedChild(fixture.process, signal_group=denied_signal).terminate()
        assert observation == type(observation)("unknown", "termination_signal_unconfirmed", fixture.pgid)
        worker = fixture.observation["worker"]
        assert __import__("os").kill(worker, 0) is None  # Did not fabricate a kill proof.
        def denied_probe(_pgid, _sig):
            raise PermissionError(errno.EPERM, "synthetic group membership denied")
        observation = OwnedChild(fixture.process, group_probe=denied_probe).terminate()
        assert observation.termination_proof == "unknown"
        assert observation.reason == "termination_membership_unconfirmed"
    finally:
        _finish_owned_group_fixture(fixture)


def test_owned_child_no_descendant_immediate_success_is_a_positive_control(tmp_path):
    from sqwidix.nextgen_review_artifact import OwnedChild
    import sys
    process = subprocess.Popen([sys.executable, "-I", "-c", "raise SystemExit(0)"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        assert process.wait(timeout=5) == 0
        observation = OwnedChild(process).terminate()
        assert observation.termination_proof == "wait_exit_proof"
        from test_nextgen_executor import _assert_exact_group_empty
        _assert_exact_group_empty(process.pid)
    finally:
        if process.poll() is None:
            __import__("os").killpg(process.pid, __import__("signal").SIGKILL)
            process.wait(timeout=3)


def test_bounded_git_finalizes_a_completed_leader_with_owned_worker(tmp_path, monkeypatch):
    import sqwidix.nextgen_review_artifact as module
    from test_nextgen_executor import _cleanup_exact_group, _assert_exact_group_empty
    import sys
    import time
    children = []
    real_spawn = module.subprocess.Popen
    runtime = tmp_path / "helper-runtime"
    paths = [str(Path(__file__).parents[1] / "src"), str(Path(__file__).parent)]
    command = ("import sys; sys.path[:0]=" + repr(paths)
               + "; from pathlib import Path;"
               "from test_nextgen_executor import _write_owned_worker_pid;"
               "_write_owned_worker_pid(Path(" + repr(str(runtime)) + "), Path(" + repr(str(tmp_path / "owned-worker-observation.json")) + "));"
               "raise SystemExit(17)")
    def spawn(args, *spawn_args, **kwargs):
        child = real_spawn([sys.executable, "-I", "-c", command], *spawn_args,
                           **{**kwargs, "start_new_session": True})
        children.append(child)
        return child
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    try:
        started = time.monotonic()
        result = module._bounded_git(tmp_path, ("synthetic",), timeout=5)
        assert result.returncode == 17 and time.monotonic() - started < 5
        assert len(children) == 1
        observation_path = tmp_path / "owned-worker-observation.json"
        assert json.loads(observation_path.read_text(encoding="ascii"))["pgid"] == children[0].pid
        _assert_exact_group_empty(children[0].pid)
    finally:
        for child in children:
            _cleanup_exact_group(child.pid)


def test_bounded_git_constructor_failure_stops_real_owned_group(tmp_path, monkeypatch):
    import sqwidix.nextgen_review_artifact as module
    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group
    import os
    import select
    import sys
    import time
    children = []
    observed = []
    real_spawn = module.subprocess.Popen

    def spawn(_args, **kwargs):
        child = None
        read_fd, write_fd = os.pipe()
        try:
            environment = {**kwargs["env"], "SYNTHETIC_READY_FD": str(write_fd)}
            child = real_spawn([sys.executable, "-I", "-c",
                                "import os,signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                                "os.write(int(os.environ['SYNTHETIC_READY_FD']),b'R'); signal.pause()"],
                               **{**kwargs, "env": environment, "start_new_session": True,
                                  "pass_fds": (write_fd,)})
            children.append(child)
            os.close(write_fd)
            write_fd = -1
            assert child.pid == os.getpgid(child.pid) != os.getpgrp()
            assert select.select([read_fd], [], [], 3)[0], "TERM-resistant child readiness timed out"
            assert os.read(read_fd, 1) == b"R" and child.poll() is None
            return child
        finally:
            for descriptor in (read_fd, write_fd):
                if descriptor >= 0:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass

    def failed_constructor(process, **_kwargs):
        assert process.poll() is None
        observed.append({"pid": process.pid, "pgid": os.getpgid(process.pid)})
        raise ReviewError("child_ownership_unknown")

    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(module, "OwnedChild", failed_constructor)
    try:
        started = time.monotonic()
        with pytest.raises(ReviewError, match="child_ownership_unknown"):
            module._bounded_git(tmp_path, ("synthetic",), timeout=0.1)
        started_cleanup = time.monotonic() - started
        assert len(children) == len(observed) == 1
        process = children[0]
        assert observed[0] == {"pid": process.pid, "pgid": process.pid}
        assert process.pid != os.getpgrp()
        assert process.poll() is not None
        _assert_exact_group_empty(process.pid)
        assert started_cleanup < 4
    finally:
        for child in children:
            _cleanup_exact_group(child.pid)


def test_bounded_git_failed_constructor_cleanup_is_unknown(tmp_path, monkeypatch):
    import sqwidix.nextgen_review_artifact as module
    from test_nextgen_executor import _assert_exact_group_empty, _cleanup_exact_group
    import signal
    import sys
    children = []
    real_spawn = module.subprocess.Popen
    real_capture = module._CAPTURE_NEW_SESSION

    def spawn(_args, **kwargs):
        child = real_spawn([sys.executable, "-I", "-c",
                                  "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"],
                                 **{**kwargs, "start_new_session": True})
        children.append(child)
        return child

    def failed_constructor(process, **_kwargs):
        assert process.poll() is None
        raise ReviewError("child_ownership_unknown")

    def denied_signal(_pgid, _signal):
        raise PermissionError("synthetic exact-group signal denied")

    def unavailable_capture(process, signal_group=None, group_probe=None):
        return real_capture(process, signal_group=denied_signal, group_probe=denied_signal)

    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(module, "OwnedChild", failed_constructor)
    monkeypatch.setattr(module, "_CAPTURE_NEW_SESSION", unavailable_capture)
    try:
        with pytest.raises(ReviewError, match="git_termination_unconfirmed"):
            module._bounded_git(tmp_path, ("synthetic",), timeout=0.1)
        assert len(children) == 1 and children[0].poll() is None
        assert os.getpgid(children[0].pid) == children[0].pid != os.getpgrp()
    finally:
        monkeypatch.setattr(module, "_CAPTURE_NEW_SESSION", real_capture)
        for child in children:
            # The unknown-cleanup path intentionally leaves ownership live.
            # Test cleanup must reap the leader as well as emptying its PGID.
            cleaned = real_capture(child).terminate()
            assert cleaned.termination_proof == "wait_exit_proof"
            assert child.poll() is not None
            _cleanup_exact_group(child.pid)


def test_modified_binary_candidate_secret_is_exposed_before_seal(tmp_path: Path, monkeypatch):
    repo = repository(tmp_path)
    root = tmp_path / "modified-binary"
    parent = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "--detach", str(root), parent)
    # The binary-only NUL is unchanged fixture data, not newly submitted content.
    (root / "fixture.txt").write_bytes(b"base\x00\nbase\n")
    git(root, "add", "fixture.txt")
    parent = commit(root)
    marker = b"fixture-secret-in-modified-binary"
    (root / "fixture.txt").write_bytes(b"base\x00\n" + marker)
    git(root, "add", "fixture.txt")
    sha = commit(root)
    monkeypatch.setattr("sqwidix.nextgen_review_artifact.contains_secret", lambda value: marker.decode() in value)
    with pytest.raises(ReviewError, match="secret_content_unreviewable"):
        CandidateSnapshot.capture(repo, root, request_id="binary-modified",
                                  parent_sha=parent, candidate_sha=sha, builder_body="local ordinary report")
    assert root.stat().st_mode & 0o222
    monkeypatch.setattr("sqwidix.nextgen_review_artifact.contains_secret", lambda value: False)
    snapshot = CandidateSnapshot.capture(repo, root, request_id="binary-modified",
                                         parent_sha=parent, candidate_sha=sha, builder_body="ordinary local report")
    assert not root.stat().st_mode & 0o222
    ReviewArtifact.create(tmp_path / "binary-modified-artifact", snapshot).validated_read()
