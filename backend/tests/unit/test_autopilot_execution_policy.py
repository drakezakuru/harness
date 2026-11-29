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

from swarmdeck.services.autopilot_execution_policy import (
    DEFAULT_SETTINGS,
    AutopilotExecutionPolicyStore,
    PolicyConflict,
    PolicyUnavailable,
    PolicyUncertain,
    PolicyValidationError,
)

ACTOR = str(uuid.UUID(int=9001))


def _healthy_fstatvfs(_fd):
    return SimpleNamespace(f_bavail=1024, f_frsize=4096, f_favail=1024)


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(os, 'fstatvfs', _healthy_fstatvfs)
    # /tmp is deliberately rejected as an untrusted writable ancestor.
    with tempfile.TemporaryDirectory(prefix='.desktop-policy-test-', dir=Path(pwd.getpwuid(os.geteuid()).pw_dir)) as temporary:
        root = Path(temporary)
        result = AutopilotExecutionPolicyStore(root / 'policy.json')
        result.provision()
        yield result


def update(store, **kwargs):
    return store.update(**{'expected_revision': '1', 'command_id': str(uuid.uuid4()),
                           'settings': json.loads(json.dumps(DEFAULT_SETTINGS)), 'actor': ACTOR, **kwargs})


def test_explicit_provision_restart_and_stable_lock(store):
    assert store.read() == {'schema_version': '0.2', 'revision': '1', 'settings': DEFAULT_SETTINGS, 'updated_at': None}
    lock = store.path.with_name('policy.lock').stat().st_ino
    result = update(store)
    assert result['revision'] == '2' and result['updated_at'].endswith('Z')
    assert AutopilotExecutionPolicyStore(store.path).read() == result
    assert store.provision() == result
    assert store.path.with_name('policy.lock').stat().st_ino == lock
    document = json.loads(store.path.read_bytes())
    assert document['actor'] == ACTOR and document['previous_revision'] == '1'
    for path in (store.path, store.path.with_name('policy.lock')):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.stat().st_nlink == 1


def test_missing_never_defaults(store):
    store.path.unlink()
    with pytest.raises(PolicyUnavailable):
        store.read()
    with pytest.raises(PolicyUnavailable):
        update(store)


def test_same_command_replay_before_stale_actor_and_hash(store):
    command = str(uuid.uuid4())
    committed = update(store, command_id=command)
    before = store.path.read_bytes()
    assert update(store, command_id=command) == committed
    for args in ({'settings': {**DEFAULT_SETTINGS, 'context_tokens': 128000}}, {'actor': str(uuid.uuid4())}, {'expected_revision': '2'}):
        with pytest.raises(PolicyConflict) as error:
            update(store, command_id=command, **args)
        assert error.value.idempotency
    assert store.path.read_bytes() == before
    update(store, expected_revision='2')
    with pytest.raises(PolicyConflict) as error:
        update(store, command_id=command)
    assert not error.value.idempotency and error.value.revision == '3'


@pytest.mark.parametrize('field,value', [('context_tokens', True), ('context_tokens', '650000'),
    ('context_tokens', 650000.0), ('context_tokens', 31999), ('context_tokens', 1000001),
    ('primary_attempts', 0), ('primary_attempts', 11), ('fallback_attempts', -1), ('fallback_attempts', 6),
    ('auto_compact', 'true'), ('auto_compact', 1)])
def test_strict_settings(store, field, value):
    with pytest.raises(PolicyValidationError):
        update(store, settings={**DEFAULT_SETTINGS, field: value})
    assert store.read()['revision'] == '1'


@pytest.mark.parametrize('revision', [1, True, '0', '01', '-1', '1.0', '9223372036854775808'])
def test_strict_revision(store, revision):
    with pytest.raises(PolicyValidationError):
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
        store.path.write_bytes(b' ' * (65536 + 1))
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
            document['settings']['context_tokens'] = True
        else:
            document['actor'] = ACTOR
        store.path.write_text(json.dumps(document))
    with pytest.raises(PolicyUnavailable):
        store.read()
    with pytest.raises(PolicyUnavailable):
        store.provision()


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'mode'])
def test_unsafe_lock(store, kind):
    lock = store.path.with_name('policy.lock')
    if kind == 'mode':
        lock.chmod(0o644)
    else:
        old = lock.with_name('old.lock')
        lock.rename(old)
        if kind == 'symlink':
            lock.symlink_to(old)
        else:
            os.link(old, lock)
    with pytest.raises(PolicyUnavailable):
        store.read()


def test_directory_modes_ancestry_symlink_and_uid(store, monkeypatch):
    store.path.parent.chmod(0o755)
    with pytest.raises(PolicyUnavailable):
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
    with pytest.raises(PolicyUnavailable):
        AutopilotExecutionPolicyStore(link / 'policy.json').read()
    with pytest.raises(PolicyUnavailable):
        AutopilotExecutionPolicyStore(store.path, owner_uid=os.geteuid() + 10000).read()


def test_fsync_after_replace_is_uncertain_and_same_command_reconciles(store, monkeypatch):
    original = os.fsync
    command = str(uuid.uuid4())
    def failing(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('synthetic directory fsync failure')
        return original(fd)
    monkeypatch.setattr(os, 'fsync', failing)
    with pytest.raises(PolicyUncertain):
        update(store, command_id=command)
    assert store.read()['revision'] == '2'
    with pytest.raises(PolicyUncertain):
        update(store, command_id=command)
    monkeypatch.setattr(os, 'fsync', original)
    assert update(store, command_id=command)['revision'] == '2'


def test_fsync_before_replace_leaves_old_authority(store, monkeypatch):
    before = store.path.read_bytes()
    def failing(fd):
        raise OSError('synthetic file fsync failure')
    monkeypatch.setattr(os, 'fsync', failing)
    with pytest.raises(PolicyUnavailable):
        update(store)
    assert store.path.read_bytes() == before
    assert list(store.path.parent.glob('*.tmp')) == []


def _contend(path, ready, output):
    os.fstatvfs = _healthy_fstatvfs
    ready.wait(5)
    try:
        value = update(AutopilotExecutionPolicyStore(path))
        output.put(('ok', value['revision']))
    except PolicyConflict as exc:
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
def test_committed_policy_requires_complete_audit(store, missing):
    from swarmdeck.services.autopilot_execution_policy import AUDIT_FIELDS, validate_snapshot
    snapshot = update(store)
    assert validate_snapshot(snapshot) == snapshot
    document = json.loads(store.path.read_bytes())
    for key in AUDIT_FIELDS if missing == 'all' else [missing]:
        document.pop(key)
    store.path.write_text(json.dumps(document))
    with pytest.raises(PolicyUnavailable):
        store.read()


def test_bounded_lock_wait(store, monkeypatch):
    import fcntl

    from swarmdeck.services import autopilot_execution_policy as module
    lock = os.open(store.path.with_name('policy.lock'), os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    samples = iter([0, 6])
    monkeypatch.setattr(module.time, 'monotonic', lambda: next(samples))
    try:
        with pytest.raises(PolicyUnavailable, match='busy'):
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
        with pytest.raises(PolicyUncertain):
            update(store)
    assert store.read()['revision'] == '2'


@pytest.mark.parametrize('models', [
    {'primary_model': 'rp/not-zb', 'fallback_models': []},
    {'primary_model': 'zb/main', 'fallback_models': ['zb/main']},
    {'primary_model': 'zb/main', 'fallback_models': ['zb/a', 'zb/a']},
    {'primary_model': 'zb/main', 'fallback_models': ['zb/a'] * 6},
    {'primary_model': 'zb/main', 'fallback_models': 'zb/a'},
    {'primary_model': 'zb/main', 'fallback_models': [], 'url': 'hidden'},
])
def test_strict_model_syntax(store, models):
    settings = json.loads(json.dumps(DEFAULT_SETTINGS))
    settings['autopilots']['panel'] = models
    with pytest.raises(PolicyValidationError):
        update(store, settings=settings)


def test_snapshot_is_deep_copy_and_requires_revision_time(store):
    from swarmdeck.services.autopilot_execution_policy import validate_policy, validate_snapshot
    first = store.read()
    copied = validate_snapshot(first)
    copied['settings']['autopilots']['panel']['fallback_models'].append('zb/other')
    assert store.read() == first
    with pytest.raises(PolicyValidationError):
        validate_snapshot({**first, 'revision': '2'})
    with pytest.raises(PolicyValidationError):
        validate_policy({**DEFAULT_SETTINGS, 'autopilots': {}})


def test_registry_callback_runs_only_after_replay_and_stale_checks(store):
    seen = []
    command = str(uuid.uuid4())
    update(store, command_id=command, validate_models=lambda value: seen.append(value))
    def unavailable(value):
        raise PolicyUnavailable('synthetic registry outage')
    assert update(store, command_id=command, validate_models=unavailable)['revision'] == '2'
    with pytest.raises(PolicyConflict):
        update(store, validate_models=unavailable)
    with pytest.raises(PolicyUnavailable):
        update(store, expected_revision='2', validate_models=unavailable)
    assert len(seen) == 1 and store.read()['revision'] == '2'


def test_replaced_lock_inode_rejected(store, monkeypatch):
    import fcntl
    real = fcntl.flock
    def replace_lock(fd, flags):
        real(fd, flags)
        path = store.path.with_name('policy.lock')
        path.unlink()
        path.write_bytes(b'')
        path.chmod(0o600)
    monkeypatch.setattr(fcntl, 'flock', replace_lock)
    with pytest.raises(PolicyUnavailable, match='lock replaced'):
        store.read()


def test_strict_json_depth_duplicates_nonfinite_and_utf8():
    from swarmdeck.services.autopilot_execution_policy import strict_json
    for data in [b'[' * 17 + b'0' + b']' * 17, b'{"x":1,"x":2}', b'NaN', b'Infinity', b'\xff']:
        with pytest.raises(PolicyValidationError):
            strict_json(data)


@pytest.mark.parametrize(('f_bavail', 'f_favail'), [(0, 100), (1024, 0)])
def test_no_space_does_not_mutate_authority(store, monkeypatch, f_bavail, f_favail):
    before = store.path.read_bytes()
    monkeypatch.setattr(os, 'fstatvfs', lambda _fd: SimpleNamespace(f_bavail=f_bavail, f_frsize=4096, f_favail=f_favail))
    with pytest.raises(PolicyUnavailable):
        update(store)
    assert store.path.read_bytes() == before
