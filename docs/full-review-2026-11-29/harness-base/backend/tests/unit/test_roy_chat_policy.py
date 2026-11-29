"""Policy-only real-file/ASGI checks. No DB, providers or server mutations."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import (
    DenyAllAuthenticator,
    FixedContextAuthenticator,
    FixedOwnerAuthenticator,
)
from swarmdeck.services import roy_chat as policy
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

OWNER = str(uuid.UUID(int=7001))
OTHER = str(uuid.UUID(int=7002))
URL = "/api/v1/royal/chat/policy"


@pytest.fixture
def path(monkeypatch):
    monkeypatch.delenv(policy.POLICY_ENV, raising=False)
    # Exercise the production ancestry checks, never weaken them for /tmp.
    with tempfile.TemporaryDirectory(prefix=".roy-chat-policy-test-", dir=Path.home()) as private:
        yield Path(private) / "policy.json"


def command(mode="smart", revision="1"):
    return {"mode": mode, "expected_revision": revision, "command_id": str(uuid.uuid4())}


def write(path, body, actor=OWNER):
    return policy.write_policy(path=path, actor=actor, **body)


def expect_error(code, fn):
    with pytest.raises(SwarmError) as caught:
        fn()
    assert caught.value.code == code
    return caught.value


def test_default_and_legacy_file_adoption(path):
    first = policy.read_policy(path)
    assert first["revision"] == "1"
    assert first["configured_mode"] is None
    assert first["mode"] == first["effective_mode"] == "always"
    assert first["source"] == "default" and first["editable"]
    assert not path.exists()
    path.write_text(json.dumps({"mode": "never", "updated_at": "old"}))
    path.chmod(0o600)
    assert policy.read_policy(path)["revision"] == "1"
    result = write(path, command())
    assert result["configured_mode"] == result["mode"] == "smart"
    assert result["revision"] == "2"
    assert result["receipt"]["status"] == "completed"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(path.parent.glob(".roy-chat-*.tmp"))
    assert policy.read_mode(path) == "smart"


@pytest.mark.parametrize("env,effective", [("always", "always"), ("never", "never"), ("invalid", "always")])
def test_env_precedence_no_false_saved_confirmation(path, monkeypatch, env, effective):
    policy.write_mode("smart", path)
    before = path.read_bytes()
    monkeypatch.setenv(policy.POLICY_ENV, env)
    view = policy.read_policy(path)
    assert view["configured_mode"] == "smart"
    assert view["mode"] == view["effective_mode"] == policy.read_mode(path) == effective
    assert view["source"] == "env" and view["editable"] is False
    for body in ({"mode": effective}, command(effective, "2")):
        expect_error(ErrorCode.state_conflict, lambda body=body: write(path, body))
        assert path.read_bytes() == before


def test_same_command_after_lost_response_and_other_writes(path, monkeypatch):
    a = command("never")
    result = write(path, a)  # response is lost; only filesystem state survives
    b = command("smart", "2")
    write(path, b)
    loaded = policy.read_policy(path, command_id=a["command_id"], actor=OWNER)
    assert loaded["mode"] == "smart" and loaded["revision"] == "3"
    assert loaded["receipt"] == result["receipt"]
    assert loaded["receipt"]["revision"] == "2"
    before = path.read_bytes()
    replay = write(path, a)
    assert replay["replayed"] and replay["receipt"] == result["receipt"]
    assert replay["mode"] == "smart" and path.read_bytes() == before
    monkeypatch.setenv(policy.POLICY_ENV, "always")
    replay = write(path, a)
    assert replay["receipt"] == result["receipt"]
    assert replay["mode"] == "always" and not replay["editable"]


def test_exact_identity_and_actor_no_other_operation_confirmation(path):
    a = command()
    write(path, a)
    for body in ({**a, "mode": "never"}, {**a, "expected_revision": "2"}):
        expect_error(ErrorCode.idempotency_conflict, lambda body=body: write(path, body))
    expect_error(ErrorCode.idempotency_conflict, lambda: write(path, a, OTHER))
    assert policy.read_policy(path, command_id=a["command_id"], actor=OTHER)["receipt"] is None
    assert policy.read_policy(path, command_id=str(uuid.uuid4()), actor=OWNER)["receipt"] is None
    assert policy.read_policy(path)["receipt"] is None
    b = command()  # equal desired mode does not confirm a DIFFERENT command
    expect_error(ErrorCode.stale_revision, lambda: write(path, b))
    assert policy.read_policy(path, command_id=b["command_id"], actor=OWNER)["receipt"] is None
    assert policy.read_policy(path)["revision"] == "2"


def test_concurrent_cas_one_winner_and_legacy_invalidates_revision(path):
    barrier = threading.Barrier(2)
    bodies = [command("never"), command("smart")]

    def compete(body):
        barrier.wait(timeout=5)
        try:
            return write(path, body)
        except SwarmError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, bodies))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert ErrorCode.stale_revision in results
    assert policy.read_policy(path)["revision"] == "2"
    policy.write_mode("always", path)
    assert policy.read_policy(path)["revision"] == "3"
    expect_error(ErrorCode.stale_revision, lambda: write(path, command(revision="2")))


def test_duplicate_concurrent_command_only_one_commit(path):
    body = command()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: write(path, body), range(4)))
    assert sum(not result["replayed"] for result in results) == 1
    assert all(result["receipt"] == results[0]["receipt"] for result in results)
    assert policy.read_policy(path)["revision"] == "2"


def test_precommit_failure_has_no_receipt_or_state_change(path, monkeypatch):
    policy.write_mode("always", path)
    before = path.read_bytes()
    body = command(revision="2")

    def fail(*args):
        raise OSError("synthetic file fsync failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        expect_error(ErrorCode.dependency_unavailable, lambda body=body: write(path, body))
    assert path.read_bytes() == before
    assert policy.read_policy(path, command_id=body["command_id"], actor=OWNER)["receipt"] is None
    assert not list(path.parent.glob(".roy-chat-*.tmp"))


@pytest.mark.parametrize("failure", ["directory_sync", "replace_after_commit"])
def test_ambiguous_commit_reconciles_exact_command_without_reapply(path, monkeypatch, failure):
    body = command()
    original_sync, original_replace = os.fsync, os.replace

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("synthetic directory fsync failure")
        original_sync(fd)

    def fail_after_replace(*args, **kwargs):
        original_replace(*args, **kwargs)
        raise OSError("synthetic ambiguous replace")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_directory) if failure == "directory_sync" else patch.setattr(os, "replace", fail_after_replace)
        error = expect_error(ErrorCode.operation_unknown, lambda body=body: write(path, body))
        assert error.operation_id == body["command_id"] and not error.retryable
    before = path.read_bytes()
    receipt = policy.read_policy(path, command_id=body["command_id"], actor=OWNER)["receipt"]
    assert receipt["command_id"] == body["command_id"] and receipt["revision"] == "2"
    assert write(path, body)["replayed"]
    assert path.read_bytes() == before


def test_receipt_capacity_fail_closed_preserves_existing_receipts(path, monkeypatch):
    a = command()
    write(path, a)
    before = path.read_bytes()
    monkeypatch.setattr(policy, "POLICY_MAX_BYTES", len(before) + 5)
    expect_error(ErrorCode.dependency_unavailable, lambda: write(path, command(revision="2")))
    assert path.read_bytes() == before
    assert policy.read_policy(path, command_id=a["command_id"], actor=OWNER)["receipt"]["command_id"] == a["command_id"]


@pytest.mark.parametrize("content", ["not json", "[]", '{"mode":"bad"}', '{"mode":"smart","revision":"bad","receipts":{}}'])
def test_corrupt_authority_never_overwritten(path, content):
    path.write_text(content)
    path.chmod(0o600)
    expect_error(ErrorCode.dependency_unavailable, lambda: write(path, command()))
    expect_error(ErrorCode.dependency_unavailable, lambda: policy.read_policy(path))
    assert path.read_text() == content


def test_authority_and_lock_symlinks_rejected(path):
    actual = path.parent / "actual.json"
    actual.write_text('{"mode":"always"}')
    actual.chmod(0o600)
    path.symlink_to(actual)
    expect_error(ErrorCode.dependency_unavailable, lambda: write(path, command()))
    assert actual.read_text() == '{"mode":"always"}'
    path.unlink()
    lock = path.with_name(path.name + ".lock")
    lock.unlink()
    lock.symlink_to(actual)
    expect_error(ErrorCode.dependency_unavailable, lambda: write(path, command()))
    assert not path.exists()


@pytest.mark.parametrize("kind", ["symlink", "world_writable", "group_writable", "nonprivate_leaf"])
def test_unsafe_parent_ancestry_refused_without_authority_changes(path, kind):
    parent = path.parent / "parent"
    parent.mkdir(mode=0o700)
    leaf = parent / "leaf"
    leaf.mkdir(mode=0o700)
    target = leaf / path.name
    if kind == "symlink":
        alias = path.parent / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        target = alias / "leaf" / path.name
    elif kind == "nonprivate_leaf":
        leaf.chmod(0o755)
    else:
        parent.chmod(0o777 if kind == "world_writable" else 0o770)
    expect_error(ErrorCode.dependency_unavailable, lambda: write(target, command()))
    expect_error(ErrorCode.dependency_unavailable, lambda: policy.read_policy(target))
    assert policy.read_mode(target) == "always"
    assert not (leaf / path.name).exists()
    assert not (leaf / (path.name + ".lock")).exists()


def test_missing_nested_parents_require_provisioning_and_never_report_completed(path, monkeypatch):
    target = path.parent / "missing" / "nested" / "policy.json"
    calls = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd))
    expect_error(ErrorCode.dependency_unavailable, lambda: write(target, command()))
    expect_error(ErrorCode.dependency_unavailable, lambda: policy.read_policy(target))
    assert not target.parent.parent.exists()
    assert not calls  # No implicit mkdir and hence no undurable new parent entries.


def test_provisioned_nested_parent_file_replace_directory_sync_order(path, monkeypatch):
    parent = path.parent / "provisioned"
    parent.mkdir(mode=0o700)
    leaf = parent / "nested"
    leaf.mkdir(mode=0o700)
    target = leaf / path.name
    events = []
    real_sync, real_replace = os.fsync, os.replace
    leaf_inode = leaf.stat().st_ino

    def sync(fd):
        info = os.fstat(fd)
        events.append(("directory" if stat.S_ISDIR(info.st_mode) else "file", info.st_ino))
        real_sync(fd)

    def replace(src, dst, *, src_dir_fd, dst_dir_fd):
        assert os.fstat(src_dir_fd).st_ino == os.fstat(dst_dir_fd).st_ino == leaf_inode
        events.append(("replace", leaf_inode))
        real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(os, "replace", replace)
    result = write(target, command())
    assert result["receipt"]["status"] == "completed"
    assert [event[0] for event in events] == ["file", "replace", "directory"]
    assert events[-1] == ("directory", leaf_inode)


@pytest.mark.parametrize("failure", [False, True])
def test_parent_redirection_cannot_split_lock_read_write_cleanup_or_sync(path, monkeypatch, failure):
    a, b, moved = [path.parent / name for name in ("A", "B", "original-A")]
    a.mkdir(mode=0o700)
    b.mkdir(mode=0o700)
    target_a, target_b = a / path.name, b / path.name
    policy.write_mode("always", target_a)
    policy.write_mode("never", target_b)
    before_b = target_b.read_bytes()
    inode_a = a.stat().st_ino
    real_document, real_sync = policy._policy_document, os.fsync
    sync_inodes = []

    def redirect(directory, name):
        result = real_document(directory, name)
        assert os.fstat(directory).st_ino == inode_a
        a.rename(moved)
        a.symlink_to(b, target_is_directory=True)
        return result

    def sync(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            sync_inodes.append(info.st_ino)
        elif failure:
            raise OSError("synthetic precommit failure after parent redirection")
        real_sync(fd)

    body = command("smart", "2")
    with monkeypatch.context() as patch:
        patch.setattr(policy, "_policy_document", redirect)
        patch.setattr(os, "fsync", sync)
        if failure:
            expect_error(ErrorCode.dependency_unavailable, lambda: write(target_a, body))
        else:
            result = write(target_a, body)
            assert result["receipt"]["command_id"] == body["command_id"]
    assert target_b.read_bytes() == before_b
    assert not list(b.glob(".roy-chat-*.tmp")) and not list(moved.glob(".roy-chat-*.tmp"))
    assert sync_inodes == ([] if failure else [inode_a])
    actual = policy.read_policy(moved / path.name, command_id=body["command_id"], actor=OWNER)
    assert actual["mode"] == ("always" if failure else "smart")
    assert (actual["receipt"] is None) == failure
    expect_error(ErrorCode.dependency_unavailable, lambda: policy.read_policy(target_a))


def app_for(path, auth=None):
    app = create_app(None, auth or FixedOwnerAuthenticator(uuid.UUID(OWNER)))
    app.state.roy_chat_policy_file = path
    return app


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test")


async def test_http_roundtrip_reload_reconcile_and_legacy_compatibility(path):
    body = command()
    async with client_for(app_for(path)) as client:
        initial = await client.get(URL)
        assert initial.status_code == 200 and initial.headers["cache-control"] == "no-store"
        result = await client.put(URL, json=body)
        assert result.status_code == 200
        receipt = result.json()["receipt"]
        assert "actor" not in receipt
        assert (await client.put(URL, json={"mode": "never"})).json()["mode"] == "never"
    async with client_for(app_for(path)) as restarted:
        found = await restarted.get(URL, params={"command_id": body["command_id"]})
        assert found.json()["receipt"] == receipt and found.json()["mode"] == "never"
        replay = await restarted.put(URL, json=body)
        assert replay.json()["replayed"] and replay.json()["receipt"] == receipt
        stale = await restarted.put(URL, json=command())
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
    async with client_for(app_for(path, FixedOwnerAuthenticator(uuid.UUID(OTHER)))) as other:
        assert (await other.get(URL, params={"command_id": body["command_id"]})).json()["receipt"] is None
        assert (await other.put(URL, json=body)).json()["error"]["code"] == "idempotency_conflict"


@pytest.mark.parametrize("auth,status", [
    (DenyAllAuthenticator(), 401),
    (FixedContextAuthenticator(AuthContext(principal_id=uuid.UUID(OWNER), principal_kind=PrincipalKind.run)), 403),
    (FixedContextAuthenticator(AuthContext(principal_id=uuid.UUID(OWNER), principal_kind=PrincipalKind.service)), 403),
])
async def test_http_auth_before_file_or_body(path, auth, status):
    async with client_for(app_for(path, auth)) as client:
        assert (await client.get(URL)).status_code == status
        assert (await client.put(URL, content=b"not JSON")).status_code == status
    assert not path.exists() and not path.with_name(path.name + ".lock").exists()


@pytest.mark.parametrize("change", [
    {"command_id": None}, {"expected_revision": None}, {"expected_revision": 1},
    {"expected_revision": "0"}, {"expected_revision": "01"}, {"expected_revision": "9223372036854775808"},
    {"command_id": "bad"}, {"mode": "bad"}, {"actor": OTHER},
])
async def test_http_strict_command_fields(path, change):
    async with client_for(app_for(path)) as client:
        response = await client.put(URL, json={**command(), **change})
        assert response.status_code == 422, response.text
    assert not path.exists()


async def test_http_env_override_blocks_old_clients_too(path, monkeypatch):
    monkeypatch.setenv(policy.POLICY_ENV, "always")
    async with client_for(app_for(path)) as client:
        view = (await client.get(URL)).json()
        assert view["mode"] == "always" and view["source"] == "env" and not view["editable"]
        response = await client.put(URL, json={"mode": "never"})
        assert response.status_code == 409 and response.json()["error"]["code"] == "state_conflict"
    assert not path.exists()
