"""B10/B16: bounded cleanup of a captured Linux launcher and its descendants.

This is ordinary /proc ancestry evidence, not a cgroup sandbox or a guarantee
against a malicious process escaping before capture. No process is reaped here.
"""

from __future__ import annotations

import ctypes
import math
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path

from .base import GuardViolation


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_ticks: int
    pgid: int
    session: int
    cwd: Path | None
    ppid: int
    uid: int
    state: str


@dataclass(frozen=True)
class ProcessSession:
    leader: ProcessIdentity
    workspace: Path | None
    pidfd: int

    def close(self) -> None:
        if self.pidfd >= 0:
            os.close(self.pidfd)
            object.__setattr__(self, "pidfd", -1)

    def __enter__(self) -> ProcessSession:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


@dataclass(frozen=True)
class ProcessGroup:
    leader: ProcessIdentity
    members: tuple[ProcessIdentity, ...]

    @property
    def pgid(self) -> int:
        return self.leader.pgid


def _deny() -> GuardViolation:
    return GuardViolation("B10", "Принадлежность процесса не подтверждена.")


def _unconfirmed() -> GuardViolation:
    return GuardViolation("B16", "Состояние процессов не удалось подтвердить.")


class _MembershipChanged(GuardViolation):
    def __init__(self) -> None:
        super().__init__("B10", "Состав группы процессов изменился.")


def _stat(pid: int) -> tuple[int, int, int, int, str]:
    # comm may contain whitespace, newlines and ')' characters. Fields after
    # its LAST ')' are the fixed numeric/state portion of proc_pid_stat(5).
    text = (Path("/proc") / str(pid) / "stat").read_text()
    prefix, separator, suffix = text.rpartition(")")
    fields = suffix.split()
    if not separator or int(prefix.partition("(")[0]) != pid:
        raise ValueError("invalid proc stat")
    return int(fields[19]), int(fields[2]), int(fields[3]), int(fields[1]), fields[0]


def capture_process(pid: int) -> ProcessIdentity | None:
    """Capture a PID identity; disappearance returns None, unreadable stat fails closed."""
    if type(pid) is not int or pid <= 0:
        raise _deny()
    directory = Path("/proc") / str(pid)
    try:
        before = _stat(pid)
        uid = directory.stat().st_uid
        try:
            cwd = Path(os.readlink(directory / "cwd"))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            cwd = None  # normal for zombies, foreign UIDs and exiting tasks
        after = _stat(pid)
    except (FileNotFoundError, ProcessLookupError):
        return None
    except (OSError, ValueError, IndexError) as exc:
        raise _unconfirmed() from exc
    if before[0] != after[0]:
        raise _deny()
    start, pgid, session, ppid, state = after
    return ProcessIdentity(pid, start, pgid, session, cwd, ppid, uid, state)


def _alive(identity: ProcessIdentity) -> bool:
    return identity.state not in {"Z", "X", "x"}


def _safe(identity: ProcessIdentity) -> None:
    if identity.pid in {1, os.getpid()} or identity.uid != os.geteuid():
        raise _deny()


def _same(expected: ProcessIdentity, current: ProcessIdentity) -> None:
    if (current.pid, current.start_ticks, current.uid) != (
        expected.pid, expected.start_ticks, expected.uid
    ):
        raise _deny()
    _safe(current)


def _workspace(identity: ProcessIdentity, workspace: Path | None) -> None:
    if workspace is None:
        return
    try:
        root = Path(workspace).resolve(strict=True)
        if identity.cwd is None or not identity.cwd.is_relative_to(root):
            raise _deny()
    except OSError as exc:
        raise _deny() from exc


def _pidfd_open(pid: int) -> int:
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    # Some Linux Python builds omit the wrapper although libc/kernel support it.
    libc = ctypes.CDLL(None, use_errno=True)
    opener = getattr(libc, "pidfd_open", None)
    if opener is None:
        raise _unconfirmed()
    opener.argtypes = (ctypes.c_int, ctypes.c_uint)
    opener.restype = ctypes.c_int
    fd = opener(pid, 0)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    os.set_inheritable(fd, False)
    return fd


def capture_owned_session(pid: int, *, workspace: Path | None = None) -> ProcessSession | None:
    """Retain an immediately launched dedicated session; caller must close token.

    The pidfd refers to the original kernel task, not a later task reusing its
    numeric PID. Surviving session members also keep their SID allocated.
    """
    leader = capture_process(pid)
    if leader is None:
        return None
    _safe(leader)
    _workspace(leader, workspace)
    if not _alive(leader) or leader.session != pid or leader.pgid != pid:
        raise _deny()
    if leader.session == os.getsid(0):
        raise _deny()
    try:
        fd = _pidfd_open(pid)
    except ProcessLookupError:
        return None
    except OSError as exc:
        raise _unconfirmed() from exc
    try:
        current = capture_process(pid)
        if current is None:
            os.close(fd)
            return None
        _same(leader, current)
        if (current.session, current.pgid) != (pid, pid):
            raise _deny()
        return ProcessSession(leader, Path(workspace).resolve() if workspace is not None else None, fd)
    except BaseException:
        os.close(fd)
        raise


def _session_tree(session: ProcessSession, pid: int) -> dict[int, ProcessIdentity]:
    leader = session.leader
    _safe(leader)
    if leader.pid != pid or leader.session != pid or leader.pgid != pid or session.pidfd < 0:
        raise _deny()
    try:
        os.fstat(session.pidfd)
    except OSError as exc:
        raise _deny() from exc
    snapshot = _snapshot()
    current = snapshot.get(pid)
    if current is not None:
        _same(leader, current)
        if current.session != pid:
            raise _deny()
    owned = {}
    for member in snapshot.values():
        if member.session != pid:
            continue
        _safe(member)
        if member.start_ticks < leader.start_ticks:
            raise _deny()
        owned[member.pid] = member
    return owned


def _snapshot() -> dict[int, ProcessIdentity]:
    try:
        pids = [int(path.name) for path in Path("/proc").iterdir() if path.name.isdecimal()]
    except OSError as exc:
        raise _unconfirmed() from exc
    result = {}
    for pid in pids:
        identity = capture_process(pid)
        if identity is not None:
            result[pid] = identity
    return result


def _tree(root: ProcessIdentity, snapshot: dict[int, ProcessIdentity]) -> dict[int, ProcessIdentity]:
    current = snapshot.get(root.pid)
    if current is None:
        raise _unconfirmed()
    _same(root, current)
    children: dict[int, list[ProcessIdentity]] = {}
    for identity in snapshot.values():
        children.setdefault(identity.ppid, []).append(identity)
    owned = {root.pid: root}
    todo = [root]
    while todo:
        parent = todo.pop()
        for child in children.get(parent.pid, []):
            if child.pid in owned or child.start_ticks < parent.start_ticks:
                raise _deny()
            _safe(child)
            # Pin each direct edge while both identities are still observable.
            current_child = capture_process(child.pid)
            if current_child is None:
                continue
            _same(child, current_child)
            if current_child.ppid != parent.pid:
                raise _deny()
            current_parent = capture_process(parent.pid)
            if current_parent is None:
                raise _unconfirmed()
            _same(parent, current_parent)
            owned[child.pid] = current_child
            todo.append(current_child)
    return owned


def _group(
    pgid: int, owned: dict[int, ProcessIdentity], snapshot: dict[int, ProcessIdentity]
) -> ProcessGroup | None:
    if pgid <= 1 or pgid == os.getpgrp():
        return None
    leader = owned.get(pgid)
    if leader is None or leader.pgid != pgid:
        return None
    members = tuple(identity for identity in snapshot.values() if identity.pgid == pgid)
    if not members:
        return None
    for member in members:
        expected = owned.get(member.pid)
        if expected is None:
            raise _MembershipChanged()
        _same(expected, member)
        if member.session != leader.session:
            raise _deny()
    return ProcessGroup(leader, members)


def capture_owned_group(
    pid: int, *, workspace: Path | None = None, ancestor: int | None = None
) -> ProcessGroup | None:
    """Capture a group only when every member belongs to the selected ancestry."""
    target = capture_process(pid)
    if target is None:
        return None
    _safe(target)
    _workspace(target, workspace)
    root = capture_process(ancestor) if ancestor is not None else target
    if root is None:
        raise _deny()
    _safe(root)
    snapshot = _snapshot()
    owned = _tree(root, snapshot)
    if target.pid not in owned:
        raise _deny()
    _same(target, owned[target.pid])
    return _group(target.pgid, owned, snapshot)


def _signal_process(expected: ProcessIdentity, signum: int) -> bool:
    _safe(expected)
    current = capture_process(expected.pid)
    if current is None:
        return False
    _same(expected, current)
    if not _alive(current):
        return False
    fd = None
    try:
        # pidfd pins the kernel task across the final identity check and signal.
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            fd = os.pidfd_open(expected.pid)
        current = capture_process(expected.pid)
        if current is None:
            return False
        _same(expected, current)
        if not _alive(current):
            return False
        if fd is not None:
            signal.pidfd_send_signal(fd, signum)
        else:
            os.kill(expected.pid, signum)
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        raise _unconfirmed() from exc
    finally:
        if fd is not None:
            os.close(fd)


def signal_owned_group(group: ProcessGroup, signum: int) -> bool:
    """Revalidate leader and ALL current members before killpg.

    A missing/zombie leader cannot authenticate a process group. In that case
    only the individually pinned recorded members are signaled, never killpg.
    New or replaced members fail closed instead of falling back to broader kills.
    """
    _safe(group.leader)
    if group.pgid <= 1 or group.pgid == os.getpgrp():
        raise _deny()
    recorded = {member.pid: member for member in group.members}
    recorded_leader = recorded.get(group.leader.pid)
    if recorded_leader is None:
        raise _deny()
    _same(group.leader, recorded_leader)
    snapshot = _snapshot()
    leader = snapshot.get(group.leader.pid)
    if leader is not None:
        _same(group.leader, leader)
        if (leader.pgid, leader.session) != (group.pgid, group.leader.session):
            raise _deny()
    current_members = [item for item in snapshot.values() if item.pgid == group.pgid]
    for member in current_members:
        expected = recorded.get(member.pid)
        if expected is None:
            raise _MembershipChanged()
        _same(expected, member)
        if member.session != group.leader.session:
            raise _deny()
    if leader is None or not _alive(leader):
        sent = False
        for member in group.members:
            sent = _signal_process(member, signum) or sent
        return sent
    if not any(_alive(item) for item in current_members):
        return False
    # Last leader check after enumeration, immediately before the group syscall.
    last = capture_process(group.leader.pid)
    if last is None or not _alive(last):
        return any([_signal_process(member, signum) for member in group.members])
    _same(group.leader, last)
    if (last.pgid, last.session) != (group.pgid, group.leader.session):
        raise _deny()
    try:
        os.killpg(group.pgid, signum)
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        raise _unconfirmed() from exc


def _remaining(owned: dict[int, ProcessIdentity]) -> list[int]:
    pending = []
    for pid, expected in owned.items():
        current = capture_process(pid)
        if current is None:
            continue
        # Reused PIDs are not our survivors and must never receive a signal.
        if current.start_ticks != expected.start_ticks:
            continue
        _same(expected, current)
        if _alive(current):
            pending.append(pid)
    return sorted(pending)


def _wait(owned: dict[int, ProcessIdentity], seconds: float) -> list[int]:
    deadline = time.monotonic() + seconds
    while True:
        pending = _remaining(owned)
        if not pending or time.monotonic() >= deadline:
            return pending
        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))


def terminate_tree(
    pid: int,
    expected_start_ticks: int | None = None,
    target_pid: int | None = None,
    workspace: Path | None = None,
    grace_seconds: float = 1.0,
    session: ProcessSession | None = None,
) -> dict:
    """Pin an exact launcher tree, TERM, then KILL only its pinned survivors.

    Returns ``{confirmed: bool, signaled: list[int], pending: list[int]}``.
    Zombies count as terminated; the caller remains responsible for wait() on
    its own child. Ownership/identity mismatch raises GuardViolation, with no
    alternative PID discovery or broader signaling fallback.
    """
    if not math.isfinite(grace_seconds) or grace_seconds < 0:
        raise _unconfirmed()
    launcher = capture_process(pid)
    if session is not None:
        if expected_start_ticks is not None and session.leader.start_ticks != expected_start_ticks:
            raise _deny()
        owned = _session_tree(session, pid)
        if workspace is not None and session.workspace != Path(workspace).resolve():
            raise _deny()
        if launcher is not None and _alive(launcher):
            # Also retain ordinary descendants that moved to another session
            # while their direct ancestry is still observable.
            owned.update(_tree(launcher, _snapshot()))
        launcher = session.leader
        snapshot = _snapshot()
    else:
        if launcher is None:
            if target_pid is not None and capture_process(target_pid) is not None:
                raise _deny()
            return {"confirmed": False, "signaled": [], "pending": [pid]}
        _safe(launcher)
        if expected_start_ticks is not None and launcher.start_ticks != expected_start_ticks:
            raise _deny()
        if _alive(launcher):
            _workspace(launcher, workspace)
        snapshot = _snapshot()
        owned = _tree(launcher, snapshot)
    target = owned.get(target_pid) if target_pid is not None else None
    if target_pid is not None:
        if target is None:
            # A vanished receipt is harmless; a live foreign target is not.
            if capture_process(target_pid) is not None:
                raise _deny()
        else:
            _workspace(target, workspace)
    # Finish ownership checks before signaling. A membership change never
    # licenses killpg; individually pinned processes remain independently safe.
    signaled: set[int] = set()
    for signum in (signal.SIGTERM, signal.SIGKILL):
        if session is not None:
            owned.update(_session_tree(session, pid))
        snapshot = _snapshot()
        groups = []
        group_ids = [target.pgid] if target is not None else []
        if launcher.session == launcher.pid and launcher.session != os.getsid(0):
            group_ids.append(launcher.pgid)
        for pgid in dict.fromkeys(group_ids):
            try:
                group = _group(pgid, owned, snapshot)
            except _MembershipChanged:
                continue
            if group is not None:
                groups.append(group)
        pending = set(_remaining(owned))
        if not pending:
            break
        covered: set[int] = set()
        for group in groups:
            if not any(member.pid in pending for member in group.members):
                continue
            try:
                sent = signal_owned_group(group, signum)
            except _MembershipChanged:
                continue  # Only the already-pinned individuals are authorized.
            if sent:
                signaled.update(member.pid for member in group.members if member.pid in pending)
            covered.update(member.pid for member in group.members)
        # Descendants first, launcher last; pinning happened before any TERM.
        for identity in reversed(tuple(owned.values())):
            if identity.pid in pending and identity.pid not in covered:
                if _signal_process(identity, signum):
                    signaled.add(identity.pid)
        pending = set(_wait(owned, grace_seconds if signum == signal.SIGTERM else 0.25))
        if not pending:
            break
    pending_list = _remaining(owned)
    return {"confirmed": not pending_list, "signaled": sorted(signaled), "pending": pending_list}


def terminate_owned(
    launcher_pid: int,
    *,
    expected_start_ticks: int | None = None,
    target_pid: int | None = None,
    workspace: Path | None = None,
    grace_seconds: float = 1.0,
    session: ProcessSession | None = None,
) -> dict:
    """Named launcher API for namespace-wrapper callers."""
    return terminate_tree(
        launcher_pid, expected_start_ticks=expected_start_ticks, target_pid=target_pid,
        workspace=workspace, grace_seconds=grace_seconds, session=session,
    )
