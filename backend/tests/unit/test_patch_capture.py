"""Снятие diff результата кодера против заготовки: что попадает в патч, а что нет."""

import os

import pytest

from swarmdeck.services import patch_capture as capture


def tree(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return root


def test_changed_added_and_removed_text_files_form_one_unified_diff(tmp_path):
    seed = tree(tmp_path / "seed", {"a.py": "one\ntwo\n", "gone.py": "x\n", "same.py": "s\n"})
    work = tree(tmp_path / "work", {"a.py": "one\nTWO\n", "new/n.py": "n\n", "same.py": "s\n"})
    diff = capture.diff_against_seed(seed, work)
    assert "--- a/a.py\n+++ b/a.py\n" in diff and "-two\n+TWO\n" in diff
    assert "+++ b/new/n.py\n@@ -0,0 +1 @@\n+n\n" in diff
    assert "--- a/gone.py\n+++ b/gone.py\n@@ -1 +0,0 @@\n-x\n" in diff
    assert "same.py" not in diff and diff.count("--- a/") == 3


def test_identical_trees_give_an_empty_diff(tmp_path):
    assert capture.diff_against_seed(tree(tmp_path / "s", {"a": "1\n"}), tree(tmp_path / "w", {"a": "1\n"})) == ""


def test_service_directories_binaries_links_oversized_and_non_utf8_files_are_left_out(tmp_path):
    seed = tree(tmp_path / "seed", {"a.py": "1\n"})
    work = tree(tmp_path / "work", {"a.py": "1\n", ".swarmdeck/result.json": "{}", ".cache/x": "c", "node_modules/m.js": "m", "__pycache__/a.pyc": b"\x00\x01",
                                    "blob.bin": b"\x00\x01\x02", "latin.txt": "привет".encode("cp1251"), "big.txt": "я" * (capture.MAX_FILE_BYTES + 1)})
    os.symlink("/etc/passwd", work / "link.txt")
    assert capture.diff_against_seed(seed, work) == ""


def test_a_missing_final_newline_is_marked_so_the_diff_stays_faithful(tmp_path):
    diff = capture.diff_against_seed(tree(tmp_path / "s", {"a": "x\n"}), tree(tmp_path / "w", {"a": "x\ny"}))
    assert "+y\n\\ No newline at end of file\n" in diff


def test_too_many_files_or_a_too_big_diff_is_refused_instead_of_cut(tmp_path, monkeypatch):
    seed = tree(tmp_path / "s", {})
    work = tree(tmp_path / "w", {f"f{i}.txt": "1\n" for i in range(capture.MAX_FILES + 1)})
    with pytest.raises(ValueError):
        capture.diff_against_seed(seed, work)
    monkeypatch.setattr(capture, "MAX_DIFF_BYTES", 50)
    with pytest.raises(ValueError):
        capture.diff_against_seed(seed, tree(tmp_path / "w2", {"a.txt": "строка\n" * 20}))
