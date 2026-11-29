import asyncio
import uuid

import pytest

from swarmdeck.hostctl.policy import validate_sandbox_runtime
from swarmdeck.hostctl.sandbox_service import HostctlDockerCli, SandboxPolicy
from swarmdeck.runtime.containers import DockerCli, SandboxMount, SandboxSpec


def sandbox_spec(tmp_path):
    root = tmp_path / "workroot"
    work = root / str(uuid.uuid4())
    work.mkdir(parents=True)
    return SandboxSpec(
        image_digest="registry.example/coder@sha256:" + "a" * 64,
        name="swarmdeck-run",
        network="none",
        internal_networks=("sandbox-egress",),
        user="1000:1000",
        memory_bytes=512 * 1024 * 1024,
        cpu_millicores=1500,
        pids_limit=96,
        tmpfs_bytes=64 * 1024 * 1024,
        workroot=root,
        mounts=(SandboxMount("bind", work, "/work"),),
        env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
        labels={
            "swarmdeck.run_id": str(uuid.uuid4()),
            "swarmdeck.task_id": str(uuid.uuid4()),
            "swarmdeck.lease": str(uuid.uuid4()),
        },
        argv=("python", "-V"),
    )


@pytest.mark.parametrize("runtime", ["", "runsc"])
def test_hostctl_runtime_is_only_added_to_sandbox_run(tmp_path, monkeypatch, runtime):
    client = HostctlDockerCli(runtime)
    calls = []

    async def capture(_self, *args, **kwargs):
        calls.append(args)
        return 0, b"a" * 64, b""

    monkeypatch.setattr(DockerCli, "_call", capture)
    assert asyncio.run(client.start(sandbox_spec(tmp_path))) == "a" * 64

    args = calls[0]
    assert args[0] == "run"
    if runtime:
        assert args[1:3] == ("--runtime", "runsc")
    else:
        assert "--runtime" not in args
    assert args.count("--runtime") == (1 if runtime else 0)


@pytest.mark.parametrize("value", ["runc", "unknown", "runsc --debug", " runsc", "runsc "])
def test_hostctl_rejects_non_allowlisted_runtime(value, tmp_path):
    with pytest.raises(ValueError):
        validate_sandbox_runtime(value)
    with pytest.raises(ValueError):
        SandboxPolicy(frozenset(), tmp_path, sandbox_runtime=value)


def test_main_does_not_require_the_runtime_variable():
    import inspect

    from swarmdeck.hostctl import __main__ as entry

    source = inspect.getsource(entry.serve_sandboxes)
    assert '_env("SWARMDECK_HOSTCTL_SANDBOX_RUNTIME")' not in source
    assert 'os.environ.get("SWARMDECK_HOSTCTL_SANDBOX_RUNTIME"' in source
