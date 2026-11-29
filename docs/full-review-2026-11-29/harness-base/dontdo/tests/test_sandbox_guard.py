import uuid

import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.sandbox import validate_sandbox_spec


def valid_spec(tmp_path, **changes):
    root = tmp_path / "workroot"
    root.mkdir(exist_ok=True)
    work = root / str(uuid.uuid4())
    work.mkdir()
    spec = {
        "image_digest": "registry.example/coder@sha256:" + "a" * 64,
        "name": "swarmdeck-test",
        "network": "none",
        "internal_networks": ("sandbox-egress",),
        "privileged": False,
        "cap_drop": ("ALL",),
        "cap_add": (),
        "read_only_rootfs": True,
        "security_opts": ("no-new-privileges",),
        "user": "1000:1000",
        "memory_bytes": 256 * 1024 * 1024,
        "cpu_millicores": 1000,
        "pids_limit": 128,
        "tmpfs_bytes": 64 * 1024 * 1024,
        "tmpfs_target": "/tmp",
        "workroot": root,
        "mounts": ({"kind": "bind", "source": work, "target": "/work", "read_only": False},),
        "env": {"PATH": "/usr/local/bin:/usr/bin:/bin", "SWARMDECK_RUN_TOKEN": "t" * 43},
        "labels": {
            "swarmdeck.run_id": str(uuid.uuid4()),
            "swarmdeck.task_id": str(uuid.uuid4()),
            "swarmdeck.lease": str(uuid.uuid4()),
        },
        "argv": ("python", "-m", "swarmdeck.sandbox.entry"),
    }
    spec.update(changes)
    return spec


def test_valid_spec_is_accepted(tmp_path):
    validate_sandbox_spec(valid_spec(tmp_path))


@pytest.mark.parametrize(
    "change",
    [
        {"image_digest": "latest"},
        {"image_digest": "--privileged@sha256:" + "a" * 64},
        {"image_digest": "registry.example/sk-proj-" + "a" * 24 + "@sha256:" + "a" * 64},
        {"privileged": True},
        {"network": "host"},
        {"network": "container:other"},
        {"network": "arbitrary"},
        {"network": ["none"]},
        {"network": "sk-proj-" + "a" * 24, "internal_networks": ("sk-proj-" + "a" * 24,)},
        {"network_mode": "host"},
        {"pid": "host"},
        {"ipc": "host"},
        {"uts": "host"},
        {"pid_mode": "host"},
        {"ipc_mode": "host"},
        {"uts_mode": "host"},
        {"devices": ("/dev/kvm",)},
        {"device": "/dev/kvm"},
        {"cap_add": ("SYS_ADMIN",)},
        {"security_opts": ("seccomp=unconfined",)},
        {"security_opt": "seccomp=unconfined"},
        {"memory_swap": "unlimited"},
        {"cap_drop": ()},
        {"cap_drop": None},
        {"devices": None},
        {"unknown_mount_option": True},
        {"read_only_rootfs": False},
        {"user": "0:0"},
        {"memory_bytes": 0},
        {"cpu_millicores": 0},
        {"pids_limit": 0},
        {"tmpfs_bytes": 0},
        {"tmpfs_target": "/var/tmp"},
        {"mounts": ({"kind": "bind", "source": "/", "target": "/work"},)},
        {"mounts": ({"kind": "bind", "source": "/var/run/docker.sock", "target": "/work"},)},
        {"env": {"AWS_SECRET_ACCESS_KEY": "x"}},
        {"env": {"SWARMDECK_GATEWAY_URL": "sk-proj-" + "x" * 24}},
        {"labels": {"swarmdeck.run_id": "x"}},
        {"argv": ("python", "sk-proj-" + "x" * 24)},
    ],
)
def test_rejects_unsafe_fields(tmp_path, change):
    with pytest.raises(GuardViolation):
        validate_sandbox_spec(valid_spec(tmp_path, **change))


def test_rejects_symlinked_task_directory(tmp_path):
    spec = valid_spec(tmp_path)
    mount = dict(spec["mounts"][0])
    outside = tmp_path / "outside"
    outside.mkdir()
    link = spec["workroot"] / "linked"
    link.symlink_to(outside, target_is_directory=True)
    mount["source"] = link
    spec["mounts"] = (mount,)
    with pytest.raises(GuardViolation):
        validate_sandbox_spec(spec)


def test_rejects_mount_outside_workroot(tmp_path):
    spec = valid_spec(tmp_path)
    mount = dict(spec["mounts"][0])
    mount["source"] = tmp_path
    spec["mounts"] = (mount,)
    with pytest.raises(GuardViolation):
        validate_sandbox_spec(spec)
