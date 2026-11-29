"""Persisted authority: CAS, restart/process locking and unsafe-file rejection."""
from __future__ import annotations

import json
import multiprocessing
import os
import pwd
import stat
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarmdeck.services.desktop_resource_profile import (
    DEFAULT_LIMITS,
    DesktopResourceProfileStore,
    ProfileConflict,
    ProfileUnavailable,
    ProfileUncertain,
    ProfileValidationError,
)

ACTOR = str(uuid.UUID(int=9001))


def _healthy_fstatvfs(_fd):
    return SimpleNamespace(f_bavail=1024, f_frsize=4096, f_favail=1024)


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(os, 'fstatvfs', _healthy_fstatvfs)
    # /tmp is deliberately rejected as an untrusted writable ancestor.
    with tempfile.TemporaryDirectory(prefix='.desktop-profile-test-', dir=Path(pwd.getpwuid(os.geteuid()).pw_dir)) as temporary:
        root = Path(temporary)
        result = DesktopResourceProfileStore(root / 'profile.json')
        result.provision()
        yield result


def update(store, **kwargs):
    return store.update(**{'expected_revision': '1', 'command_id': str(uuid.uuid4()),
                           'limits': dict(DEFAULT_LIMITS), 'actor': ACTOR, **kwargs})


def test_explicit_provision_restart_and_stable_lock(store):
    assert store.read() == {'schema_version': '0.2', 'revision': '1', 'limits': DEFAULT_LIMITS, 'updated_at': None}
    lock = store.path.with_name('profile.lock').stat().st_ino
    result = update(store)
    assert result['revision'] == '2' and result['updated_at'].endswith('Z')
    assert DesktopResourceProfileStore(store.path).read() == result
    assert store.provision() == result
    assert store.path.with_name('profile.lock').stat().st_ino == lock
    document = json.loads(store.path.read_bytes())
    assert document['actor'] == ACTOR and document['previous_revision'] == '1'
    for path in (store.path, store.path.with_name('profile.lock')):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.stat().st_nlink == 1



@pytest.mark.parametrize(('f_bavail', 'f_favail'), [(0, 1024), (255, 1024), (1024, 0), (1024, 7)])
def test_insufficient_capacity_preserves_authority(store, monkeypatch, f_bavail, f_favail):
    before = store.path.read_bytes()
    monkeypatch.setattr(os, 'fstatvfs', lambda _fd: SimpleNamespace(f_bavail=f_bavail, f_frsize=4096, f_favail=f_favail))
    with pytest.raises(ProfileUnavailable, match='insufficient profile storage'):
        update(store)
    assert store.path.read_bytes() == before
    assert list(store.path.parent.glob('*.tmp')) == []


def test_minimum_capacity_allows_write(store, monkeypatch):
    monkeypatch.setattr(os, 'fstatvfs', lambda _fd: SimpleNamespace(f_bavail=256, f_frsize=4096, f_favail=8))
    assert update(store)['revision'] == '2'


def test_missing_never_defaults(store):
    store.path.unlink()
    with pytest.raises(ProfileUnavailable):
        store.read()
    with pytest.raises(ProfileUnavailable):
        update(store)


def test_same_command_replay_before_stale_actor_and_hash(store):
    command = str(uuid.uuid4())
    committed = update(store, command_id=command)
    before = store.path.read_bytes()
    assert update(store, command_id=command) == committed
    for args in ({'limits': {**DEFAULT_LIMITS, 'tasks_max': 128}}, {'actor': str(uuid.uuid4())}, {'expected_revision': '2'}):
        with pytest.raises(ProfileConflict) as error:
            update(store, command_id=command, **args)
        assert error.value.idempotency
    assert store.path.read_bytes() == before
    update(store, expected_revision='2')
    with pytest.raises(ProfileConflict) as error:
        update(store, command_id=command)
    assert not error.value.idempotency and error.value.revision == '3'


@pytest.mark.parametrize('field,value', [('tasks_max', True), ('tasks_max', '256'), ('tasks_max', 256.0),
    ('tasks_max', 31), ('tasks_max', 1025), ('memory_max_mib', 511), ('memory_max_mib', 6145),
    ('cpu_quota_percent', 24), ('cpu_quota_percent', 401)])
def test_strict_limits(store, field, value):
    with pytest.raises(ProfileValidationError):
        update(store, limits={**DEFAULT_LIMITS, field: value})
    assert store.read()['revision'] == '1'


@pytest.mark.parametrize('revision', [1, True, '0', '01', '-1', '1.0', '9223372036854775808'])
def test_strict_revision(store, revision):
    with pytest.raises(ProfileValidationError):
        update(store, expected_revision=revision)


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'mode', 'size', 'duplicate', 'nan', 'deep', 'unknown', 'bool', 'audit'])
def test_corrupt_authority_fails_closed(store, kind):
    if kind in ('symlink', 'hardlink'):
        old = store.path.with_name('original.json')
        store.path.rename(old)
        if kind == 'symlink':
            store.path.symlink_to(old)
        else:
            os.link(old, store.path)
    elif kind == 'mode':
        store.path.chmod(0o644)
    elif kind == 'size':
        store.path.write_bytes(b' ' * (32768 + 1))
    elif kind == 'duplicate':
        store.path.write_text('{"revision":"1","revision":"2"}')
    elif kind == 'nan':
        store.path.write_text('{"revision":NaN}')
    elif kind == 'deep':
        store.path.write_text('[' * 1100 + '0' + ']' * 1100)
    else:
        document = json.loads(store.path.read_bytes())
        if kind == 'unknown':
            document['other'] = 1
        elif kind == 'bool':
            document['limits']['tasks_max'] = True
        else:
            document['actor'] = ACTOR
        store.path.write_text(json.dumps(document))
    with pytest.raises(ProfileUnavailable):
        store.read()
    with pytest.raises(ProfileUnavailable):
        store.provision()


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'mode'])
def test_unsafe_lock(store, kind):
    lock = store.path.with_name('profile.lock')
    if kind == 'mode':
        lock.chmod(0o644)
    else:
        old = lock.with_name('old.lock')
        lock.rename(old)
        if kind == 'symlink':
            lock.symlink_to(old)
        else:
            os.link(old, lock)
    with pytest.raises(ProfileUnavailable):
        store.read()


def test_directory_modes_ancestry_symlink_and_uid(store, monkeypatch):
    store.path.parent.chmod(0o755)
    with pytest.raises(ProfileUnavailable):
        store.read()
    store.path.parent.chmod(0o700)
    link = store.path.parent / 'alias'
    link.symlink_to(store.path.parent, target_is_directory=True)
    # Preserve the POSIX O_NOFOLLOW contract on sandbox filesystems that ignore it.
    real_open = os.open
    def open_respecting_nofollow(path, flags, *args, **kwargs):
        if flags & os.O_NOFOLLOW:
            try:
                entry = os.stat(path, dir_fd=kwargs.get('dir_fd'), follow_symlinks=False)
            except OSError:
                pass
            else:
                if stat.S_ISLNK(entry.st_mode):
                    raise OSError('O_NOFOLLOW rejected a symbolic link')
        return real_open(path, flags, *args, **kwargs)
    monkeypatch.setattr(os, 'open', open_respecting_nofollow)
    with pytest.raises(ProfileUnavailable):
        DesktopResourceProfileStore(link / 'profile.json').read()
    with pytest.raises(ProfileUnavailable):
        DesktopResourceProfileStore(store.path, owner_uid=os.geteuid() + 10000).read()


def test_fsync_after_replace_is_uncertain_and_same_command_reconciles(store, monkeypatch):
    original = os.fsync
    command = str(uuid.uuid4())
    def failing(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('synthetic directory fsync failure')
        return original(fd)
    monkeypatch.setattr(os, 'fsync', failing)
    with pytest.raises(ProfileUncertain):
        update(store, command_id=command)
    assert store.read()['revision'] == '2'
    with pytest.raises(ProfileUncertain):
        update(store, command_id=command)
    monkeypatch.setattr(os, 'fsync', original)
    assert update(store, command_id=command)['revision'] == '2'


def test_fsync_before_replace_leaves_old_authority(store, monkeypatch):
    before = store.path.read_bytes()
    def failing(fd):
        raise OSError('synthetic file fsync failure')
    monkeypatch.setattr(os, 'fsync', failing)
    with pytest.raises(ProfileUnavailable):
        update(store)
    assert store.path.read_bytes() == before
    assert list(store.path.parent.glob('*.tmp')) == []


def _contend(path, ready, output):
    os.fstatvfs = _healthy_fstatvfs
    ready.wait(5)
    try:
        value = update(DesktopResourceProfileStore(path))
        output.put(('ok', value['revision']))
    except ProfileConflict as exc:
        output.put(('conflict', exc.revision))


def test_two_independent_processes_one_cas_commit(store):
    context = multiprocessing.get_context('spawn')
    ready, output = context.Event(), context.Queue()
    children = [context.Process(target=_contend, args=(store.path, ready, output)) for _ in range(2)]
    for child in children:
        child.start()
    ready.set()
    try:
        results = sorted(output.get(timeout=15) for _ in children)
    finally:
        for child in children:
            child.join(timeout=10)
            if child.is_alive():
                child.terminate()
                child.join()
    assert results == [('conflict', '2'), ('ok', '2')]
    assert all(child.exitcode == 0 for child in children)
    assert store.read()['revision'] == '2'


@pytest.mark.parametrize('missing', ['actor', 'previous_revision', 'last_command_id', 'request_hash', 'all'])
def test_committed_profile_requires_complete_audit(store, missing):
    from swarmdeck.services.desktop_resource_profile import AUDIT_FIELDS, validate_snapshot
    snapshot = update(store)
    assert validate_snapshot(snapshot) == snapshot
    document = json.loads(store.path.read_bytes())
    for key in AUDIT_FIELDS if missing == 'all' else [missing]:
        document.pop(key)
    store.path.write_text(json.dumps(document))
    with pytest.raises(ProfileUnavailable):
        store.read()


def test_bounded_lock_wait(store, monkeypatch):
    import fcntl

    from swarmdeck.services import desktop_resource_profile as module
    lock = os.open(store.path.with_name('profile.lock'), os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    samples = iter([0, 6])
    monkeypatch.setattr(module.time, 'monotonic', lambda: next(samples))
    try:
        with pytest.raises(ProfileUnavailable, match='busy'):
            store.read()
    finally:
        os.close(lock)


def test_cleanup_error_never_masks_uncertain_commit(store, monkeypatch):
    original = os.fsync
    def failing_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('synthetic durability failure')
        return original(fd)
    def failing_unlink(*args, **kwargs):
        raise OSError('synthetic cleanup failure')
    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', failing_fsync)
        patch.setattr(os, 'unlink', failing_unlink)
        with pytest.raises(ProfileUncertain):
            update(store)
    assert store.read()['revision'] == '2'
