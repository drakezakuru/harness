"""T-19: «Копии роя» — список, признак активности, удаление с подтверждением и отказом для активных/служебных копий."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from swarmdeck.services import roy_copies
from swarmdeck.services.roy_copies import CopyError


@pytest.fixture
def work(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    root.mkdir()
    for name, size in (("a14-run-1", 100), ("a14-run-2", 50), ("overseer", 10)):
        (root / name).mkdir()
        (root / name / "f.bin").write_bytes(b"x" * size)
    (root / "a14-run-1" / "sub").mkdir()
    (root / "a14-run-1" / "sub" / "g.bin").write_bytes(b"y" * 7)
    (root / "stray-file.txt").write_text("не папка")
    return root


def fake_proc(tmp_path: Path, cwd: Path | None = None, args: list[str] | None = None, comm: str = "roy") -> Path:
    proc = tmp_path / "proc"
    entry = proc / "4242"
    entry.mkdir(parents=True)
    if cwd is not None:
        os.symlink(cwd, entry / "cwd")
    (entry / "cmdline").write_bytes("\0".join(args or []).encode())
    (entry / "comm").write_text(comm)
    return proc


def test_list_shows_only_real_subdirectories_with_sizes(work, tmp_path):
    items = {c.name: c for c in roy_copies.list_copies(work, proc=tmp_path / "noproc")}
    assert set(items) == {"a14-run-1", "a14-run-2", "overseer"}
    assert items["a14-run-1"].size_bytes == 107 and items["a14-run-2"].size_bytes == 50
    assert items["overseer"].protected and not items["a14-run-2"].protected
    assert not any(c.active for c in items.values())


def test_a_copy_with_a_running_process_is_marked_active(work, tmp_path):
    proc = fake_proc(tmp_path, cwd=work / "a14-run-1" / "sub")
    items = {c.name: c for c in roy_copies.list_copies(work, proc=proc)}
    assert items["a14-run-1"].active and items["a14-run-1"].active_reason == "4242: roy"
    assert not items["a14-run-2"].active


def test_an_argument_pointing_inside_a_copy_also_counts_as_active(work, tmp_path):
    proc = fake_proc(tmp_path, args=["roy", "--dir", str(work / "a14-run-2" / "x")])
    assert {c.name for c in roy_copies.list_copies(work, proc=proc) if c.active} == {"a14-run-2"}


def test_a_similar_prefix_is_not_a_match(work, tmp_path):
    (work / "a14-run-10").mkdir()
    proc = fake_proc(tmp_path, cwd=work / "a14-run-10")
    active = {c.name for c in roy_copies.list_copies(work, proc=proc) if c.active}
    assert active == {"a14-run-10"}  # a14-run-1 не принял чужой префикс


def test_delete_removes_the_copy_after_confirmation_and_reports_freed_bytes(work, tmp_path):
    freed = roy_copies.delete_copy("a14-run-2", "a14-run-2", work, proc=tmp_path / "noproc")
    assert freed == 50 and not (work / "a14-run-2").exists() and (work / "a14-run-1").exists()


def test_delete_refuses_without_matching_confirmation(work, tmp_path):
    with pytest.raises(CopyError) as exc:
        roy_copies.delete_copy("a14-run-2", "нет", work, proc=tmp_path / "noproc")
    assert exc.value.code == "confirm_mismatch" and (work / "a14-run-2").exists()


def test_delete_refuses_an_active_copy_and_keeps_it_intact(work, tmp_path):
    proc = fake_proc(tmp_path, cwd=work / "a14-run-1")
    with pytest.raises(CopyError) as exc:
        roy_copies.delete_copy("a14-run-1", "a14-run-1", work, proc=proc)
    assert exc.value.code == "active"
    assert (work / "a14-run-1" / "sub" / "g.bin").exists()


def test_delete_refuses_protected_names(work, tmp_path):
    with pytest.raises(CopyError) as exc:
        roy_copies.delete_copy("overseer", "overseer", work, proc=tmp_path / "noproc")
    assert exc.value.code == "protected" and (work / "overseer").exists()


@pytest.mark.parametrize("bad", ["..", ".", "a/b", "../x", ".hidden", "", "x" * 300, "a\0b"])
def test_delete_refuses_names_that_could_escape(work, tmp_path, bad):
    with pytest.raises(CopyError) as exc:
        roy_copies.delete_copy(bad, bad, work, proc=tmp_path / "noproc")
    assert exc.value.code == "invalid_name"


def test_delete_does_not_follow_a_symlink_out_of_the_root(work, tmp_path):
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("мои данные")
    (work / "link").symlink_to(outside)
    with pytest.raises(CopyError) as exc:
        roy_copies.delete_copy("link", "link", work, proc=tmp_path / "noproc")
    assert exc.value.code == "not_found" and (outside / "keep.txt").exists()
    assert "link" not in {c.name for c in roy_copies.list_copies(work, proc=tmp_path / "noproc")}


def test_delete_of_a_missing_copy_and_of_a_plain_file_is_not_found(work, tmp_path):
    for name in ("nope", "stray-file.txt"):
        with pytest.raises(CopyError) as exc:
            roy_copies.delete_copy(name, name, work, proc=tmp_path / "noproc")
        assert exc.value.code == "not_found"
    assert (work / "stray-file.txt").exists()
