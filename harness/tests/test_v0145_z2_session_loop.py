"""0.1.4.5 Z2-SESSION-LOOP: приватные файлы сессии, отказы пола в non-interactive,
факты summary card, единый источник предупреждения о повторах, дефолт skills.root."""

from __future__ import annotations

import builtins
import fcntl
import io
import json
import os
import stat
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.cli import main
from sqwidix.config import Config, ConfigError, SkillsConfig
from sqwidix.handoff import HandoffBusy
from sqwidix.jev import JevLog
from sqwidix.limits import Limits, child_limits
from sqwidix.loop import Deps, resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.session import Session, SessionError, harden_session_dir


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _tree_entries(root: Path) -> list[Path]:
    found = {root}
    for base, dirs, files in os.walk(root, followlinks=False):
        current = Path(base)
        found.add(current)
        for name in dirs + files:
            found.add(current / name)
    return sorted(found)


def _set_legacy_modes(root: Path) -> None:
    for path in _tree_entries(root):
        st = os.lstat(path)
        if stat.S_ISDIR(st.st_mode):
            os.chmod(path, 0o755)
        elif stat.S_ISREG(st.st_mode):
            os.chmod(path, 0o644)


def _nonprivate_count(root: Path) -> int:
    count = 0
    for path in _tree_entries(root):
        st = os.lstat(path)
        if (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)) and stat.S_IMODE(st.st_mode) & 0o077:
            count += 1
    return count


def _assert_private_tree(root: Path) -> None:
    for path in _tree_entries(root):
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            continue
        if stat.S_ISDIR(st.st_mode):
            assert _mode(path) == 0o700, path
        elif stat.S_ISREG(st.st_mode):
            assert _mode(path) == 0o600, path


def _track_outside_access(monkeypatch, outside_path: Path) -> list[str]:
    """Record successful open/openat calls whose target resolves to `outside_path`."""
    outside_real = os.path.realpath(outside_path)
    real_builtins_open = builtins.open
    real_io_open = io.open
    real_os_open = os.open
    accessed: list[str] = []

    def resolve_candidate(file, dir_fd=None) -> str | None:
        if isinstance(file, int):
            return None
        try:
            raw = os.fspath(file)
        except TypeError:
            return None
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not os.path.isabs(raw) and dir_fd is not None and dir_fd >= 0:
            try:
                raw = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), raw)
            except OSError:
                return None
        try:
            return os.path.realpath(raw)
        except OSError:
            return None

    def tracking_builtins_open(file, *args, **kwargs):
        candidate = resolve_candidate(file)
        fh = real_builtins_open(file, *args, **kwargs)
        if candidate == outside_real:
            accessed.append(f"open:{file}")
        return fh

    def tracking_io_open(file, *args, **kwargs):
        candidate = resolve_candidate(file)
        fh = real_io_open(file, *args, **kwargs)
        if candidate == outside_real:
            accessed.append(f"io.open:{file}")
        return fh

    def tracking_os_open(path, flags, mode=0o777, *, dir_fd=None):
        candidate = resolve_candidate(path, dir_fd)
        fd = real_os_open(path, flags, mode, dir_fd=dir_fd)
        if candidate == outside_real:
            accessed.append(f"os.open:{path}")
        return fd

    monkeypatch.setattr(builtins, "open", tracking_builtins_open)
    monkeypatch.setattr(io, "open", tracking_io_open)
    monkeypatch.setattr(os, "open", tracking_os_open)
    return accessed


def _partial_session(tmp_path: Path, sid: str):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    deps, _ = make_deps(FakeModel([act("write", path="once.txt", content="v1\n"), ModelError("обрыв")]),
                        FakeBridge())
    report = run_task(cfg, deps, "t", sid)
    assert report.stop_reason == "model_error"
    return cfg, Path(cfg.session.dir) / sid


def _rows(cfg, sid: str, kind: str | None = None) -> list[dict]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return rows if kind is None else [row for row in rows if row.get("kind") == kind]


def _workspace(cfg) -> Path:
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _seen(model: FakeModel, needle: str) -> int:
    """Сколько раз текст попал в контекст модели как отдельное сообщение (по последнему вызову)."""
    if not model.calls:
        return 0
    return sum(needle in str(m.get("content", "")) for m in model.calls[-1])


# --- W045-03: права файлов и каталогов сессии ------------------------------------------------

def test_new_session_files_are_0600_and_dirs_0700(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        act("write", path="hello.py", content="def add(a, b):\n    return a - b\n"),
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "fix add", "perm")
    assert report.stop_reason == "finish"
    sdir = Path(cfg.session.dir) / "perm"
    assert _mode(Path(cfg.session.dir)) == 0o700
    seen_files = set()
    for root, _dirs, files in os.walk(sdir):
        assert _mode(Path(root)) == 0o700, root
        for name in files:
            path = Path(root) / name
            if path.is_symlink():
                continue
            seen_files.add(path.relative_to(sdir).as_posix())
            assert _mode(path) == 0o600, (path, oct(_mode(path)))
    assert {"session.jsonl", "transcript.jsonl", "writes.jsonl", "summary-card.json"} <= seen_files
    assert (sdir / "versions").is_dir() and (sdir / "artifacts").is_dir()


def test_jev_log_is_created_0600_and_refuses_symlink(tmp_path):
    path = tmp_path / "s" / "jev.log"
    log = JevLog(path)
    log.write({"event": "x"})
    assert _mode(path) == 0o600 and _mode(path.parent) == 0o700
    target = tmp_path / "victim.txt"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "s" / "link.log"
    link.symlink_to(target)
    with pytest.raises(OSError):
        JevLog(link).write({"event": "y"})
    assert target.read_text(encoding="utf-8") == "keep"


def test_session_journal_append_does_not_follow_symlink(tmp_path):
    session = Session(tmp_path / "sessions", "s1").create()
    target = tmp_path / "victim.txt"
    target.write_text("keep", encoding="utf-8")
    (session.dir / "transcript.jsonl").symlink_to(target)
    with pytest.raises(OSError):
        session.append_transcript({"role": "x", "content": "y"})
    assert target.read_text(encoding="utf-8") == "keep"


def _private_journal_fixture(tmp_path: Path, sid: str, initial: bytes | None):
    base = tmp_path / "sessions"
    base.mkdir(mode=0o700)
    os.chmod(base, 0o700)
    sdir = base / sid
    sdir.mkdir(mode=0o700)
    os.chmod(sdir, 0o700)
    journal = sdir / "session.jsonl"
    if initial is not None:
        journal.write_bytes(initial)
        os.chmod(journal, 0o600)
    return base, sdir, journal


def test_session_journal_append_separates_valid_no_lf_tail_and_keeps_seq(tmp_path):
    first = b'{"kind":"start","task":"old"}'
    base, sdir, journal = _private_journal_fixture(tmp_path, "tail-valid", first)
    transcript = sdir / "transcript.jsonl"
    transcript.write_bytes(b'{"role":"user","content":"old"}')
    os.chmod(transcript, 0o600)

    session = Session(base, "tail-valid")
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1, "action": "read", "note": "next"})
    raw = journal.read_bytes()
    assert raw.startswith(first + b"\n")
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and len(lines) == 3
    assert json.loads(lines[0].decode("utf-8")) == {"kind": "start", "task": "old"}
    assert json.loads(lines[1].decode("utf-8"))["note"] == "next"
    assert seen == [2]
    assert _mode(journal) == 0o600 and _mode(sdir) == 0o700

    session.append_transcript({"role": "assistant", "content": "reply"})
    tlines = transcript.read_bytes().split(b"\n")
    assert tlines[-1] == b"" and len(tlines) == 3
    assert json.loads(tlines[0].decode("utf-8")) == {"role": "user", "content": "old"}
    assert json.loads(tlines[1].decode("utf-8")) == {"role": "assistant", "content": "reply"}
    assert _mode(transcript) == 0o600


def test_session_journal_append_keeps_torn_corrupt_tail_and_separates_new_row(tmp_path):
    before = b'{"kind":"start","task":"safe"}\n{"kind":"step","task":"TORN_TAIL'
    base, sdir, journal = _private_journal_fixture(tmp_path, "torn-tail", before)
    synth_key = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
    session = Session(base, "torn-tail")
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1,
                         "note": "Authorization: Bearer " + synth_key})
    raw = journal.read_bytes()
    assert raw.startswith(before + b"\n") and raw[:len(before)] == before
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and len(lines) == 4
    assert lines[0] == b'{"kind":"start","task":"safe"}'
    assert lines[1] == b'{"kind":"step","task":"TORN_TAIL'
    with pytest.raises(ValueError):
        json.loads(lines[1].decode("utf-8"))
    row = json.loads(lines[2].decode("utf-8"))
    assert row["kind"] == "step" and row["note"].endswith("[секрет вырезан]")
    assert synth_key not in raw.decode("utf-8")
    assert seen == [3]
    assert _mode(journal) == 0o600 and _mode(sdir) == 0o700


@pytest.mark.parametrize("initial", [None, b"", b'{"kind":"start","task":"ok"}\n'])
def test_session_journal_append_does_not_prepend_lf_when_missing_empty_or_terminated(tmp_path, initial):
    base, sdir, journal = _private_journal_fixture(tmp_path, "plain", initial)
    session = Session(base, "plain")
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1, "action": "read"})
    raw = journal.read_bytes()
    assert not raw.startswith(b"\n")
    if initial:
        assert raw.startswith(initial)
    old_lines = 0 if not initial else initial.count(b"\n") + (0 if initial.endswith(b"\n") else 1)
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and len(lines) - 1 == old_lines + 1 and b"" not in lines[:-1]
    assert json.loads(lines[-2].decode("utf-8"))["kind"] == "step"
    assert seen == [old_lines + 1]
    assert _mode(journal) == 0o600 and _mode(sdir) == 0o700


def test_missing_session_journal_is_allowed_and_starts_at_seq_one(tmp_path):
    base, _sdir, journal = _private_journal_fixture(tmp_path, "missing-journal", None)
    assert not journal.exists()
    session = Session(base, "missing-journal")
    assert session._observed_seq == 0
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1, "action": "read"})
    assert seen == [1]
    assert len(journal.read_text(encoding="utf-8").splitlines()) == 1
    assert _mode(journal) == 0o600


def test_session_construction_fails_closed_on_unreadable_journal(tmp_path):
    prior = (b'{"kind":"start","task":"legacy"}\n'
             b'{"kind":"step","agent":"root","step":1,"action":"read"}\n'
             b'{"kind":"step","agent":"root","step":2,"action":"read"}\n')
    base, _sdir, journal = _private_journal_fixture(tmp_path, "unreadable", prior)
    before = journal.read_bytes()
    original_mode = _mode(journal)
    os.chmod(journal, 0o200)
    result: Session | None = None
    failure: BaseException | None = None
    try:
        try:
            result = Session(base, "unreadable")
        except BaseException as exc:  # noqa: BLE001 — фиксируем фактическое поведение для red-before
            failure = exc
    finally:
        os.chmod(journal, original_mode)
    if failure is None:
        # Baseline молча трактует нечитаемый журнал как пустой и сбрасывает seq в 0.
        assert result is not None and result._observed_seq == 0
        assert journal.read_bytes() == before
        pytest.fail("Session() silently reset _observed_seq to 0 on an unreadable session.jsonl")
    assert isinstance(failure, SessionError), f"unexpected exception: {failure!r}"
    assert isinstance(failure.__cause__, OSError)
    assert journal.read_bytes() == before
    # После восстановления доступа обычная сессия продолжает физическую нумерацию.
    session = Session(base, "unreadable")
    assert session._observed_seq == 3
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1, "action": "read"})
    assert seen == [4]
    assert len(journal.read_bytes().splitlines()) == 4


def test_session_construction_fails_closed_on_mid_read_oserror(tmp_path, monkeypatch):
    prior = (b'{"kind":"start","task":"legacy"}\n'
             b'{"kind":"step","agent":"root","step":1,"action":"read"}\n')
    base, _sdir, journal = _private_journal_fixture(tmp_path, "mid-read", prior)
    before = journal.read_bytes()
    journal_real = os.path.realpath(journal)
    real_open = builtins.open
    real_os_open = os.open
    real_os_read = os.read
    real_os_close = os.close
    watched_fds: set[int] = set()
    os_reads: dict[int, int] = {}

    def same_journal(file, dir_fd=None) -> bool:
        try:
            raw = os.fspath(file)
        except TypeError:
            return False
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not os.path.isabs(raw) and dir_fd is not None and dir_fd >= 0:
            try:
                raw = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), raw)
            except OSError:
                return False
        try:
            return os.path.realpath(raw) == journal_real
        except OSError:
            return False

    class FailingReader:
        def __init__(self, fh):
            self._fh = fh
            self._yielded = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            self._fh.close()
            return False

        def __iter__(self):
            return self

        def __next__(self):
            if self._yielded >= 1:
                raise OSError("simulated mid-read I/O error")
            self._yielded += 1
            return next(self._fh)

        def readline(self, *args, **kwargs):
            if self._yielded >= 1:
                raise OSError("simulated mid-read I/O error")
            self._yielded += 1
            return self._fh.readline(*args, **kwargs)

        def read(self, *args, **kwargs):
            raise OSError("simulated mid-read I/O error")

        def __getattr__(self, name):
            return getattr(self._fh, name)

    def flaky_open(file, mode="r", *args, **kwargs):
        fh = real_open(file, mode, *args, **kwargs)
        if same_journal(file) and "r" in mode and "b" in mode:
            return FailingReader(fh)
        return fh

    def flaky_os_open(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_os_open(path, flags, mode, dir_fd=dir_fd)
        if same_journal(path, dir_fd):
            watched_fds.add(fd)
            os_reads[fd] = 0
        return fd

    def flaky_os_read(fd, n):
        if fd in watched_fds:
            if os_reads[fd] >= 1:
                raise OSError("simulated mid-read I/O error")
            data = real_os_read(fd, n)
            os_reads[fd] += 1
            return data
        return real_os_read(fd, n)

    def flaky_os_close(fd):
        watched_fds.discard(fd)
        os_reads.pop(fd, None)
        return real_os_close(fd)

    result: Session | None = None
    failure: BaseException | None = None
    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", flaky_open)
        patch.setattr("io.open", flaky_open)
        patch.setattr("os.open", flaky_os_open)
        patch.setattr("os.read", flaky_os_read)
        patch.setattr("os.close", flaky_os_close)
        try:
            result = Session(base, "mid-read")
        except BaseException as exc:  # noqa: BLE001 — фиксируем фактическое поведение для red-before
            failure = exc
    if failure is None:
        assert result is not None and result._observed_seq == 0
        assert journal.read_bytes() == before
        pytest.fail("Session() silently reset _observed_seq to 0 on a mid-read OSError")
    assert isinstance(failure, SessionError), f"unexpected exception: {failure!r}"
    assert isinstance(failure.__cause__, OSError)
    assert journal.read_bytes() == before
    # Контроль после восстановления: журнал снова читается и продолжает нумерацию.
    recovered = Session(base, "mid-read")
    assert recovered._observed_seq == 2


def test_readable_journal_counts_physical_lines_including_torn_rows(tmp_path):
    first = b'{"kind":"start","task":"legacy"}'
    torn = b'{"kind":"step","task":"TORN'
    third = b'{"kind":"step","agent":"root","step":1,"action":"read"}'
    initial = first + b"\n" + torn + b"\n" + third + b"\n"
    base, sdir, journal = _private_journal_fixture(tmp_path, "physical", initial)
    session = Session(base, "physical")
    assert session._observed_seq == 3
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1, "action": "read"})
    raw = journal.read_bytes()
    assert seen == [4]
    assert raw.startswith(initial)
    assert len(raw.split(b"\n")) - 1 == 4 and raw.endswith(b"\n")
    lines = raw.split(b"\n")
    assert lines[1] == torn
    with pytest.raises(ValueError):
        json.loads(lines[1].decode("utf-8"))
    assert json.loads(lines[3].decode("utf-8"))["kind"] == "step"
    assert _mode(journal) == 0o600 and _mode(sdir) == 0o700


def test_session_construction_rejects_final_journal_symlink_swap_after_validate(tmp_path, monkeypatch):
    from sqwidix import session as session_module

    inside = b'{"kind":"start","task":"inside"}\n'
    base, sdir, journal = _private_journal_fixture(tmp_path, "swap-journal", inside)
    outside = tmp_path / "outside-journal.jsonl"
    outside_bytes = b"".join(f'{{"kind":"outside","n":{n}}}\n'.encode() for n in range(1, 8))
    outside.write_bytes(outside_bytes)
    os.chmod(outside, 0o600)
    real_validate = session_module.validate_session_path

    def swap_after_validation(base_dir, session_id):
        path = real_validate(base_dir, session_id)
        current = path / "session.jsonl"
        current.rename(path / "session.jsonl.orig")
        current.symlink_to(outside)
        return path

    result: Session | None = None
    failure: BaseException | None = None
    with monkeypatch.context() as patch:
        patch.setattr(session_module, "validate_session_path", swap_after_validation)
        accessed = _track_outside_access(patch, outside)
        try:
            result = Session(base, "swap-journal")
        except BaseException as exc:  # noqa: BLE001 — фиксируем фактическое поведение для red-before
            failure = exc
    observed = getattr(result, "_observed_seq", None)
    assert failure is not None, (
        f"Session() followed session.jsonl symlink created after validate_session_path; observed_seq={observed}"
    )
    assert isinstance(failure, SessionError), f"unexpected exception: {failure!r}"
    assert accessed == [], f"Session() opened outside journal via {accessed!r}"
    assert outside.read_bytes() == outside_bytes
    assert _mode(outside) == 0o600
    assert (sdir / "session.jsonl.orig").read_bytes() == inside


def test_session_construction_rejects_session_dir_symlink_swap_after_validate(tmp_path, monkeypatch):
    from sqwidix import session as session_module

    inside = b'{"kind":"start","task":"inside"}\n'
    base, sdir, journal = _private_journal_fixture(tmp_path, "swap-dir", inside)
    outside_dir = tmp_path / "outside-session"
    outside_dir.mkdir(mode=0o700)
    os.chmod(outside_dir, 0o700)
    outside_journal = outside_dir / "session.jsonl"
    outside_bytes = b"".join(f'{{"kind":"outside","n":{n}}}\n'.encode() for n in range(1, 5))
    outside_journal.write_bytes(outside_bytes)
    os.chmod(outside_journal, 0o600)
    moved_original = tmp_path / "moved-original-session"
    real_validate = session_module.validate_session_path

    def swap_dir_after_validation(base_dir, session_id):
        path = real_validate(base_dir, session_id)
        path.rename(moved_original)
        (Path(base_dir) / session_id).symlink_to(outside_dir)
        return path

    result: Session | None = None
    failure: BaseException | None = None
    with monkeypatch.context() as patch:
        patch.setattr(session_module, "validate_session_path", swap_dir_after_validation)
        accessed = _track_outside_access(patch, outside_journal)
        try:
            result = Session(base, "swap-dir")
        except BaseException as exc:  # noqa: BLE001 — фиксируем фактическое поведение для red-before
            failure = exc
    observed = getattr(result, "_observed_seq", None)
    assert failure is not None, (
        f"Session() followed symlinked session directory created after validate_session_path; observed_seq={observed}"
    )
    assert isinstance(failure, SessionError), f"unexpected exception: {failure!r}"
    assert accessed == [], f"Session() opened outside session journal via {accessed!r}"
    assert outside_journal.read_bytes() == outside_bytes
    assert (moved_original / "session.jsonl").read_bytes() == inside
    assert os.path.islink(base / "swap-dir")


@pytest.mark.parametrize(
    ("name", "initial", "expected"),
    [
        ("torn-no-lf-with-blank", b'{"kind":"start","task":"one"}\n\n{"kind":"torn","task":"half', 3),
        ("crlf-torn", b'{"kind":"start","task":"one"}\r\n{"kind":"step"}\r\n{"kind":"torn"', 3),
        ("crlf-blank-no-lf", b'{"kind":"start"}\r\n\r\n{"kind":"torn"', 3),
        ("three-no-final-lf", b'{"a":1}\n{"b":2}\n{"c":3}', 3),
        ("blank-ended", b'{"a":1}\n\n{"b":2}\n', 3),
        ("empty", b"", 0),
    ],
)
def test_session_construction_physical_line_count_matches_binary_line_iteration(tmp_path, name, initial, expected):
    assert sum(1 for _ in io.BytesIO(initial)) == expected
    base, sdir, journal = _private_journal_fixture(tmp_path, f"physical-{name}", initial)
    session = Session(base, f"physical-{name}")
    assert session._observed_seq == expected
    seen: list[int] = []
    session.observer = lambda seq, kind, text: seen.append(seq)
    session.append_step({"kind": "step", "agent": "root", "step": 1, "action": "read"})
    raw = journal.read_bytes()
    assert raw.startswith(initial)
    assert raw.endswith(b"\n")
    assert raw.count(b"\n") == expected + 1
    assert seen == [expected + 1]
    assert _mode(journal) == 0o600 and _mode(sdir) == 0o700


def test_large_readable_journal_counts_physical_lines_beyond_16mib(tmp_path):
    row = b'{"kind":"step","pad":"' + (b"\xff" * (1024 * 1024)) + b'"}\n'
    lines = 17
    initial = row * lines
    assert len(initial) > 16 * 1024 * 1024
    assert initial.count(b"\n") == lines
    base, sdir, journal = _private_journal_fixture(tmp_path, "large-journal", initial)
    started = time.perf_counter()
    session = Session(base, "large-journal")
    elapsed = time.perf_counter() - started
    print(f"large journal bytes={len(initial)} lines={lines} elapsed={elapsed:.3f}s")
    assert session._observed_seq == lines
    assert journal.stat().st_size == len(initial)


def test_read_checkpoint_rejects_checkpoint_symlink_swapped_to_outside(tmp_path, monkeypatch):
    base, sdir, _journal = _private_journal_fixture(
        tmp_path, "swap-checkpoint", b'{"kind":"start","task":"inside"}\n'
    )
    inside = {"version": 3, "messages": [{"role": "user", "content": "inside"}]}
    checkpoint = sdir / "checkpoint.json"
    checkpoint.write_text(json.dumps(inside), encoding="utf-8")
    os.chmod(checkpoint, 0o600)
    session = Session(base, "swap-checkpoint")
    assert session.read_checkpoint() == inside

    outside = tmp_path / "outside-checkpoint.json"
    outside_data = {"version": 3, "messages": [{"role": "user", "content": "OUTSIDE_MARKER"}]}
    outside.write_text(json.dumps(outside_data), encoding="utf-8")
    os.chmod(outside, 0o600)
    outside_before = outside.read_bytes()
    checkpoint.unlink()
    checkpoint.symlink_to(outside)

    result: dict | None = None
    failure: BaseException | None = None
    with monkeypatch.context() as patch:
        accessed = _track_outside_access(patch, outside)
        try:
            result = session.read_checkpoint()
        except BaseException as exc:  # noqa: BLE001 — фиксируем фактическое поведение для red-before
            failure = exc
    assert failure is not None, (
        f"read_checkpoint() followed swapped session checkpoint symlink and returned {result!r}"
    )
    assert isinstance(failure, SessionError), f"unexpected exception: {failure!r}"
    assert accessed == [], f"read_checkpoint() opened outside marker via {accessed!r}"
    assert outside.read_bytes() == outside_before
    assert _mode(outside) == 0o600


def test_resume_hardens_old_session_and_journals_one_event(tmp_path):
    cfg, sdir = _partial_session(tmp_path, "old")
    (sdir / "legacy.txt").write_text("old\n", encoding="utf-8")
    (sdir / "artifacts").mkdir(exist_ok=True)
    (sdir / "artifacts" / "legacy.txt").write_text("old\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    os.chmod(outside, 0o644)
    (sdir / "link.txt").symlink_to(outside)
    _set_legacy_modes(sdir)
    expected = _nonprivate_count(sdir)
    assert expected > 0

    # Реальный путь resume_task, а не прямой Session.create() из старого теста.
    deps1, _ = make_deps(FakeModel([ModelError("обрыв-2")]), FakeBridge())
    r1 = resume_task(cfg, deps1, "old")
    assert r1.stop_reason == "model_error"

    _assert_private_tree(sdir)
    assert _mode(outside) == 0o644  # симлинк не разыменовывается
    fixed = _rows(cfg, "old", "permissions_fixed")
    assert len(fixed) == 1 and fixed[0]["count"] == expected
    assert fixed[0]["file_mode"] == "0600" and fixed[0]["dir_mode"] == "0700"

    # Второй resume уже приватной сессии: исправлять нечего, событие не дублируется.
    deps2, _ = make_deps(FakeModel([act("finish", summary="готово")]), FakeBridge())
    r2 = resume_task(cfg, deps2, "old")
    assert r2.stop_reason == "finish"
    assert len(_rows(cfg, "old", "permissions_fixed")) == 1
    assert harden_session_dir(sdir) == 0
    assert _mode(outside) == 0o644


@pytest.mark.skipif(sys.platform == "win32", reason="проверка блокировки через fcntl")
def test_resume_busy_session_does_not_harden_or_journal_under_handoff_busy(tmp_path):
    cfg, sdir = _partial_session(tmp_path, "busy-old")
    (sdir / "legacy.txt").write_text("old\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    os.chmod(outside, 0o644)
    (sdir / "link.txt").symlink_to(outside)
    _set_legacy_modes(sdir)
    expected = _nonprivate_count(sdir)
    journal_before = (sdir / "session.jsonl").read_bytes()
    lock_path = sdir / ".handoff-run.lock"
    with lock_path.open("a+b") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(HandoffBusy, match="другим запуском"):
            resume_task(cfg, make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())[0],
                        "busy-old")

    # Не получивший claim resume не меняет права и журнал вообще.
    assert (sdir / "session.jsonl").read_bytes() == journal_before
    assert _rows(cfg, "busy-old", "permissions_fixed") == []
    assert _nonprivate_count(sdir) == expected
    assert _mode(sdir) == 0o755 and _mode(sdir / "legacy.txt") == 0o644
    assert _mode(outside) == 0o644

    # После освобождения сессии обычный resume чинит права ровно один раз.
    deps, _ = make_deps(FakeModel([act("finish", summary="готово")]), FakeBridge())
    report = resume_task(cfg, deps, "busy-old")
    assert report.stop_reason == "finish"
    fixed = _rows(cfg, "busy-old", "permissions_fixed")
    assert len(fixed) == 1 and fixed[0]["count"] == expected
    _assert_private_tree(sdir)
    assert _mode(outside) == 0o644


@pytest.mark.skipif(sys.platform == "win32", reason="проверка блокировки через fcntl")
def test_run_task_busy_session_does_not_harden_journal_or_create_dirs_under_handoff_busy(tmp_path):
    cfg = make_config(tmp_path)
    base = Path(cfg.session.dir)
    base.mkdir(parents=True, mode=0o755)
    os.chmod(base, 0o755)
    sdir = base / "busy-run"
    sdir.mkdir(mode=0o755)
    os.chmod(sdir, 0o755)
    journal = sdir / "session.jsonl"
    journal.write_text('{"kind":"start","task":"old"}\n', encoding="utf-8")
    os.chmod(journal, 0o644)
    legacy = sdir / "legacy.txt"
    legacy.write_text("old\n", encoding="utf-8")
    os.chmod(legacy, 0o644)
    snapshots = sdir / "snapshots"
    snapshots.mkdir(mode=0o755)
    os.chmod(snapshots, 0o755)
    snap_index = snapshots / "index.json"
    snap_index.write_text('{"v":1,"entries":[]}\n', encoding="utf-8")
    os.chmod(snap_index, 0o644)
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    os.chmod(outside, 0o644)
    (sdir / "link.txt").symlink_to(outside)
    journal_before = journal.read_bytes()
    snap_before = snap_index.read_bytes()
    lock_path = sdir / ".handoff-run.lock"
    with lock_path.open("a+b") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_before = lock_path.read_bytes()
        expected_nonprivate = _nonprivate_count(sdir)
        lock_mode = _mode(lock_path)
        with pytest.raises(HandoffBusy, match="другим запуском"):
            run_task(cfg, make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())[0],
                     "t", "busy-run")

    # Не получивший claim run не меняет права, журнал, снимки и не создаёт каталоги.
    assert journal.read_bytes() == journal_before
    assert snap_index.read_bytes() == snap_before
    assert _rows(cfg, "busy-run", "permissions_fixed") == []
    assert _nonprivate_count(sdir) == expected_nonprivate
    assert _mode(sdir) == 0o755 and _mode(journal) == 0o644 and _mode(legacy) == 0o644
    assert _mode(snapshots) == 0o755 and _mode(snap_index) == 0o644
    assert _mode(outside) == 0o644
    assert not (sdir / "artifacts").exists()
    assert lock_path.read_bytes() == lock_before and _mode(lock_path) == lock_mode

    # После освобождения сессии обычный claimed run создаёт/восстанавливает состояние.
    expected = _nonprivate_count(sdir)
    deps, _ = make_deps(FakeModel([act("finish", summary="готово")]), FakeBridge())
    report = run_task(cfg, deps, "t", "busy-run")
    assert report.stop_reason == "finish"
    fixed = _rows(cfg, "busy-run", "permissions_fixed")
    assert len(fixed) == 1 and fixed[0]["count"] == expected
    assert [row.get("kind") for row in _rows(cfg, "busy-run")].count("permissions_fixed") == 1
    assert (sdir / "artifacts").is_dir()
    _assert_private_tree(sdir)
    assert _mode(outside) == 0o644


@pytest.mark.skipif(sys.platform == "win32", reason="проверка блокировки через fcntl")
def test_run_task_busy_does_not_call_custom_session_create_before_claim(tmp_path):
    cfg = make_config(tmp_path)
    sdir = Path(cfg.session.dir) / "busy-factory"
    sdir.mkdir(parents=True)
    calls: list[tuple[Path, str] | str] = []

    class NoCreateOnBusy(Session):
        def create(self):
            calls.append("create")
            raise AssertionError("Session.create must run only after a successful claim")

    def factory(base, session_id):
        calls.append((Path(base), session_id))
        return NoCreateOnBusy(base, session_id)

    lock_path = sdir / ".handoff-run.lock"
    with lock_path.open("a+b") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(HandoffBusy, match="другим запуском"):
            run_task(cfg, make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge(),
                                    session_factory=factory)[0], "t", "busy-factory")
    assert calls == [(Path(cfg.session.dir), "busy-factory")]


def test_resume_task_does_not_journal_when_session_is_already_private(tmp_path):
    cfg, sdir = _partial_session(tmp_path, "already-private")
    deps, _ = make_deps(FakeModel([act("finish", summary="готово")]), FakeBridge())
    report = resume_task(cfg, deps, "already-private")
    assert report.stop_reason == "finish"
    assert _rows(cfg, "already-private", "permissions_fixed") == []
    _assert_private_tree(sdir)


def test_resume_task_keeps_custom_session_factory_without_create_and_hardens(tmp_path):
    cfg, sdir = _partial_session(tmp_path, "factory")
    (sdir / "legacy.txt").write_text("old\n", encoding="utf-8")
    _set_legacy_modes(sdir)
    expected = _nonprivate_count(sdir)
    calls: list[tuple[Path, str]] = []

    class NoCreateSession(Session):
        def create(self):
            raise AssertionError("resume_task must not call Session.create")

    def factory(base, session_id):
        calls.append((Path(base), session_id))
        return NoCreateSession(Path(base), session_id)

    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge(), session_factory=factory)
    report = resume_task(cfg, deps, "factory")
    assert report.stop_reason == "finish"
    assert calls == [(Path(cfg.session.dir), "factory")]
    fixed = _rows(cfg, "factory", "permissions_fixed")
    assert len(fixed) == 1 and fixed[0]["count"] == expected
    _assert_private_tree(sdir)


def test_cli_sessions_resume_offline_hardens_old_session(tmp_path):
    cfg, sdir = _partial_session(tmp_path, "cli-old")
    _set_legacy_modes(sdir)
    expected = _nonprivate_count(sdir)
    config = tmp_path / "profile.toml"
    config.write_text(
        f'[workspace]\nroot = "{tmp_path / "work"}"\n[session]\ndir = "{tmp_path / "sessions"}"\n',
        encoding="utf-8",
    )
    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["sessions", "resume", "--offline", "--json", "--config", str(config), "cli-old"],
        deps=Deps(FakeModel([act("finish", summary="ok")]), FakeBridge()),
        stdin=io.StringIO(), stdout=out, stderr=err, input_fn=lambda _prompt: "x",
    )
    assert code == 0, err.getvalue()
    fixed = _rows(cfg, "cli-old", "permissions_fixed")
    assert len(fixed) == 1 and fixed[0]["count"] == expected
    _assert_private_tree(sdir)


def test_init_local_creates_private_sessions_dir(tmp_path):
    from sqwidix.local_mode import init_local

    sessions = tmp_path / "proj" / ".harness" / "sessions"
    init_local(config_path=tmp_path / "proj" / "harness.toml", workspace=str(tmp_path / "proj" / "work"),
               sessions=str(sessions))
    assert _mode(sessions) == 0o700
    os.chmod(sessions, 0o755)
    init_local(config_path=tmp_path / "proj" / "harness.toml", workspace=str(tmp_path / "proj" / "work"),
               sessions=str(sessions))
    assert _mode(sessions) == 0o700


def test_harden_session_dir_repairs_legacy_snapshot_tree_to_depth_five(tmp_path):
    from sqwidix.simple_cycle import SimpleCycleHistory

    base = tmp_path / "sessions"
    base.mkdir(mode=0o700)
    os.chmod(base, 0o700)
    sdir = base / "legacy-deep"
    sdir.mkdir(mode=0o700)
    os.chmod(sdir, 0o700)
    legacy_files = {
        "session.jsonl": '{"kind":"start","task":"legacy"}\n',
        "transcript.jsonl": '{"role":"user","content":"legacy"}\n',
        "writes.jsonl": '{"rel":"old.txt","ts":1}\n',
        "summary-card.json": '{"version":1,"changes":[],"evidence":[]}\n',
        "checkpoint.json": '{"version":3,"messages":[]}\n',
        "checkpoints.jsonl": '{"kind":"write","write_seq":1}\n',
        "queries.jsonl": '{"messages":[]}\n',
    }
    for name, content in legacy_files.items():
        path = sdir / name
        path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)
    (sdir / "artifacts").mkdir(mode=0o700)
    os.chmod(sdir / "artifacts", 0o700)
    (sdir / "versions").mkdir(mode=0o700)
    os.chmod(sdir / "versions", 0o700)
    legacy_blob = sdir / "versions" / "legacy.blob"
    legacy_blob.write_bytes(b"legacy version blob\n")
    os.chmod(legacy_blob, 0o600)
    (sdir / "traces").mkdir(mode=0o700)
    os.chmod(sdir / "traces", 0o700)
    trace = sdir / "traces" / "trace.jsonl"
    trace.write_text('{"event":"legacy"}\n', encoding="utf-8")
    os.chmod(trace, 0o600)

    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "payload.txt").write_text("snapshot payload\n", encoding="utf-8")
    history = SimpleCycleHistory(sdir / "snapshots", workspace)
    entry = history.capture(0)
    assert entry is not None and entry.snapshot_id == "snap-000001"
    snap_dir = sdir / "snapshots" / "entries" / "snap-000001"
    manifest = snap_dir / "manifest.json"
    blobs_dir = snap_dir / "blobs"
    blob_files = sorted(blobs_dir.glob("*.blob"))
    assert manifest.is_file() and len(blob_files) == 1
    blob = blob_files[0]
    blob_before = blob.read_bytes()
    assert blob_before == b"snapshot payload\n"

    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    os.chmod(outside, 0o644)
    link = sdir / "link.txt"
    link.symlink_to(outside)
    fifo = sdir / "fifo.pipe"
    fifo_created = False
    if hasattr(os, "mkfifo"):
        try:
            os.mkfifo(fifo, 0o600)
            os.chmod(fifo, 0o644)
            fifo_created = True
        except OSError:
            pass

    _set_legacy_modes(sdir)
    expected = _nonprivate_count(sdir)
    assert expected == 20
    assert _mode(sdir) == 0o755 and _mode(snap_dir) == 0o755
    assert _mode(blobs_dir) == 0o755 and _mode(manifest) == 0o644
    assert _mode(blob) == 0o644
    fifo_mode = _mode(fifo) if fifo_created else None

    fixed = harden_session_dir(sdir)
    assert fixed == expected
    _assert_private_tree(sdir)
    assert _mode(sdir) == 0o700 and _mode(snap_dir) == 0o700
    assert _mode(blobs_dir) == 0o700 and _mode(manifest) == 0o600
    assert _mode(blob) == 0o600 and blob.read_bytes() == blob_before
    assert _nonprivate_count(sdir) == 0
    assert harden_session_dir(sdir) == 0
    assert stat.S_ISLNK(os.lstat(link).st_mode)
    assert outside.read_text(encoding="utf-8") == "outside"
    assert _mode(outside) == 0o644
    if fifo_created:
        assert stat.S_ISFIFO(os.lstat(fifo).st_mode)
        assert _mode(fifo) == fifo_mode == 0o644


# --- W045-05: отказ пола в --non-interactive -------------------------------------------------

def test_non_interactive_floor_denial_is_an_observation_not_a_stop(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    model = FakeModel([
        act("write", path="../escape.txt", content="x"),
        act("write", path="ok.txt", content="inside"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny1")
    assert report.stop_reason == "finish"
    assert not (tmp_path / "escape.txt").exists()  # отказанное действие не исполнено
    assert (ws / "ok.txt").read_text(encoding="utf-8") == "inside"
    observation = model.calls[1][-1]["content"]
    assert observation.startswith("denied: ") and "вне рабочей папки" in observation
    denied = _rows(cfg, "deny1", "floor_denied")
    assert [(r["step"], r["count"], r["limit"]) for r in denied] == [(1, 1, 2)]


def test_non_interactive_stops_after_denied_in_row(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        act("write", path="../a.txt", content="x"),
        act("edit", path="../b.txt", search="a", replace="b"),
        act("finish", summary="не должен дойти"),
    ])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny2")
    assert report.stop_reason == "permission_required" and report.steps == 2
    assert len(model.calls) == 2
    assert not (tmp_path / "a.txt").exists() and not (tmp_path / "b.txt").exists()


def test_denied_in_row_one_keeps_the_old_immediate_stop(tmp_path):
    cfg = make_config(tmp_path, limits={"denied_in_row": 1})
    _workspace(cfg)
    model = FakeModel([act("edit", path="../a.txt", search="a", replace="b"), act("finish", summary="x")])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny3")
    assert report.stop_reason == "permission_required" and report.steps == 1


def test_a_successful_step_resets_the_denial_streak(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        act("write", path="../a.txt", content="x"),
        act("write", path="in.txt", content="1"),
        act("write", path="../b.txt", content="y"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny4")
    assert report.stop_reason == "finish"
    assert [r["count"] for r in _rows(cfg, "deny4", "floor_denied")] == [1, 1]


def test_secret_floor_denial_is_observed_and_secret_reason_kept_on_stop(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    model = FakeModel([act("read", path=".env"), act("read", path=".env.local"), act("finish", summary="x")])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "t", "deny5")
    assert model.calls[1][-1]["content"].startswith("denied: ")
    assert "TOKEN=x" not in json.dumps(model.calls)
    assert report.stop_reason == "secret_required" and report.steps == 2


def test_non_interactive_careful_question_still_stops(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    model = FakeModel([act("write", path="in.txt", content="1"), act("finish", summary="x")])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True, approval_mode="careful")
    report = run_task(cfg, deps, "t", "careful")
    assert report.stop_reason == "permission_required" and report.steps == 1
    assert not (ws / "in.txt").exists()
    assert _rows(cfg, "careful", "floor_denied") == []


def test_interactive_floor_refusal_is_unchanged(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    asked: list[str] = []
    model = FakeModel([act("write", path="../a.txt", content="x"), act("finish", summary="x")])
    deps, _ = make_deps(model, FakeBridge(), confirm=lambda label, reason: asked.append(reason) or False)
    report = run_task(cfg, deps, "t", "inter")
    assert report.stop_reason == "finish" and asked
    assert "Владелец не разрешил" in model.calls[1][-1]["content"]
    assert _rows(cfg, "inter", "floor_denied") == []


@pytest.mark.parametrize("bad", [0, 11, "2", True, 1.5])
def test_denied_in_row_is_validated(tmp_path, bad):
    with pytest.raises(ConfigError, match="denied_in_row"):
        make_config(tmp_path, limits={"denied_in_row": bad})


def test_denied_in_row_default_and_child_minimum(tmp_path):
    assert make_config(tmp_path).limits.denied_in_row == 2 == Limits().denied_in_row
    assert child_limits(Limits(denied_in_row=3), Limits(denied_in_row=1)).denied_in_row == 1


# --- W045-06: summary card из журнала записей -----------------------------------------------

def test_summary_card_changes_and_evidence_come_from_the_session(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        act("write", path="hello.py", content="def add(a, b):\n    return a - b\n"),
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        act("read", path="hello.py"),
        act("finish", summary="fixed add()"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "fix", "card").stop_reason == "finish"
    card = json.loads((Path(cfg.session.dir) / "card" / "summary-card.json").read_text(encoding="utf-8"))
    assert card["version"] == 1
    assert card["changes"] == ["hello.py: create (+2 -0)"]
    assert len(card["evidence"]) == 1 and "read" in card["evidence"][0] and "hello.py" in card["evidence"][0]


def test_summary_card_counts_edit_lines_against_the_pre_session_version(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    model = FakeModel([
        act("edit", path="a.txt", search="two", replace="TWO\nTWO-B"),
        act("finish", summary="done", report={"changes": ["подправил a.txt"]}),
    ])
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "t", "card2").stop_reason == "finish"
    card = json.loads((Path(cfg.session.dir) / "card2" / "summary-card.json").read_text(encoding="utf-8"))
    assert card["changes"] == ["a.txt: edit (+2 -1)", "подправил a.txt"]
    assert card["evidence"]  # записи были — пустой список недопустим


def test_summary_card_without_writes_keeps_empty_lists(tmp_path):
    cfg = make_config(tmp_path)
    ws = _workspace(cfg)
    (ws / "a.txt").write_text("x", encoding="utf-8")
    model = FakeModel([act("read", path="a.txt"), act("finish", summary="только чтение")])
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "t", "card3").stop_reason == "finish"
    card = json.loads((Path(cfg.session.dir) / "card3" / "summary-card.json").read_text(encoding="utf-8"))
    assert card["changes"] == [] and card["evidence"] == []


def test_changes_from_a_broken_journal_are_empty(tmp_path):
    from sqwidix.summary_cards import changes_from_write_journal

    (tmp_path / "writes.jsonl").write_text("{not json\n", encoding="utf-8")
    assert changes_from_write_journal(tmp_path) == []
    assert changes_from_write_journal(tmp_path / "missing") == []


# --- W045-07: один источник предупреждения и точный шаг остановки ---------------------------

WARN = "Повтор одного и того же действия read"
GUARD = "Обнаружен повтор действий без прогресса"


@pytest.mark.parametrize("n", [2, 3, 5])
def test_nth_identical_action_warns_once_and_next_one_stops_before_running(tmp_path, n):
    cfg = make_config(tmp_path, limits={"repeated_actions": n, "no_progress_steps": 40})
    ws = _workspace(cfg)
    (ws / "a.txt").write_text("same", encoding="utf-8")
    model = FakeModel([act("read", path="a.txt")] * (n + 3))
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", f"rep{n}")
    assert report.stop_reason == "repeat_guard"
    assert report.steps == n + 1  # N+1-е одинаковое действие — остановка
    assert len(model.calls) == n + 1
    executed = [r for r in _rows(cfg, f"rep{n}") if r.get("action") == "read" and "note" in r]
    assert len(executed) == n  # N+1-е не исполнено
    assert _seen(model, WARN) == 1 and _seen(model, GUARD) == 0
    warn_rows = [r for r in _rows(cfg, f"rep{n}", "repeated_action") if not r.get("stop")]
    stop_rows = [r for r in _rows(cfg, f"rep{n}", "repeated_action") if r.get("stop")]
    assert [(r["step"], r["count"]) for r in warn_rows] == [(n, n)]
    assert [(r["step"], r["count"]) for r in stop_rows] == [(n + 1, n + 1)]


def test_run3_scenario_reads_stop_at_the_fourth_repeat(tmp_path):
    """USAGE-LOG шаг 7: write → read → edit → 4×read при repeated_actions=3."""
    cfg = make_config(tmp_path, limits={"no_progress_steps": 40})
    _workspace(cfg)
    model = FakeModel([
        act("write", path="hello.py", content="def add(a, b):\n    return a - b\n"),
        act("read", path="hello.py"),
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        act("read", path="hello.py"), act("read", path="hello.py"),
        act("read", path="hello.py"), act("read", path="hello.py"),
        act("finish", summary="fixed"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", "run3")
    assert report.stop_reason == "repeat_guard" and report.steps == 7
    assert _seen(model, WARN) == 1 and _seen(model, GUARD) == 0


def test_wait_children_polling_is_not_stopped_by_the_identical_counter(tmp_path):
    from sqwidix.loop import REPEAT_STOP, REPEAT_STOP_EXEMPT

    assert "wait_children" in REPEAT_STOP_EXEMPT and REPEAT_STOP


# --- W045-14: дефолт skills.root -------------------------------------------------------------

def test_default_skills_root_is_empty_and_dump_has_no_owner_paths():
    from sqwidix.config_dump import dump_json, dump_toml
    from sqwidix.skills_kb import SKILLDEX_DEFAULT

    assert SkillsConfig().root == "" == SKILLDEX_DEFAULT and SkillsConfig().enabled is False
    for text in (dump_toml(Config()), dump_json(Config())):
        assert "/home/ubuntu" not in text and "skilldex-all-skills" not in text


def test_empty_skills_root_is_disabled_and_never_indexed(tmp_path):
    from sqwidix.skills_kb import SkillIndex, SkillIndexError, attach_skills

    cfg = make_config(tmp_path, skills={"enabled": True, "root": ""})
    assert cfg.skills.enabled is False
    assert SkillsConfig(enabled=True, root="  ").enabled is False
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    forced = replace(cfg, skills=replace(cfg.skills, root=""))
    assert attach_skills(msgs, forced, "task") == msgs
    with pytest.raises(SkillIndexError):
        SkillIndex.build("")
    report_cfg = make_config(tmp_path, skills={"enabled": True, "root": str(tmp_path / "skills")})
    assert report_cfg.skills.enabled is True
