"""Shared stdlib-only authority for future trusted desktop test limits.

Controllers copy and pin this source, NOT the mutable JSON contents. Reads never
bootstrap or fall back. Only the explicit installer calls ``provision``.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_PROFILE_PATH = Path('/srv/swarmdeck/data/desktop-test-resource-profile/profile.json')
MAX_BYTES = 32 * 1024
MAX_REVISION = 9_223_372_036_854_775_807
DEFAULT_LIMITS = {'tasks_max': 256, 'memory_max_mib': 3200, 'cpu_quota_percent': 150}
LIMIT_BOUNDS = {'tasks_max': (32, 1024), 'memory_max_mib': (512, 6144), 'cpu_quota_percent': (25, 400)}
PUBLIC_FIELDS = {'schema_version', 'revision', 'limits', 'updated_at'}
AUDIT_FIELDS = {'actor', 'previous_revision', 'last_command_id', 'request_hash'}


class ProfileUnavailable(Exception):
    """Authority missing, unsafe, unreadable or corrupt; never use defaults."""


class ProfileValidationError(ValueError):
    """Invalid caller input, without reflecting values in the message."""


class ProfileConflict(Exception):
    def __init__(self, revision: str, *, idempotency: bool = False):
        self.revision = revision
        self.idempotency = idempotency
        super().__init__('profile conflict')


class ProfileUncertain(Exception):
    """Replace may have committed but durability could not be confirmed.

    Reconcile with GET or retry the SAME command. Never claim a rollback.
    """


def valid_revision(value):
    if type(value) is not str or re.fullmatch(r'[1-9][0-9]{0,18}', value) is None or int(value) > MAX_REVISION:
        raise ProfileValidationError('invalid revision')
    return value


def valid_limits(value):
    if type(value) is not dict or set(value) != set(LIMIT_BOUNDS):
        raise ProfileValidationError('invalid limits')
    for key, (low, high) in LIMIT_BOUNDS.items():
        if type(value[key]) is not int or not low <= value[key] <= high:
            raise ProfileValidationError('invalid limits')
    return dict(value)


def valid_uuid(value):
    if type(value) is not str:
        raise ProfileValidationError('invalid identifier')
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except ValueError:
        raise ProfileValidationError('invalid identifier') from None
    return value


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def strict_json(data: bytes):
    if len(data) > MAX_BYTES:
        raise ProfileValidationError('payload too large')
    try:
        return json.loads(data.decode('utf-8'), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeError, RecursionError):
        raise ProfileValidationError('invalid JSON') from None


def _validate_document(document, *, snapshot=False):
    if type(document) is not dict or not PUBLIC_FIELDS <= set(document) or set(document) - PUBLIC_FIELDS - AUDIT_FIELDS:
        raise ProfileValidationError('invalid profile')
    if document['schema_version'] != '0.2':
        raise ProfileValidationError('invalid schema')
    valid_revision(document['revision'])
    valid_limits(document['limits'])
    at = document['updated_at']
    if at is not None:
        if type(at) is not str or len(at) > 40:
            raise ProfileValidationError('invalid time')
        try:
            if datetime.fromisoformat(at.replace('Z', '+00:00')).utcoffset() is None:
                raise ValueError
        except ValueError:
            raise ProfileValidationError('invalid time') from None
    audit = set(document) & AUDIT_FIELDS
    if not snapshot:
        if document['revision'] == '1':
            if audit or at is not None:
                raise ProfileValidationError('invalid bootstrap profile')
        elif audit != AUDIT_FIELDS or at is None:
            raise ProfileValidationError('missing profile audit')
    if audit:
        if audit != AUDIT_FIELDS:
            raise ProfileValidationError('incomplete audit')
        valid_uuid(document['actor'])
        valid_uuid(document['last_command_id'])
        previous = valid_revision(document['previous_revision'])
        if int(previous) + 1 != int(document['revision']) or at is None:
            raise ProfileValidationError('invalid audit revision')
        digest = document['request_hash']
        if type(digest) is not str or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
            raise ProfileValidationError('invalid request hash')
        if digest != _request_hash(previous, document['limits']):
            raise ProfileValidationError('inconsistent audit')
    return document


def _request_hash(expected_revision, limits):
    body = {'expected_revision': expected_revision, 'limits': limits}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _public(document):
    return {key: dict(document[key]) if key == 'limits' else document[key] for key in sorted(PUBLIC_FIELDS)}


def validate_snapshot(document: dict) -> dict:
    """Validate and copy an exact public snapshot, including persisted intents.

    No filesystem/DB access. Raises ProfileValidationError, never fills defaults.
    Controllers should call this rather than depending on private storage schema.
    """
    if type(document) is not dict or set(document) != PUBLIC_FIELDS:
        raise ProfileValidationError('invalid profile snapshot')
    return _public(_validate_document(document, snapshot=True))


class DesktopResourceProfileStore:
    def __init__(self, path=DEFAULT_PROFILE_PATH, *, owner_uid: int | None = None):
        self.path = Path(path)
        if not self.path.is_absolute() or '..' in self.path.parts or self.path.name != 'profile.json':
            raise ProfileUnavailable('invalid configured profile path')
        self.owner_uid = os.geteuid() if owner_uid is None else owner_uid

    @contextmanager
    def _directory(self):
        """Walk each component using openat/no-follow; hold final directory fd."""
        fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for component in self.path.parent.parts[1:]:
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                os.close(fd)
                fd = child
                info = os.fstat(fd)
                if info.st_uid not in (0, self.owner_uid) or stat.S_IMODE(info.st_mode) & 0o022:
                    raise ProfileUnavailable('unsafe profile ancestry')
            info = os.fstat(fd)
            if info.st_uid != self.owner_uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise ProfileUnavailable('unsafe profile directory')
            yield fd
        except OSError:
            raise ProfileUnavailable('profile authority unavailable') from None
        finally:
            os.close(fd)

    def _checked_file(self, directory, name, flags):
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != self.owner_uid
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MAX_BYTES):
                raise ProfileUnavailable('unsafe profile file')
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def _locked(self, directory, *, exclusive):
        fd = self._checked_file(directory, 'profile.lock', os.O_RDONLY)
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ProfileUnavailable('profile authority busy') from None
                    time.sleep(0.01)
            # A replaced lock inode must never split the authority lock.
            current = os.stat('profile.lock', dir_fd=directory, follow_symlinks=False)
            locked = os.fstat(fd)
            if (current.st_dev, current.st_ino) != (locked.st_dev, locked.st_ino):
                raise ProfileUnavailable('profile lock replaced')
            yield
        finally:
            os.close(fd)

    def _read(self, directory):
        fd = self._checked_file(directory, 'profile.json', os.O_RDONLY)
        try:
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                data = stream.read(MAX_BYTES + 1)
            return _validate_document(strict_json(data))
        except ProfileValidationError:
            raise ProfileUnavailable('profile authority corrupt') from None
        finally:
            os.close(fd)

    def read(self) -> dict:
        with self._directory() as directory, self._locked(directory, exclusive=False):
            return _public(self._read(directory))

    def _write(self, directory, document):
        space = os.fstatvfs(directory)
        if space.f_bavail * space.f_frsize < 1024 * 1024 or space.f_favail < 8:
            raise ProfileUnavailable('insufficient profile storage')
        name = '.profile-' + uuid.uuid4().hex + '.tmp'
        replaced = False
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                if os.geteuid() != self.owner_uid:
                    os.fchown(stream.fileno(), self.owner_uid, -1)
                stream.write((json.dumps(document, sort_keys=True, separators=(',', ':')) + '\n').encode())
                stream.flush()
                os.fsync(stream.fileno())
            # Treat any replace error conservatively, including ambiguous I/O.
            replaced = True
            os.replace(name, 'profile.json', src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        except OSError:
            if replaced:
                raise ProfileUncertain('profile durability unconfirmed') from None
            raise ProfileUnavailable('profile write unavailable') from None
        finally:
            try:
                os.unlink(name, dir_fd=directory)
            except OSError:
                # Best-effort orphan cleanup must not mask an uncertain commit.
                # The authoritative file is never removed by cleanup.
                pass

    def update(self, *, expected_revision: str, command_id: str, limits: dict, actor: str) -> dict:
        valid_revision(expected_revision)
        valid_uuid(command_id)
        valid_uuid(actor)
        limits = valid_limits(limits)
        digest = _request_hash(expected_revision, limits)
        with self._directory() as directory, self._locked(directory, exclusive=True):
            current = self._read(directory)
            if current.get('last_command_id') == command_id:
                if current.get('request_hash') == digest and current.get('actor') == actor:
                    # Reconfirm durability after an earlier ambiguous directory fsync.
                    try:
                        os.fsync(directory)
                    except OSError:
                        raise ProfileUncertain('profile durability unconfirmed') from None
                    return _public(current)
                raise ProfileConflict(current['revision'], idempotency=True)
            if expected_revision != current['revision']:
                raise ProfileConflict(current['revision'])
            if int(expected_revision) >= MAX_REVISION:
                raise ProfileUnavailable('profile revision exhausted')
            document = {
                'schema_version': '0.2', 'revision': str(int(expected_revision) + 1),
                'limits': limits, 'updated_at': datetime.now(UTC).isoformat(timespec='microseconds').replace('+00:00', 'Z'),
                'actor': actor, 'previous_revision': expected_revision,
                'last_command_id': command_id, 'request_hash': digest,
            }
            self._write(directory, document)
            return _public(document)

    def provision(self) -> dict:
        """Explicit bootstrap into an EXISTING protected owner-owned directory.

        Never overwrites a profile; an existing invalid authority fails closed.
        Installer creates/chowns the directory first. This is not an API action.
        """
        with self._directory() as directory:
            try:
                fd = os.open('profile.lock', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            except FileExistsError:
                pass
            else:
                try:
                    os.fchmod(fd, 0o600)
                    if os.geteuid() != self.owner_uid:
                        os.fchown(fd, self.owner_uid, -1)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.fsync(directory)
            with self._locked(directory, exclusive=True):
                try:
                    os.stat('profile.json', dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    document = {'schema_version': '0.2', 'revision': '1', 'limits': dict(DEFAULT_LIMITS), 'updated_at': None}
                    self._write(directory, document)
                    return _public(document)
                return _public(self._read(directory))
