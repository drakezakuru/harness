"""Contract tests for the consistent execution base (support for G0: all agents get one identifiable base)."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
from pathlib import Path
from typing import Any, Self

import pytest
from sqwidix.execution_base import (
    BASE_FORMAT,
    CACHED_SOURCE,
    LIVE_SOURCE,
    OWNERSHIP_FORMAT,
    BaseDescriptor,
    BaseError,
    Deletion,
    DependencyLock,
    OwnershipConflict,
    OwnershipJournal,
    assert_within,
    build_base,
    cached_origin_base,
    canonical_bytes,
    changes_from_git,
    clean_environment_issues,
    collect_files,
    compare_with_server,
    deletions_from_git,
    fetch_server_base,
    parse_dependency_files,
    plan_install,
    plan_worktree,
    sha256_text,
    validate_digest,
    validate_sha,
    verify_environment,
)

A_SHA = "a" * 40
B_SHA = "b" * 40
H_A = sha256_text(b"a")


def entry(path: str, size: int = 1, sha: str = H_A, mode: int = 0o644):
    from sqwidix.workspace_manifest import ManifestEntry

    return ManifestEntry(path, size, sha, mode)


def descriptor(**override: Any) -> BaseDescriptor:
    data: dict[str, Any] = {"base_sha": A_SHA, "files": (entry("a.txt"),), "deletions": (Deletion("old.txt", "x"),)}
    data.update(override)
    return BaseDescriptor(**data)


def fake_runner(stdout: str, rc: int = 0):
    def runner(root: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, rc, stdout, "")

    return runner


class FakeResponse:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


def test_canonical_bytes_are_sorted_and_compact():
    data = canonical_bytes({"b": 1, "а": "я", "a": [2]})
    assert data == '{"a":[2],"b":1,"а":"я"}'.encode()
    assert canonical_bytes({"a": 1, "b": 2}) == canonical_bytes({"b": 2, "a": 1})


@pytest.mark.parametrize("bad", ["", "A" * 40, "z" * 40, "a" * 39, 123, None])
def test_validate_sha_fail_closed(bad: Any):
    with pytest.raises(BaseError):
        validate_sha(bad)


def test_validate_digest_requires_64_hex():
    assert validate_digest("c" * 64) == "c" * 64
    with pytest.raises(BaseError):
        validate_digest("c" * 40)


def test_deletion_requires_safe_path_and_string_reason():
    assert Deletion("a/b.txt").as_dict() == {"path": "a/b.txt", "reason": ""}
    for bad in ("", "/abs", "a/../b", "a\\b", "c:/x"):
        with pytest.raises(BaseError):
            Deletion(bad)
    with pytest.raises(BaseError):
        Deletion("a", reason=1)  # type: ignore[arg-type]


def test_dependency_lock_digest_is_order_independent_and_validates_pins():
    one = DependencyLock((("b", "2"), ("a", "1")), ("req.txt",))
    two = DependencyLock((("a", "1"), ("b", "2")), ("req.txt",))
    assert one.digest == two.digest
    assert len(one.digest) == 64
    with pytest.raises(BaseError):
        DependencyLock((("", "1"),))
    with pytest.raises(BaseError):
        DependencyLock((("a", ""),))


def test_parse_dependency_files_sorted_and_deduplicated(tmp_path: Path):
    (tmp_path / "req.txt").write_text("# comment\nb==2\na==1\nb==2\n-r extra.txt\n", encoding="utf-8")
    (tmp_path / "extra.txt").write_text("c>=3\n", encoding="utf-8")
    lock = parse_dependency_files(tmp_path, ["req.txt", "extra.txt"])
    assert lock.pins == (("a", "1"), ("b", "2"))
    assert lock.sources == ("extra.txt", "req.txt")
    assert lock.digest == parse_dependency_files(tmp_path, ["extra.txt", "req.txt"]).digest


def test_parse_dependency_files_missing_file_is_fail_closed(tmp_path: Path):
    with pytest.raises(BaseError):
        parse_dependency_files(tmp_path, ["nope.txt"])


def test_verify_environment_reports_missing_and_mismatch():
    lock = DependencyLock((("a", "1"), ("b", "2")))
    assert verify_environment({"a": "1", "b": "2", "c": "9"}, lock) == ()
    assert verify_environment({"a": "1"}, lock) == ("missing:b",)
    assert verify_environment({"a": "7", "b": "2"}, lock) == ("mismatch:a",)


def test_clean_environment_issues_detects_leakage():
    assert clean_environment_issues({"VIRTUAL_ENV": "/venv", "PYTHONNOUSERSITE": "1"}) == ()
    issues = clean_environment_issues({"PYTHONPATH": ".:/opt/lib"})
    assert issues == ("no_virtualenv", "user_site_enabled", "unpinned_pythonpath")


def test_plan_install_is_deterministic_argv():
    lock = DependencyLock((("a", "1"), ("b", "2")))
    command = plan_install(lock, "/venv/bin/python", index_url="https://example.test/simple")
    assert command == (
        "/venv/bin/python", "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
        "--index-url", "https://example.test/simple", "a==1", "b==2",
    )
    assert command == plan_install(DependencyLock((("b", "2"), ("a", "1"))), "/venv/bin/python", index_url="https://example.test/simple")


def test_collect_files_deterministic_excludes_and_rejects_symlink(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "b.py").write_bytes(b"b")
    (tmp_path / "src" / "a.py").write_bytes(b"a")
    (tmp_path / "src" / "skip.pyc").write_bytes(b"x")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_bytes(b"x")
    assert collect_files(tmp_path, ["src"]) == ("src/a.py", "src/b.py")
    assert collect_files(tmp_path, ["."]) == ("src/a.py", "src/b.py")
    (tmp_path / "src" / "link.py").symlink_to("a.py")
    with pytest.raises(BaseError):
        collect_files(tmp_path, ["src"])


def test_collect_files_rejects_missing_source(tmp_path: Path):
    with pytest.raises(BaseError):
        collect_files(tmp_path, ["absent"])


def test_changes_from_git_groups_statuses(tmp_path: Path):
    runner = fake_runner("A\tnew.py\nM\tsrc/main.py\nD\told.py\nR100\tfrom.py\tto.py\n")
    changes = changes_from_git(tmp_path, A_SHA, runner)
    assert changes["added"] == ("new.py",)
    assert changes["modified"] == ("src/main.py",)
    assert changes["deleted"] == ("old.py",)
    assert changes["renamed"] == ("to.py",)
    assert changes["type_changed"] == ()


def test_changes_from_git_fail_closed(tmp_path: Path):
    with pytest.raises(BaseError):
        changes_from_git(tmp_path, A_SHA, fake_runner("", rc=128))
    with pytest.raises(BaseError):
        changes_from_git(tmp_path, A_SHA, fake_runner("X\tbad.py\n"))


def test_deletions_from_git_uses_diff_filter_result(tmp_path: Path):
    runner = fake_runner("A\tnew.py\nD\tgone/one.py\nD\tgone/two.py\n")
    deletions = deletions_from_git(tmp_path, A_SHA, runner)
    assert [item.path for item in deletions] == ["gone/one.py", "gone/two.py"]
    assert all(item.reason == "deleted_since_base" for item in deletions)


def test_descriptor_id_binds_sha_manifest_deletions_and_deps():
    base = descriptor()
    changed_sha = descriptor(base_sha=B_SHA)
    changed_file = descriptor(files=(entry("a.txt", 2),))
    changed_del = descriptor(deletions=(Deletion("other.txt"),))
    changed_dep = descriptor(dependencies=DependencyLock((("a", "1"),)))
    ids = {base.base_id, changed_sha.base_id, changed_file.base_id, changed_del.base_id, changed_dep.base_id}
    assert len(ids) == 5


def test_descriptor_roundtrip_and_order_invariance():
    base = BaseDescriptor(
        base_sha=A_SHA,
        files=(entry("b.txt"), entry("a.txt")),
        deletions=(Deletion("z.txt"), Deletion("y.txt")),
        dependencies=DependencyLock((("a", "1"),)),
    )
    reordered = BaseDescriptor(
        base_sha=A_SHA,
        files=(entry("a.txt"), entry("b.txt")),
        deletions=(Deletion("y.txt"), Deletion("z.txt")),
        dependencies=DependencyLock((("a", "1"),)),
    )
    assert base.base_id == reordered.base_id
    assert base.file_paths == ("a.txt", "b.txt")
    restored = BaseDescriptor.from_dict(base.to_dict())
    assert restored.to_dict() == base.to_dict()
    assert restored.base_id == base.base_id


def test_descriptor_rejects_bad_dicts_and_conflicts():
    base = descriptor()
    with pytest.raises(BaseError):
        BaseDescriptor.from_dict({**base.to_dict(), "base_id": "0" * 64})
    with pytest.raises(BaseError):
        BaseDescriptor.from_dict({**base.to_dict(), "manifest_sha256": "0" * 64})
    with pytest.raises(BaseError):
        BaseDescriptor.from_dict({**base.to_dict(), "deletions_sha256": "0" * 64})
    with pytest.raises(BaseError):
        BaseDescriptor.from_dict({})
    with pytest.raises(BaseError):
        descriptor(files=(entry("a.txt"),), deletions=(Deletion("a.txt"),))
    with pytest.raises(BaseError):
        descriptor(server_source="stale_cache")


def test_descriptor_is_fresh_only_for_live_source():
    assert descriptor(server_source=LIVE_SOURCE, server_base_sha=B_SHA).is_fresh is True
    assert descriptor(server_source=CACHED_SOURCE, server_base_sha=B_SHA).is_fresh is False
    assert descriptor().is_fresh is False


def test_build_base_includes_deletions_and_dependency_digest(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_bytes(b"x")
    (tmp_path / "requirements.txt").write_text("a==1\n", encoding="utf-8")
    base = build_base(
        tmp_path,
        A_SHA,
        include=("src",),
        deletions=(Deletion("removed.py", "old"),),
        dependency_files=("requirements.txt",),
    )
    assert base.file_paths == ("src/x.py",)
    assert [item.path for item in base.deletions] == ["removed.py"]
    assert base.dependencies is not None and base.dependencies.pins == (("a", "1"),)
    assert len(base.base_id) == 64


def test_build_base_uses_git_for_deletions_when_not_given(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_bytes(b"x")
    base = build_base(tmp_path, A_SHA, include=("src",), runner=fake_runner("D\told.py\n"))
    assert [item.path for item in base.deletions] == ["old.py"]


def test_cached_origin_base_never_fresh():
    live = descriptor(server_source=LIVE_SOURCE, server_base_sha=B_SHA)
    cached = cached_origin_base(live.to_dict())
    assert cached.server_source == CACHED_SOURCE
    assert cached.is_fresh is False
    assert cached.base_id == live.base_id


def test_fetch_server_base_from_live_opener():
    payload = descriptor(server_source=LIVE_SOURCE, server_base_sha=A_SHA).to_dict()
    seen: list[tuple[str, float]] = []

    def opener(url: str, timeout: float) -> FakeResponse:
        seen.append((url, timeout))
        return FakeResponse(payload)

    base = fetch_server_base("https://example.test/base.json", timeout=3.0, opener=opener)
    assert base.base_id == descriptor().base_id
    assert seen == [("https://example.test/base.json", 3.0)]


def test_fetch_server_base_retries_with_backoff_then_succeeds():
    payload = descriptor().to_dict()
    calls: list[int] = []
    sleeps: list[float] = []

    def opener(url: str, timeout: float) -> FakeResponse:
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.URLError("offline")
        return FakeResponse(payload)

    base = fetch_server_base("https://example.test/base.json", opener=opener, sleep=sleeps.append)
    assert base.base_id == descriptor().base_id
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]


def test_fetch_server_base_fails_closed_after_attempts():
    def opener(url: str, timeout: float) -> FakeResponse:
        raise TimeoutError("slow")

    with pytest.raises(BaseError):
        fetch_server_base("https://example.test/base.json", attempts=3, opener=opener, sleep=lambda _: None)


def test_fetch_server_base_rejects_invalid_payload_and_parameters():
    with pytest.raises(BaseError):
        fetch_server_base("https://example.test/base.json", opener=lambda u, t: FakeResponse({"bad": 1}), sleep=lambda _: None)
    with pytest.raises(BaseError):
        fetch_server_base("ftp://example.test/base.json")
    with pytest.raises(BaseError):
        fetch_server_base("https://example.test/base.json", attempts=0)


def test_compare_with_server_fresh_match_and_cached_mismatch():
    local = descriptor()
    live = descriptor(server_source=LIVE_SOURCE, server_base_sha=A_SHA)
    match = compare_with_server(local, live)
    assert (match.local_id, match.remote_id, match.fresh, match.matches, match.reasons) == (
        local.base_id, live.base_id, True, True, ()
    )
    cached = cached_origin_base(live.to_dict())
    comparison = compare_with_server(local, cached)
    assert comparison.fresh is False and comparison.matches is True
    assert comparison.reasons == ("cached_origin_not_fresh",)
    assert comparison.as_dict()["reasons"] == ["cached_origin_not_fresh"]


def test_compare_with_server_reports_each_mismatch():
    local = descriptor()
    remote = BaseDescriptor.from_dict(
        {**descriptor(base_sha=B_SHA, files=(entry("a.txt", 2),), deletions=(), dependencies=DependencyLock((("x", "1"),))).to_dict(), "server_source": LIVE_SOURCE, "server_base_sha": B_SHA}
    )
    comparison = compare_with_server(local, remote)
    assert comparison.fresh is True and comparison.matches is False
    assert comparison.reasons == ("base_sha_mismatch", "manifest_mismatch", "deletions_mismatch", "dependencies_mismatch")


def test_plan_worktree_is_deterministic_isolated_and_idempotent(tmp_path: Path):
    base = descriptor()
    first = plan_worktree(base, "agent-1", "task-1", tmp_path)
    second = plan_worktree(base, "agent-1", "task-1", tmp_path)
    assert first == second
    assert first.branch == f"autopilot/agent-1-task-1-{base.base_id[:12]}"
    assert first.directory == f"agent-1-task-1-{base.base_id[:12]}"
    assert len(first.commands) == 1
    assert first.commands[0] == ("git", "worktree", "add", "-b", first.branch, str(tmp_path / first.directory), A_SHA)
    assert plan_worktree(base, "agent-1", "task-1", tmp_path, exists=True).commands == ()
    assert first.as_dict()["branch"] == first.branch


@pytest.mark.parametrize("bad", ["../escape", "a/b", "", "x;y", "-bad"])
def test_plan_worktree_rejects_unsafe_identifiers(bad: str, tmp_path: Path):
    with pytest.raises(BaseError):
        plan_worktree(descriptor(), bad, "task", tmp_path)
    with pytest.raises(BaseError):
        plan_worktree(descriptor(), "agent", bad, tmp_path)


def test_assert_within_blocks_escape(tmp_path: Path):
    root = tmp_path / "agent"
    root.mkdir()
    assert assert_within("src/a.py", root) == root / "src" / "a.py"
    with pytest.raises(BaseError):
        assert_within("../other/a.py", root)
    with pytest.raises(BaseError):
        assert_within(tmp_path / "elsewhere", root)


def test_ownership_journal_claim_release_and_idempotency(tmp_path: Path):
    base = descriptor()
    journal = OwnershipJournal(tmp_path / "journal.jsonl")
    assert journal.owners() == {}
    assert journal.claim(base, "agent-1", "task-1", ["b.py", "a.py"], now=1.0) is True
    assert journal.claim(base, "agent-1", "task-1", ["a.py", "b.py"], now=2.0) is False
    assert journal.owners() == {"a.py": ("task-1", "agent-1"), "b.py": ("task-1", "agent-1")}
    assert journal.release(base, "agent-1", "task-1", ["a.py"], now=3.0) is True
    assert journal.release(base, "agent-1", "task-1", ["a.py"], now=4.0) is False
    assert journal.owners() == {"b.py": ("task-1", "agent-1")}
    lines = (tmp_path / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # one claim + one release; both repeats were idempotent no-ops
    assert all(json.loads(line)["format"] == OWNERSHIP_FORMAT for line in lines)


def test_ownership_journal_conflict_between_agents(tmp_path: Path):
    base = descriptor()
    journal = OwnershipJournal(tmp_path / "journal.jsonl")
    journal.claim(base, "agent-1", "task-1", ["shared.py"], now=1.0)
    with pytest.raises(OwnershipConflict):
        journal.claim(base, "agent-2", "task-2", ["shared.py"], now=2.0)
    with pytest.raises(OwnershipConflict):
        journal.claim(base, "agent-1", "task-2", ["shared.py"], now=3.0)
    assert journal.owners() == {"shared.py": ("task-1", "agent-1")}


def test_ownership_journal_releases_allow_reclaim_and_rejects_corruption(tmp_path: Path):
    base = descriptor()
    journal = OwnershipJournal(tmp_path / "journal.jsonl")
    journal.claim(base, "agent-1", "task-1", ["a.py"], now=1.0)
    journal.release(base, "agent-1", "task-1", ["a.py"], now=2.0)
    assert journal.claim(base, "agent-2", "task-2", ["a.py"], now=3.0) is True
    (tmp_path / "journal.jsonl").write_text("{broken\n", encoding="utf-8")
    with pytest.raises(BaseError):
        journal.owners()


def test_ownership_journal_validates_claims(tmp_path: Path):
    journal = OwnershipJournal(tmp_path / "journal.jsonl")
    with pytest.raises(BaseError):
        journal.claim(descriptor(), "agent-1", "task-1", [])
    with pytest.raises(BaseError):
        journal.claim(descriptor(), "agent-1", "task-1", ["a/../b"])
    with pytest.raises(BaseError):
        journal.claim(descriptor(), "bad agent", "task-1", ["a.py"])


def test_base_format_constant():
    assert BASE_FORMAT == "execution-base-v1"
    assert os.sep in ("/", "\\")
