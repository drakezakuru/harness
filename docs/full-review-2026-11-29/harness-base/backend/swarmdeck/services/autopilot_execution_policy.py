"""Single stdlib-only authority for autopilot context and fallback policy.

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

DEFAULT_POLICY_PATH = Path('/srv/swarmdeck/data/autopilot-execution-policy/policy.json')
MAX_BYTES = 64 * 1024
MAX_REVISION = 9_223_372_036_854_775_807
DEFAULT_SETTINGS = {
    'context_tokens': 650000, 'auto_compact': True, 'primary_attempts': 5, 'fallback_attempts': 2,
    'autopilots': {
        'panel': {'primary_model': 'zb/gpt-6.1-sol', 'fallback_models': ['zb/gpt-6-astra']},
        'harness': {'primary_model': 'zb/sonnet-5.5', 'fallback_models': ['zb/gpt-6-astra']},
    },
}
SETTING_BOUNDS = {'context_tokens': (32000, 1000000), 'primary_attempts': (1, 10), 'fallback_attempts': (0, 5)}
PUBLIC_FIELDS = {'schema_version', 'revision', 'settings', 'updated_at'}
AUDIT_FIELDS = {'actor', 'previous_revision', 'last_command_id', 'request_hash'}


class PolicyUnavailable(Exception):
    """Authority missing, unsafe, unreadable or corrupt; never use defaults."""


class PolicyValidationError(ValueError):
    """Invalid caller input, without reflecting values in the message."""


class PolicyConflict(Exception):
    def __init__(self, revision: str, *, idempotency: bool = False):
        self.revision = revision
        self.idempotency = idempotency
        super().__init__('policy conflict')


class PolicyUncertain(Exception):
    """Replace may have committed but durability could not be confirmed.

    Reconcile with GET or retry the SAME command. Never claim a rollback.
    """


def valid_revision(value):
    if type(value) is not str or re.fullmatch(r'[1-9][0-9]{0,18}', value) is None or int(value) > MAX_REVISION:
        raise PolicyValidationError('invalid revision')
    return value


def valid_model_ref(value):
    if type(value) is not str or re.fullmatch(r'(?:zb|own)/[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}', value) is None:
        raise PolicyValidationError('invalid model reference')
    return value


def validate_policy(value):
    """Validate syntax and copy settings, without registry/network or defaults."""
    if type(value) is not dict or set(value) != {*SETTING_BOUNDS, 'auto_compact', 'autopilots'}:
        raise PolicyValidationError('invalid settings')
    for key, (low, high) in SETTING_BOUNDS.items():
        if type(value[key]) is not int or not low <= value[key] <= high:
            raise PolicyValidationError('invalid settings')
    if type(value['auto_compact']) is not bool:
        raise PolicyValidationError('invalid auto compact')
    pilots = value['autopilots']
    if type(pilots) is not dict or set(pilots) != {'panel', 'harness'}:
        raise PolicyValidationError('invalid autopilots')
    copied = {}
    for name, models in pilots.items():
        if type(models) is not dict or set(models) != {'primary_model', 'fallback_models'}:
            raise PolicyValidationError('invalid autopilot models')
        primary = valid_model_ref(models['primary_model'])
        fallback = models['fallback_models']
        if type(fallback) is not list or len(fallback) > 5:
            raise PolicyValidationError('invalid fallback models')
        for ref in fallback:
            valid_model_ref(ref)
        if len(set([primary, *fallback])) != len(fallback) + 1:
            raise PolicyValidationError('duplicate model reference')
        copied[name] = {'primary_model': primary, 'fallback_models': list(fallback)}
    return {**value, 'autopilots': copied}


def valid_uuid(value):
    if type(value) is not str:
        raise PolicyValidationError('invalid identifier')
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except ValueError:
        raise PolicyValidationError('invalid identifier') from None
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
        raise PolicyValidationError('payload too large')
    try:
        parsed = json.loads(data.decode('utf-8'), object_pairs_hook=_pairs,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        pending = [(parsed, 0)]
        while pending:
            node, depth = pending.pop()
            if depth > 16:
                raise ValueError('JSON too deep')
            if type(node) is dict:
                pending.extend((item, depth + 1) for item in node.values())
            elif type(node) is list:
                pending.extend((item, depth + 1) for item in node)
        return parsed
    except (ValueError, UnicodeError, RecursionError):
        raise PolicyValidationError('invalid JSON') from None


def _validate_document(document, *, snapshot=False):
    if type(document) is not dict or not PUBLIC_FIELDS <= set(document) or set(document) - PUBLIC_FIELDS - AUDIT_FIELDS:
        raise PolicyValidationError('invalid policy')
    if document['schema_version'] != '0.2':
        raise PolicyValidationError('invalid schema')
    valid_revision(document['revision'])
    validate_policy(document['settings'])
    at = document['updated_at']
    if at is not None:
        if type(at) is not str or len(at) > 40:
            raise PolicyValidationError('invalid time')
        try:
            if datetime.fromisoformat(at.replace('Z', '+00:00')).utcoffset() is None:
                raise ValueError
        except ValueError:
            raise PolicyValidationError('invalid time') from None
    if (document['revision'] == '1') != (at is None):
        raise PolicyValidationError('invalid policy revision time')
    audit = set(document) & AUDIT_FIELDS
    if not snapshot:
        if document['revision'] == '1':
            if audit or at is not None:
                raise PolicyValidationError('invalid bootstrap policy')
        elif audit != AUDIT_FIELDS or at is None:
            raise PolicyValidationError('missing policy audit')
    if audit:
        if audit != AUDIT_FIELDS:
            raise PolicyValidationError('incomplete audit')
        valid_uuid(document['actor'])
        valid_uuid(document['last_command_id'])
        previous = valid_revision(document['previous_revision'])
        if int(previous) + 1 != int(document['revision']) or at is None:
            raise PolicyValidationError('invalid audit revision')
        digest = document['request_hash']
        if type(digest) is not str or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
            raise PolicyValidationError('invalid request hash')
        if digest != _request_hash(previous, document['settings']):
            raise PolicyValidationError('inconsistent audit')
    return document


def _request_hash(expected_revision, settings):
    body = {'expected_revision': expected_revision, 'settings': settings}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _public(document):
    return {key: validate_policy(document[key]) if key == 'settings' else document[key] for key in sorted(PUBLIC_FIELDS)}


def validate_snapshot(document: dict) -> dict:
    """Validate and copy an exact public snapshot, including persisted intents.

    No filesystem/DB access. Raises PolicyValidationError, never fills defaults.
    Controllers should call this rather than depending on private storage schema.
    """
    if type(document) is not dict or set(document) != PUBLIC_FIELDS:
        raise PolicyValidationError('invalid policy snapshot')
    return _public(_validate_document(document, snapshot=True))


class AutopilotExecutionPolicyStore:
    def __init__(self, path=DEFAULT_POLICY_PATH, *, owner_uid: int | None = None):
        self.path = Path(path)
        if not self.path.is_absolute() or '..' in self.path.parts or self.path.name != 'policy.json':
            raise PolicyUnavailable('invalid configured policy path')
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
                    raise PolicyUnavailable('unsafe policy ancestry')
            info = os.fstat(fd)
            if info.st_uid != self.owner_uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise PolicyUnavailable('unsafe policy directory')
            yield fd
        except OSError:
            raise PolicyUnavailable('policy authority unavailable') from None
        finally:
            os.close(fd)

    def _checked_file(self, directory, name, flags):
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != self.owner_uid
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MAX_BYTES):
                raise PolicyUnavailable('unsafe policy file')
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def _locked(self, directory, *, exclusive):
        fd = self._checked_file(directory, 'policy.lock', os.O_RDONLY)
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise PolicyUnavailable('policy authority busy') from None
                    time.sleep(0.01)
            # A replaced lock inode must never split the authority lock.
            current = os.stat('policy.lock', dir_fd=directory, follow_symlinks=False)
            locked = os.fstat(fd)
            if (current.st_dev, current.st_ino) != (locked.st_dev, locked.st_ino):
                raise PolicyUnavailable('policy lock replaced')
            yield
        finally:
            os.close(fd)

    def _read(self, directory):
        fd = self._checked_file(directory, 'policy.json', os.O_RDONLY)
        try:
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                data = stream.read(MAX_BYTES + 1)
            return _validate_document(strict_json(data))
        except PolicyValidationError:
            raise PolicyUnavailable('policy authority corrupt') from None
        finally:
            os.close(fd)

    def read(self) -> dict:
        with self._directory() as directory, self._locked(directory, exclusive=False):
            return _public(self._read(directory))

    def _write(self, directory, document):
        space = os.fstatvfs(directory)
        if space.f_bavail * space.f_frsize < 1024 * 1024 or space.f_favail < 8:
            raise PolicyUnavailable('insufficient policy storage')
        name = '.policy-' + uuid.uuid4().hex + '.tmp'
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
            os.replace(name, 'policy.json', src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        except OSError:
            if replaced:
                raise PolicyUncertain('policy durability unconfirmed') from None
            raise PolicyUnavailable('policy write unavailable') from None
        finally:
            try:
                os.unlink(name, dir_fd=directory)
            except OSError:
                # Best-effort orphan cleanup must not mask an uncertain commit.
                # The authoritative file is never removed by cleanup.
                pass

    def update(self, *, expected_revision: str, command_id: str, settings: dict, actor: str, validate_models=None) -> dict:
        valid_revision(expected_revision)
        valid_uuid(command_id)
        valid_uuid(actor)
        settings = validate_policy(settings)
        digest = _request_hash(expected_revision, settings)
        with self._directory() as directory, self._locked(directory, exclusive=True):
            current = self._read(directory)
            if current.get('last_command_id') == command_id:
                if current.get('request_hash') == digest and current.get('actor') == actor:
                    # Reconfirm durability after an earlier ambiguous directory fsync.
                    try:
                        os.fsync(directory)
                    except OSError:
                        raise PolicyUncertain('policy durability unconfirmed') from None
                    return _public(current)
                raise PolicyConflict(current['revision'], idempotency=True)
            if expected_revision != current['revision']:
                raise PolicyConflict(current['revision'])
            if int(expected_revision) >= MAX_REVISION:
                raise PolicyUnavailable('policy revision exhausted')
            if validate_models is not None:
                validate_models(settings)
            document = {
                'schema_version': '0.2', 'revision': str(int(expected_revision) + 1),
                'settings': settings, 'updated_at': datetime.now(UTC).isoformat(timespec='microseconds').replace('+00:00', 'Z'),
                'actor': actor, 'previous_revision': expected_revision,
                'last_command_id': command_id, 'request_hash': digest,
            }
            self._write(directory, document)
            return _public(document)

    def provision(self) -> dict:
        """Explicit bootstrap into an EXISTING protected owner-owned directory.

        Never overwrites a policy; an existing invalid authority fails closed.
        Installer creates/chowns the directory first. This is not an API action.
        """
        with self._directory() as directory:
            try:
                fd = os.open('policy.lock', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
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
                    os.stat('policy.json', dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    document = {'schema_version': '0.2', 'revision': '1', 'settings': validate_policy(DEFAULT_SETTINGS), 'updated_at': None}
                    self._write(directory, document)
                    return _public(document)
                return _public(self._read(directory))
