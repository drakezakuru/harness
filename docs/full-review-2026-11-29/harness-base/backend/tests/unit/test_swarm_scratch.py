"""Positive scratch allocation, host/namespace contracts and stdlib CLI tests."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dontdo.guards import swarm_scratch as guard
from swarmdeck.services import swarm_scratch as service

REPO = Path(__file__).resolve().parents[3]
CLI = REPO / "deploy/swarm-scratch"


@pytest.fixture
def disk(monkeypatch):
    def mount(path, *, expected_device=None):
        device = path.stat().st_dev
        return guard.Mount(Path("/"), "ext4", (os.major(device), os.minor(device)), 1)

    monkeypatch.setattr(guard, "disk_mount", mount)


def test_fresh_private_operations_and_receipt(tmp_path, disk):
    first = service.allocate(tmp_path, operation="qa")
    second = service.allocate(tmp_path, operation="qa")
    assert first.root != second.root
    assert first.root.parent == tmp_path / "scratch"
    for path in (first.root, first.tmp, first.var_tmp, first.tests, first.cache):
        assert path.is_dir()
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
        assert (path.stat().st_uid, path.stat().st_gid) == (os.geteuid(), os.getegid())
    receipt = json.loads((first.root / ".swarm-scratch.json").read_text())
    assert receipt["operation"] == "qa"
    assert receipt["root"] == str(first.root)
    assert receipt["uid"] == first.uid
    assert receipt["gid"] == first.gid
    assert receipt["filesystem"] == "ext4"
    assert stat.S_IMODE((first.root / ".swarm-scratch.json").stat().st_mode) == 0o600


def test_explicit_allocation_parent_and_uid_gid(tmp_path, disk):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    parent = tmp_path / "runtime/scratch"
    result = service.allocate(workspace, root=parent, uid=os.geteuid(), gid=os.getegid())
    assert result.root.parent == parent
    assert not (workspace / "scratch").exists()


def test_host_and_namespace_environments_are_distinct(tmp_path, disk):
    scratch = service.allocate(tmp_path)
    existing = {"KEEP": "value", "TMPDIR": "/old", "XDG_CACHE_HOME": "/old-cache"}
    host = scratch.host_env(existing)
    namespace = scratch.namespace_env(existing)
    assert existing["TMPDIR"] == "/old"
    assert host["KEEP"] == namespace["KEEP"] == "value"
    assert {host[name] for name in ("TMPDIR", "TMP", "TEMP")} == {str(scratch.tmp)}
    assert host["XDG_CACHE_HOME"] == str(scratch.cache)
    assert host["PYTEST_DEBUG_TEMPROOT"] == str(scratch.tests)
    assert {namespace[name] for name in ("TMPDIR", "TMP", "TEMP")} == {"/tmp"}
    assert namespace["XDG_CACHE_HOME"] == "/tmp/.cache"
    assert namespace["PYTEST_DEBUG_TEMPROOT"] == "/var/tmp/tests"


def test_namespace_command_binds_all_leaves_and_keeps_host_pid_namespace(
    tmp_path, disk, monkeypatch
):
    monkeypatch.setattr(guard, "require_bwrap", lambda: "/usr/bin/bwrap")
    scratch = service.allocate(tmp_path)
    target = ["timeout", "30", "opencode", "argument; literal $not_shell"]
    pid = tmp_path / "target.pid"
    argv = scratch.namespace_argv(target, tmp_path, pid)
    assert argv[:5] == ["/usr/bin/bwrap", "--die-with-parent", "--bind", "/", "/"]
    assert "--unshare-pid" not in argv
    for source, destination in scratch.namespace_binds:
        assert any(
            argv[index : index + 3] == ["--bind", str(source), str(destination)]
            for index in range(len(argv))
        )
    payload = json.loads(argv[-1])
    assert payload["command"] == target
    assert payload["pid_file"] == str(pid)
    assert payload["mounts"]["/tmp"] == [scratch.tmp.stat().st_dev, scratch.tmp.stat().st_ino]
    assert scratch.bind_properties() == [
        f"BindPaths={source}:{destination}" for source, destination in scratch.namespace_binds
    ]
    assert not pid.exists()


def test_detached_namespace_omits_parent_death_signal(tmp_path, disk, monkeypatch):
    monkeypatch.setattr(guard, "require_bwrap", lambda: "/usr/bin/bwrap")
    scratch = service.allocate(tmp_path)
    argv = scratch.namespace_argv(["sleep", "1"], tmp_path, die_with_parent=False)
    assert "--die-with-parent" not in argv
    assert argv[:4] == ["/usr/bin/bwrap", "--bind", "/", "/"]


@pytest.mark.parametrize("detached", [False, True])
def test_cli_forwards_detached_flag(tmp_path, disk, monkeypatch, detached):
    monkeypatch.setattr(guard, "require_bwrap", lambda: "/usr/bin/bwrap")
    recorded = []
    class Executed(BaseException):
        pass
    def execute(file, argv, env):
        recorded.extend(argv)
        raise Executed
    monkeypatch.setattr(os, "execvpe", execute)
    arguments = ["run", "--workspace", str(tmp_path)]
    if detached:
        arguments.append("--detached")
    with pytest.raises(Executed):
        service.main([*arguments, "--", "sleep", "1"])
    assert ("--die-with-parent" in recorded) is not detached


def test_cli_terminate_forwards_pinned_identity(tmp_path, monkeypatch, capsys):
    from dontdo.guards import process_group
    recorded = {}
    def terminate(pid, **kwargs):
        recorded.update(launcher_pid=pid, **kwargs)
        return {"confirmed": True, "pending": []}
    monkeypatch.setattr(process_group, "terminate_owned", terminate)
    assert service.main(["terminate", "--launcher-pid", "100", "--target-pid", "101",
                         "--workspace", str(tmp_path), "--expected-start-ticks", "4321"]) == 0
    assert recorded == {"launcher_pid": 100, "target_pid": 101, "workspace": tmp_path,
                        "grace_seconds": 1.0, "expected_start_ticks": 4321}
    assert json.loads(capsys.readouterr().out)["confirmed"]


def test_concurrent_allocations_are_unique(tmp_path, disk):
    # Exercise first use too: no pre-existing scratch root or provenance marker.
    from threading import Barrier

    barrier = Barrier(8)

    def allocate_together(_):
        barrier.wait(timeout=10)
        return service.allocate(tmp_path)

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(allocate_together, range(8)))
    assert len({item.root for item in results}) == 8


def test_local_git_exclusion_is_preserved_and_idempotent(tmp_path, disk):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    exclude = tmp_path / ".git/info/exclude"
    exclude.write_text("# owner's patterns\nexisting")
    service.allocate(tmp_path)
    service.allocate(tmp_path)
    assert exclude.read_text() == "# owner's patterns\nexisting\n/scratch/\n"
    assert (
        subprocess.check_output(
            ["git", "-C", str(tmp_path), "status", "--porcelain", "--untracked-files=all"],
            text=True,
        )
        == ""
    )


def test_workspace_for_nested_directory(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    panel = tmp_path / "panel/src"
    panel.mkdir(parents=True)
    assert service.workspace_for(panel) == tmp_path


def test_worktree_local_git_exclusion(tmp_path):
    repo, worktree = tmp_path / "repo", tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Scratch Test",
            "-c",
            "user.email=scratch@invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "test",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(worktree)], check=True
    )
    assert service.exclude_from_git(worktree)
    assert "/scratch/" in (repo / ".git/info/exclude").read_text().splitlines()


def test_copy_base_omits_managed_scratch_and_preserves_hidden_files(tmp_path, disk):
    source = tmp_path / "source"
    source.mkdir()
    (source / ".owner").write_text("preserved")
    (source / "product").mkdir()
    (source / "product/file").write_text("source")
    service.allocate(source)
    destination = tmp_path / "clone"
    assert service.main(["copy-base", "--source", str(source), "--destination", str(destination)]) == 0
    assert not (destination / "scratch").exists()
    assert (destination / ".owner").read_text() == "preserved"
    assert (destination / "product/file").read_text() == "source"
    assert service.allocate(destination).root.parent == destination / "scratch"


def test_copy_base_preserves_unmanaged_owner_scratch(tmp_path, disk):
    source = tmp_path / "source"
    (source / "scratch").mkdir(parents=True)
    (source / "scratch/owner").write_text("original")
    destination = tmp_path / "clone"
    service.copy_base(source, destination)
    assert (destination / "scratch/owner").read_text() == "original"


def test_cli_help_uses_only_stdlib():
    result = subprocess.run(
        [sys.executable, "-S", str(CLI), "--help"], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "prepare" in result.stdout and "run" in result.stdout


def test_cli_prepare_json(tmp_path, disk, capsys):
    assert service.main(["prepare", "--workspace", str(tmp_path), "--operation", "pytest"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["root"].startswith(str(tmp_path / "scratch/pytest-"))
    assert data["namespace_env"]["TMPDIR"] == "/tmp"
    assert len(data["bind_properties"]) == 4


def test_namespace_helper_exec_retains_receipt_pid(tmp_path):
    # Run the helper without bwrap using real existing mounts as its expected evidence.
    receipt, result = tmp_path / "pid", tmp_path / "result.json"
    target = [
        sys.executable,
        "-I",
        "-c",
        "import json,os,sys;open(sys.argv[1],'w').write(json.dumps({'pid':os.getpid(),'pgid':os.getpgrp()}))",
        str(result),
    ]
    payload = {
        "command": target,
        "pid_file": str(receipt),
        "mounts": {
            name: [os.stat(name).st_dev, os.stat(name).st_ino] for name in ("/tmp", "/var/tmp")
        },
    }
    process = subprocess.Popen(
        [sys.executable, "-I", "-c", service._NAMESPACE_EXEC, json.dumps(payload)]
    )
    assert process.wait(timeout=10) == 0
    data = json.loads(result.read_text())
    assert data["pid"] == process.pid == int(receipt.read_text())
    assert data["pgid"] == os.getpgrp()


def test_development_template_pins_stdlib_bundle(tmp_path, disk):
    specification = importlib.util.spec_from_file_location(
        "scratch_template", REPO / "deploy/dev-swarm/scratch_template.py"
    )
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    scratch, properties = module.unit_scratch(
        tmp_path, operation="builder", uid=os.geteuid(), gid=os.getegid()
    )
    assert "Environment=TMPDIR=/tmp" in properties
    assert scratch.namespace_tests == Path("/var/tmp/tests")
    destination = tmp_path / "pins"
    destination.mkdir(mode=0o700)
    bundle, digest = module.pin_runtime(destination)
    manifest = json.loads((bundle / "runtime.json").read_text())
    assert bundle.name == digest == manifest["source_sha256"]
    assert (bundle / "dontdo/guards/paths.py").is_file()
    for name in ("auto_replan.py", "replan_template.py", "environment.py", "environment_template.py", "panel_capabilities.py"):
        assert (bundle / name).read_bytes() == (REPO / "deploy/dev-swarm" / name).read_bytes()
        assert name in manifest["files"]
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys;sys.path.insert(0,sys.argv[1]);from swarmdeck.services.swarm_scratch import allocate;print(allocate.__name__)",
            str(bundle),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "allocate"
    # Restore owner write permission for pytest's temp tree cleanup.
    for path in (bundle, *(p for p in bundle.rglob("*") if p.is_dir())):
        path.chmod(0o700)
