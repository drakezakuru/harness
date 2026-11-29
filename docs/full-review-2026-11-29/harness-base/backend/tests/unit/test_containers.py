import uuid

import pytest

from dontdo.guards.base import GuardViolation
from swarmdeck.runtime.containers import SandboxMount, SandboxSpec, docker_run_argv
from swarmdeck.testing.containers import FakeContainerRuntime


def spec(tmp_path, **overrides):
    root = tmp_path / "workroot"
    root.mkdir(exist_ok=True)
    work = root / str(uuid.uuid4())
    work.mkdir()
    values = {
        "image_digest": "registry.example/coder@sha256:" + "a" * 64,
        "name": "swarmdeck-run",
        "network": "none",
        "internal_networks": ("sandbox-egress",),
        "user": "1000:1000",
        "memory_bytes": 512 * 1024 * 1024,
        "cpu_millicores": 1500,
        "pids_limit": 96,
        "tmpfs_bytes": 64 * 1024 * 1024,
        "workroot": root,
        "mounts": (SandboxMount("bind", work, "/work"),),
        "env": {"PATH": "/usr/local/bin:/usr/bin:/bin", "SWARMDECK_RUN_TOKEN": "t" * 43},
        "labels": {
            "swarmdeck.run_id": str(uuid.uuid4()),
            "swarmdeck.task_id": str(uuid.uuid4()),
            "swarmdeck.lease": str(uuid.uuid4()),
        },
        "argv": ("python", "-m", "swarmdeck.sandbox.entry"),
    }
    values.update(overrides)
    return SandboxSpec(**values)


def test_docker_run_argv_contains_only_guarded_isolation_flags(tmp_path):
    command = docker_run_argv(spec(tmp_path))

    assert command[:2] == ["run", "-d"]
    assert "--privileged" not in command
    assert "--network" in command and command[command.index("--network") + 1] == "none"
    assert command[command.index("--memory") + 1] == command[command.index("--memory-swap") + 1]
    assert command[command.index("--cpus") + 1] == "1.5"
    assert command[command.index("--read-only") : command.index("--read-only") + 1] == ["--read-only"]
    assert command.count("-e") == 2
    assert command.count("SWARMDECK_RUN_TOKEN=" + "t" * 43) == 1


def test_builder_rechecks_guard_for_every_input(tmp_path):
    unsafe = spec(tmp_path, read_only_rootfs=False)
    with pytest.raises(GuardViolation):
        docker_run_argv(unsafe)


@pytest.mark.asyncio
async def test_fake_runtime_records_spec_argv_and_label_inventory(tmp_path):
    runtime = FakeContainerRuntime()
    sandbox = spec(tmp_path)
    ref = await runtime.start(sandbox)

    assert runtime.specs[ref] == sandbox
    assert runtime.argv[ref] == docker_run_argv(sandbox)
    found = await runtime.list_by_label("swarmdeck.run_id")
    assert [(item.physical_ref, item.run_id) for item in found] == [(ref, sandbox.labels["swarmdeck.run_id"])]
