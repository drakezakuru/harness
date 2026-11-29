"""Совмещённые проверки RS-RECEIPTS + RS-MERGE-QUEUE.

Синтетические репозитории в tmp_path; LIVE и main не трогаются. Оба набора
тестов сохранены при разрешении конфликта слияния.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import integration_policy as ip  # noqa: E402
from integration_policy import (  # noqa: E402
    MergeGroupConflict,
    MergeQueue,
    MergeResult,
    git,
    github_merge_group,
    preflight,
    resolve,
    status_clean,
)

# === RS-RECEIPTS tests ===

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]


def fixture_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    for dirname in ip.LEGACY_DIRS:
        target = repo / dirname / "H-TEST" / "checkpoint.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"step": 1}\n', encoding="utf-8")
    return repo


def test_gitignore_covers_both_legacy_dirs():
    lines = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/.distgate-artifacts/" in lines
    assert "/.distgate-verify/" in lines


def test_git_tracks_no_distgate_files():
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=REPO_ROOT, check=True, capture_output=True, text=True
    ).stdout.splitlines()
    assert sum("distgate" in line for line in tracked) == 0


def test_gate_writes_receipt_outside_repo_and_fills_result_and_state(tmp_path):
    repo = fixture_repo(tmp_path)
    root = tmp_path / "receipts"
    state = tmp_path / "state" / "result.json"
    state.parent.mkdir(parents=True)
    before = {str(p.relative_to(repo)) for p in ip._legacy_paths(repo)}
    result: dict = {"package": "H-TEST"}
    ref = ip.gate(
        root,
        repo,
        "H-TEST",
        "abc123def456",
        {"checkpoint.json": b'{"step": 2}\n', "nested/result.txt": "done"},
        result=result,
        state_path=state,
    )
    assert result["receipt_path"] == str(root / "H-TEST" / "abc123def456")
    assert result["sha"] == "abc123def456"
    assert ref == {k: result[k] for k in ("receipt_path", "receipt_manifest", "package", "sha")}
    assert {str(p.relative_to(repo)) for p in ip._legacy_paths(repo)} == before
    manifest = ip.read_receipt(root, "H-TEST", "abc123def456")
    assert manifest["path"] == result["receipt_path"]
    assert manifest["file_count"] == 2
    assert (root / "H-TEST" / "abc123def456" / "nested" / "result.txt").read_bytes() == b"done"
    assert json.loads(state.read_text(encoding="utf-8"))["receipts"]["H-TEST"]["sha"] == "abc123def456"


def test_manifest_hash_verification_detects_tampering(tmp_path):
    root = tmp_path / "r"
    ip.write_receipt(root, "H-TEST", "sha001", {"a.bin": b"payload"})
    ip.read_receipt(root, "H-TEST", "sha001")
    (root / "H-TEST" / "sha001" / "a.bin").write_bytes(b"tampered")
    with pytest.raises(ip.ReceiptError, match="mismatch"):
        ip.read_receipt(root, "H-TEST", "sha001")


def test_retention_archives_old_receipts_with_hashes(tmp_path):
    root = tmp_path / "r"
    now = 1_800_000_000.0
    ip.write_receipt(root, "H-OLD", "deadbeef", {"old.bin": b"old"}, now=now - 31 * 86400)
    ip.write_receipt(root, "H-FRESH", "feedface", {"fresh.bin": b"new"}, now=now)
    moved = ip.archive_old_receipts(root, now=now)
    assert [m["from"] for m in moved] == [str(root / "H-OLD" / "deadbeef")]
    assert not (root / "H-OLD" / "deadbeef").exists()
    assert (root / "H-FRESH" / "feedface" / "manifest.json").is_file()
    archived = root / ".archive" / "2027-01" / "H-OLD" / "deadbeef"
    meta = json.loads((archived / ip.ARCHIVE_MANIFEST).read_text(encoding="utf-8"))
    assert meta["files"]["old.bin"]["sha256"] == ip.sha256_bytes(b"old")
    assert ip.sha256_file(archived / "old.bin") == meta["files"]["old.bin"]["sha256"]


def test_legacy_artifacts_are_archived_with_hashes_without_touching_source(tmp_path):
    repo = fixture_repo(tmp_path)
    link = repo / ".distgate-verify" / "H-TEST" / "linked"
    link.symlink_to("checkpoint.json")
    archive = ip.archive_repo_artifacts(tmp_path / "r", repo)
    manifest = json.loads(Path(archive["manifest_path"]).read_text(encoding="utf-8"))
    assert archive["file_count"] == 3
    assert set(manifest["files"]) == {
        ".distgate-artifacts/H-TEST/checkpoint.json",
        ".distgate-verify/H-TEST/checkpoint.json",
        ".distgate-verify/H-TEST/linked",
    }
    for rel, meta in manifest["files"].items():
        assert (repo / rel).is_file() or (repo / rel).is_symlink()
        if meta["kind"] == "symlink":
            assert meta["sha256"] == ip.sha256_bytes(meta["symlink_target"].encode())
            assert Path(meta["archived_path"]).is_symlink()
            assert os.readlink(meta["archived_path"]) == os.readlink(repo / rel)
        else:
            assert meta["sha256"] == ip.sha256_file(Path(meta["archived_path"]))
            assert meta["sha256"] == ip.sha256_file(repo / rel)


def test_two_simultaneous_gates_do_not_conflict(tmp_path):
    repo = fixture_repo(tmp_path)
    root = tmp_path / "r"
    barrier = threading.Barrier(2)

    def run(marker: bytes) -> dict:
        barrier.wait()
        return ip.gate(root, repo, "H-PARALLEL", "cafebabe", {"state.bin": marker})

    with ThreadPoolExecutor(max_workers=2) as pool:
        refs = list(pool.map(run, [b"first", b"second"]))
    assert refs[0] == refs[1]
    manifest = ip.read_receipt(root, "H-PARALLEL", "cafebabe")
    written = (root / "H-PARALLEL" / "cafebabe" / "state.bin").read_bytes()
    assert written in (b"first", b"second")
    assert manifest["files"]["state.bin"]["sha256"] == ip.sha256_bytes(written)
    assert set(p.relative_to(repo).as_posix() for p in ip._legacy_paths(repo)) == {
        ".distgate-artifacts/H-TEST/checkpoint.json",
        ".distgate-verify/H-TEST/checkpoint.json",
    }


def test_parallel_gates_with_different_sha_get_separate_dirs(tmp_path):
    repo = fixture_repo(tmp_path)
    root = tmp_path / "r"
    with ThreadPoolExecutor(max_workers=2) as pool:
        refs = list(pool.map(lambda s: ip.gate(root, repo, "H-PARALLEL", s, {"x": s.encode()}), ["shaA", "shaB"]))
    assert [r["sha"] for r in refs] == ["shaA", "shaB"]
    assert (root / "H-PARALLEL" / "shaA" / "x").read_bytes() == b"shaA"
    assert (root / "H-PARALLEL" / "shaB" / "x").read_bytes() == b"shaB"


def test_unsafe_package_or_sha_is_rejected(tmp_path):
    with pytest.raises(ip.ReceiptError):
        ip.receipt_path(tmp_path, "../evil", "sha")
    with pytest.raises(ip.ReceiptError):
        ip.receipt_path(tmp_path, "GOOD", "../../evil")


def test_real_gate_leaves_worktree_status_unchanged(tmp_path):
    def status():
        return subprocess.run(
            ["git", "status", "--porcelain"], cwd=REPO_ROOT, check=True, capture_output=True, text=True
        ).stdout
    before = status()
    ip.gate(tmp_path / "receipts", REPO_ROOT, "H-LIVE-CHECK", "live01", {"proof.bin": b"ok"})
    assert status() == before
    assert not (REPO_ROOT / ".distgate-artifacts").exists()
    assert not (REPO_ROOT / ".distgate-verify").exists()


def test_controller_patch_applies_and_routes_gate_to_receipts(tmp_path):
    before_source = '''"""Controller gate integration (fragment)."""
import os

REPO_ROOT = "/srv/harness-work/harness-base"


def run_gate(package, sha, artifacts, result):
    out = os.path.join(REPO_ROOT, ".distgate-artifacts", sha)
    os.makedirs(out, exist_ok=True)
    for name, data in artifacts.items():
        with open(os.path.join(out, name), "wb") as fh:
            fh.write(data)
    result["artifacts_path"] = out
    return result


def read_gate(package, sha):
    return os.path.join(REPO_ROOT, ".distgate-verify", sha)
'''
    patch = HERE / "controller.patch"
    target = tmp_path / "harness_autopilot" / "controller.py"
    target.parent.mkdir(parents=True)
    target.write_text(before_source, encoding="utf-8")
    subprocess.run(["git", "apply", "--check", str(patch)], cwd=tmp_path, check=True)
    subprocess.run(["git", "apply", str(patch)], cwd=tmp_path, check=True)
    after = target.read_text(encoding="utf-8")
    assert "from integration_policy import RECEIPTS_ROOT, gate, read_receipt" in after
    assert "ref = gate(" in after and "read_receipt(RECEIPTS_ROOT, package, sha)" in after
    assert ".distgate-artifacts" not in after and ".distgate-verify" not in after

# === RS-MERGE-QUEUE tests ===

PY = sys.executable
POLICY = Path(__file__).resolve().parent / "integration_policy.py"


def run(repo: Path, *args: str) -> str:
    cp = subprocess.run(
        ["git", "-C", str(repo), *args], text=True, capture_output=True, check=True
    )
    return cp.stdout.strip()


def make_repo(path: Path, kind: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    run(path, "init", "-q", "-b", "master")
    run(path, "config", "user.email", "mq@example.test")
    run(path, "config", "user.name", "mq-test")
    if kind == "clean":
        (path / "base.txt").write_text("base\n", encoding="utf-8")
        run(path, "add", ".")
        run(path, "commit", "-qm", "base")
        run(path, "checkout", "-qb", "autopilot/TEST")
        (path / "feature.txt").write_text("feature\n", encoding="utf-8")
        run(path, "add", ".")
        run(path, "commit", "-qm", "feature")
    elif kind == "conflict":
        (path / "shared.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
        run(path, "add", ".")
        run(path, "commit", "-qm", "base")
        run(path, "checkout", "-qb", "autopilot/TEST")
        (path / "shared.txt").write_text("one\nBRANCH\nthree\n", encoding="utf-8")
        run(path, "commit", "-qam", "branch")
        run(path, "checkout", "-q", "master")
        (path / "shared.txt").write_text("one\nMASTER\nthree\n", encoding="utf-8")
        run(path, "commit", "-qam", "master")
    elif kind == "rename":
        (path / "old.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        run(path, "add", ".")
        run(path, "commit", "-qm", "base")
        run(path, "checkout", "-qb", "autopilot/TEST")
        (path / "old.txt").write_text("alpha\nEDIT\ngamma\n", encoding="utf-8")
        run(path, "commit", "-qam", "edit")
        run(path, "checkout", "-q", "master")
        run(path, "mv", "old.txt", "new.txt")
        run(path, "commit", "-qm", "rename")
    elif kind == "rename-rename":
        (path / "old.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        run(path, "add", ".")
        run(path, "commit", "-qm", "base")
        run(path, "checkout", "-qb", "autopilot/A")
        run(path, "mv", "old.txt", "a.txt")
        run(path, "commit", "-qm", "rename-a")
        run(path, "checkout", "-q", "master")
        run(path, "checkout", "-qb", "autopilot/B")
        run(path, "mv", "old.txt", "b.txt")
        run(path, "commit", "-qm", "rename-b")
        run(path, "checkout", "-q", "master")
    else:
        raise ValueError(kind)
    return path


@pytest.mark.parametrize(
    "kind,code,files",
    [("clean", 0, ()), ("conflict", 1, ("shared.txt",)), ("rename", 0, ())],
)
def test_three_synthetic_repos(tmp_path: Path, kind: str, code: int, files: tuple[str, ...]):
    repo = make_repo(tmp_path / kind, kind)
    before = resolve(repo, "HEAD")
    result = preflight(repo, "master", "autopilot/TEST")
    assert (result.code, result.files) == (code, files)
    assert resolve(repo, "HEAD") == before
    assert status_clean(repo)
    assert int(bool(result)) == (1 if code == 0 else 0)


def test_literal_merge_tree_command_and_cli(tmp_path: Path):
    repo = make_repo(tmp_path / "clean", "clean")
    cp = subprocess.run(
        ["git", "-C", str(repo), "merge-tree", "--write-tree", "master", "autopilot/TEST"],
        text=True,
        capture_output=True,
    )
    assert cp.returncode == 0, cp.stderr
    assert len(cp.stdout.strip().splitlines()) == 1
    cli = subprocess.run(
        [PY, str(POLICY), "preflight", str(repo), "master", "autopilot/TEST"],
        text=True,
        capture_output=True,
    )
    assert cli.returncode == 0, cli.stderr
    assert json.loads(cli.stdout)["code"] == 0
    assert status_clean(repo)


def test_conflict_cli_returns_one_and_files(tmp_path: Path):
    repo = make_repo(tmp_path / "conflict", "conflict")
    cli = subprocess.run(
        [PY, str(POLICY), "preflight", str(repo), "master", "autopilot/TEST"],
        text=True,
        capture_output=True,
    )
    assert cli.returncode == 1
    assert json.loads(cli.stdout)["files"] == ["shared.txt"]
    assert status_clean(repo)


def test_rename_reports_exact_conflict_paths(tmp_path: Path):
    repo = make_repo(tmp_path / "rr", "rename-rename")
    result = preflight(repo, "autopilot/A", "autopilot/B")
    assert result.code == 1
    assert set(result.files) == {"old.txt", "a.txt", "b.txt"}
    assert status_clean(repo)


def test_serial_queue_second_waits(tmp_path: Path):
    repo = make_repo(tmp_path / "clean", "clean")
    run(repo, "checkout", "-q", "master")
    for branch in ("autopilot/A", "autopilot/B"):
        run(repo, "checkout", "-qb", branch)
        (repo / f"{branch.rsplit('/', 1)[1]}.txt").write_text(branch, encoding="utf-8")
        run(repo, "add", ".")
        run(repo, "commit", "-qm", branch)
    run(repo, "checkout", "-q", "master")
    queue = MergeQueue(repo)
    queue.enqueue("autopilot/A")
    queue.enqueue("autopilot/B")
    observed: list[tuple[str, str | None]] = []
    started = threading.Event()
    release = threading.Event()
    guard = threading.Lock()

    def merger(branch: str, base: str) -> str:
        with guard:
            observed.append((branch, queue.active))
        if branch == "autopilot/A":
            started.set()
            assert release.wait(2), "B never released A"
        return base

    queue._merger = merger
    first = threading.Thread(target=queue.run_one)
    first.start()
    assert started.wait(2)
    second = threading.Thread(target=queue.run_one)
    second.start()
    time.sleep(0.05)
    assert queue.active == "autopilot/A"
    assert len(observed) == 1
    release.set()
    first.join(timeout=2)
    second.join(timeout=2)
    assert not first.is_alive() and not second.is_alive()
    assert observed == [("autopilot/A", "autopilot/A"), ("autopilot/B", "autopilot/B")]
    assert queue.active is None


def test_stale_branch_is_revalidated_on_new_base(tmp_path: Path):
    repo = make_repo(tmp_path / "stale", "clean")
    run(repo, "checkout", "-q", "master")
    queue = MergeQueue(repo)
    queue.enqueue("autopilot/TEST")
    run(repo, "checkout", "-qb", "autopilot/RIVAL")
    (repo / "feature.txt").write_text("rival\n", encoding="utf-8")
    run(repo, "add", ".")
    run(repo, "commit", "-qm", "rival")
    run(repo, "checkout", "-q", "master")
    queue.enqueue("autopilot/RIVAL")

    first = queue.run_one()
    assert isinstance(first, MergeResult) and first.branch == "autopilot/TEST"
    assert queue.pending == ()
    assert any(r.branch == "autopilot/TEST" for r in queue.results.values())
    assert not any(r.branch == "autopilot/RIVAL" for r in queue.results.values())
    jobs = [job for job in queue.repairs.values() if job.branch == "autopilot/RIVAL"]
    assert len(jobs) == 1
    assert jobs[0].files == ("feature.txt",)
    assert jobs[0].base == queue.base()
    assert "base moved" in jobs[0].reason


def test_no_duplicate_merge_within_132ms(tmp_path: Path):
    repo = make_repo(tmp_path / "race", "clean")
    run(repo, "checkout", "-q", "master")
    times = iter([100.0, 100.132, 100.132, 100.132])
    calls: list[str] = []
    real_merge = MergeQueue._default_merge

    def counted(self: MergeQueue, branch: str, base: str) -> str:
        calls.append(branch)
        return real_merge(self, branch, base)

    queue = MergeQueue(repo, dedupe_window=0.2, clock=lambda: next(times))
    queue._merger = counted.__get__(queue, MergeQueue)
    queue.enqueue("autopilot/TEST")
    queue.enqueue("autopilot/TEST")
    outcomes = queue.run()
    assert len(outcomes) == 2
    assert all(isinstance(o, MergeResult) for o in outcomes)
    assert outcomes[0].commit == outcomes[1].commit
    assert calls == ["autopilot/TEST"]
    assert int(run(repo, "rev-list", "--merges", "--count", "master")) == 1


def test_rearm_requires_branch_change(tmp_path: Path):
    repo = make_repo(tmp_path / "rearm", "clean")
    run(repo, "checkout", "-q", "master")
    queue = MergeQueue(repo)
    run(repo, "checkout", "-qb", "autopilot/RIVAL")
    (repo / "feature.txt").write_text("rival\n", encoding="utf-8")
    run(repo, "add", ".")
    run(repo, "commit", "-qm", "rival")
    run(repo, "checkout", "-q", "master")
    queue.enqueue("autopilot/RIVAL")
    queue.enqueue("autopilot/TEST")
    first = queue.run_one()
    assert isinstance(first, MergeResult)
    assert first.branch == "autopilot/RIVAL"
    assert not queue.rearm("autopilot/TEST")
    run(repo, "checkout", "-q", "autopilot/TEST")
    (repo / "feature.txt").unlink()
    (repo / "fixed.txt").write_text("fixed\n", encoding="utf-8")
    run(repo, "add", "-A")
    run(repo, "commit", "-qm", "fixed")
    run(repo, "checkout", "-q", "master")
    assert queue.rearm("autopilot/TEST")
    assert queue.repairs == {}
    outcome = queue.run_one()
    assert isinstance(outcome, MergeResult)
    assert outcome.branch == "autopilot/TEST"


def test_merge_group_checks_combined_result_and_rebuilds(tmp_path: Path):
    repo = make_repo(tmp_path / "group", "clean")
    run(repo, "checkout", "-q", "master")
    for name in ("A", "B"):
        run(repo, "checkout", "-qb", f"autopilot/{name}")
        (repo / f"{name}.txt").write_text(name, encoding="utf-8")
        run(repo, "add", ".")
        run(repo, "commit", "-qm", name)
    run(repo, "checkout", "-q", "master")
    base_before = resolve(repo, "master")
    moved = threading.Event()

    def check(clone: Path) -> bool:
        assert (clone / "A.txt").exists() and (clone / "B.txt").exists()
        if not moved.is_set():
            moved.set()
            run(repo, "checkout", "-q", "master")
            (repo / "late.txt").write_text("late", encoding="utf-8")
            run(repo, "add", ".")
            run(repo, "commit", "-qm", "late master commit")
        return True

    result = github_merge_group(
        repo, ["autopilot/A", "autopilot/B"], check=check, max_attempts=3
    )
    assert result.attempts == 2
    assert result.base == resolve(repo, "master")
    assert result.base != base_before
    assert result.group_ref.startswith("merge_group/")
    assert result.checks_passed
    assert git(repo, "show-ref", "--verify", result.group_ref, check=False).returncode != 0
    assert resolve(repo, "master") != base_before


def test_merge_group_conflict_reports_files(tmp_path: Path):
    repo = make_repo(tmp_path / "rr", "rename-rename")
    with pytest.raises(MergeGroupConflict) as exc:
        github_merge_group(repo, ["autopilot/A", "autopilot/B"], max_attempts=2)
    assert set(exc.value.files) == {"old.txt", "a.txt", "b.txt"}
