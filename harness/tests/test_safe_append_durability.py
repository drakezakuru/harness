"""Durability syscall tests for safe_append_private_line (file fsync + create-only dir fsync)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from sqwidix.atomic_write import safe_append_private_line
from sqwidix.port import ToolError

_FIRST_LINE = '{"kind": "note", "seq": 1}\n'
_SECOND_LINE = '{"kind": "note", "seq": 2}\n'
_NESTED_LINE = '{"kind": "note", "seq": 3}\n'
_SENTINEL_BYTES = b"sentinel line\n"


@pytest.fixture(autouse=True)
def _generated_home_and_tmpdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "generated_home"
    temp = tmp_path / "generated_tmp"
    home.mkdir()
    temp.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(temp))


def _install_fsync_spy(
    monkeypatch: pytest.MonkeyPatch, *, fail_at: int | None = None
) -> list[dict[str, int | bool]]:
    calls: list[dict[str, int | bool]] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        info = os.fstat(fd)
        index = len(calls)
        calls.append(
            {
                "order": index,
                "fd": fd,
                "is_dir": stat.S_ISDIR(info.st_mode),
                "is_regular": stat.S_ISREG(info.st_mode),
                "st_dev": info.st_dev,
                "st_ino": info.st_ino,
            }
        )
        if fail_at is not None and index == fail_at:
            raise OSError("simulated fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    return calls


def _write_sentinel(path: Path) -> Path:
    path.write_bytes(_SENTINEL_BYTES)
    os.chmod(path, 0o644)
    return path


def _assert_sentinel_untouched(path: Path) -> None:
    assert path.read_bytes() == _SENTINEL_BYTES
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o644


def test_new_single_file_creation_fsyncs_file_then_pinned_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    target = pinned / "notes.jsonl"
    calls = _install_fsync_spy(monkeypatch)

    safe_append_private_line(pinned, "notes.jsonl", _FIRST_LINE)

    assert target.read_bytes() == _FIRST_LINE.encode("utf-8")
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    assert len(calls) == 2
    file_call, dir_call = calls
    assert file_call["order"] == 0
    assert file_call["is_regular"] is True and file_call["is_dir"] is False
    assert file_call["st_ino"] == os.lstat(target).st_ino
    assert dir_call["order"] == 1
    assert dir_call["is_dir"] is True and dir_call["is_regular"] is False
    assert dir_call["st_ino"] == os.lstat(pinned).st_ino
    assert dir_call["st_dev"] == os.lstat(pinned).st_dev


def test_existing_single_file_append_fsyncs_only_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    target = pinned / "notes.jsonl"
    target.write_bytes(_FIRST_LINE.encode("utf-8"))
    os.chmod(target, 0o644)
    original_ino = os.lstat(target).st_ino
    calls = _install_fsync_spy(monkeypatch)

    safe_append_private_line(pinned, "notes.jsonl", _SECOND_LINE)

    assert target.read_bytes() == (_FIRST_LINE + _SECOND_LINE).encode("utf-8")
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    assert os.lstat(target).st_ino == original_ino
    assert len(calls) == 1
    assert calls[0]["is_regular"] is True and calls[0]["is_dir"] is False
    assert calls[0]["st_ino"] == original_ino


def test_new_nested_file_fsyncs_actual_subdirectory_not_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    sub = pinned / "sub"
    sub.mkdir()
    root_ino = os.lstat(pinned).st_ino
    sub_ino = os.lstat(sub).st_ino
    assert sub_ino != root_ino
    target = sub / "notes.jsonl"
    calls = _install_fsync_spy(monkeypatch)

    safe_append_private_line(pinned, "sub/notes.jsonl", _NESTED_LINE)

    assert target.read_bytes() == _NESTED_LINE.encode("utf-8")
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    assert len(calls) == 2
    file_call, dir_call = calls
    assert file_call["is_regular"] is True and file_call["is_dir"] is False
    assert file_call["st_ino"] == os.lstat(target).st_ino
    assert dir_call["is_dir"] is True and dir_call["is_regular"] is False
    assert dir_call["st_ino"] == sub_ino
    assert dir_call["st_ino"] != root_ino


def test_existing_nested_file_append_fsyncs_only_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    sub = pinned / "sub"
    sub.mkdir()
    target = sub / "notes.jsonl"
    target.write_bytes(_NESTED_LINE.encode("utf-8"))
    os.chmod(target, 0o644)
    original_ino = os.lstat(target).st_ino
    calls = _install_fsync_spy(monkeypatch)

    safe_append_private_line(pinned, "sub/notes.jsonl", _FIRST_LINE)

    assert target.read_bytes() == (_NESTED_LINE + _FIRST_LINE).encode("utf-8")
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    assert os.lstat(target).st_ino == original_ino
    assert len(calls) == 1
    assert calls[0]["is_regular"] is True and calls[0]["is_dir"] is False
    assert calls[0]["st_ino"] == original_ino


def test_file_fsync_failure_propagates_without_directory_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    target = pinned / "notes.jsonl"
    calls = _install_fsync_spy(monkeypatch, fail_at=0)

    with pytest.raises(OSError):
        safe_append_private_line(pinned, "notes.jsonl", _FIRST_LINE)

    assert len(calls) == 1
    assert calls[0]["is_regular"] is True and calls[0]["is_dir"] is False
    assert target.read_bytes() == _FIRST_LINE.encode("utf-8")
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600


def test_directory_fsync_failure_propagates_after_file_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    target = pinned / "notes.jsonl"
    calls = _install_fsync_spy(monkeypatch, fail_at=1)

    with pytest.raises(OSError):
        safe_append_private_line(pinned, "notes.jsonl", _FIRST_LINE)

    assert len(calls) == 2
    assert calls[0]["is_regular"] is True and calls[0]["is_dir"] is False
    assert calls[1]["is_dir"] is True and calls[1]["is_regular"] is False
    assert calls[1]["st_ino"] == os.lstat(pinned).st_ino
    assert target.read_bytes() == _FIRST_LINE.encode("utf-8")


def test_parent_escape_rejected_before_mutation_or_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    outside = _write_sentinel(tmp_path / "outside.jsonl")
    calls = _install_fsync_spy(monkeypatch)

    with pytest.raises(ToolError):
        safe_append_private_line(pinned, "../outside.jsonl", _FIRST_LINE)

    _assert_sentinel_untouched(outside)
    assert calls == []


def test_absolute_path_rejected_before_mutation_or_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    outside = _write_sentinel(tmp_path / "outside.jsonl")
    calls = _install_fsync_spy(monkeypatch)

    with pytest.raises(ToolError):
        safe_append_private_line(pinned, str(outside), _FIRST_LINE)

    _assert_sentinel_untouched(outside)
    assert calls == []


def test_intermediate_symlink_rejected_before_mutation_or_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside = _write_sentinel(outside_dir / "outside.jsonl")
    (pinned / "escape").symlink_to(outside_dir, target_is_directory=True)
    calls = _install_fsync_spy(monkeypatch)

    with pytest.raises(ToolError):
        safe_append_private_line(pinned, "escape/outside.jsonl", _FIRST_LINE)

    _assert_sentinel_untouched(outside)
    assert [entry.name for entry in outside_dir.iterdir()] == ["outside.jsonl"]
    assert calls == []
