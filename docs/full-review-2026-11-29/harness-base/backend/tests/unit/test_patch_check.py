"""Патч против заготовки: чистое наложение, устаревшая база, новые и удалённые файлы, небезопасные пути."""

import os

from swarmdeck.services.patch_check import check_against_seed

BASE = "line1\nline2\nline3\nline4\nline5\n"
DIFF = (
    "--- a/pkg/mod.py\t2026-01-01\n+++ b/pkg/mod.py\t2026-01-02\n@@ -2,3 +2,3 @@\n line2\n-line3\n+LINE3\n line4\n"
    "--- /dev/null\n+++ b/pkg/new.py\n@@ -0,0 +1 @@\n+x = 1\n"
)


def seed(tmp_path, files):
    root = tmp_path / "seeds" / "demo"
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path / "seeds"


def test_a_patch_that_matches_the_seed_applies_even_when_lines_shifted(tmp_path):
    root = seed(tmp_path, {"pkg/mod.py": "added\nadded2\n" + BASE})  # те же строки, но на 2 ниже, чем в @@
    assert check_against_seed(DIFF, "seed:demo", root) == {
        "state": "applies", "files": [{"path": "pkg/mod.py", "status": "ok"}, {"path": "pkg/new.py", "status": "ok"}]}


def test_a_changed_base_is_a_conflict_for_that_file_only(tmp_path):
    root = seed(tmp_path, {"pkg/mod.py": BASE.replace("line3", "changed")})
    result = check_against_seed(DIFF, "seed:demo", root)
    assert result["state"] == "conflict" and [f["status"] for f in result["files"]] == ["conflict", "ok"]


def test_missing_file_and_a_new_file_that_already_exists_are_reported(tmp_path):
    result = check_against_seed(DIFF, "seed:demo", seed(tmp_path, {"pkg/new.py": "y"}))
    assert [f["status"] for f in result["files"]] == ["missing", "exists"] and result["state"] == "conflict"


def test_deleting_a_file_requires_it_to_match(tmp_path):
    delete = "--- a/pkg/mod.py\n+++ /dev/null\n@@ -1,5 +0,0 @@\n-line1\n-line2\n-line3\n-line4\n-line5\n"
    assert check_against_seed(delete, "seed:demo", seed(tmp_path, {"pkg/mod.py": BASE}))["state"] == "applies"
    assert check_against_seed(delete, "seed:demo", seed(tmp_path, {"pkg/mod.py": "other\n"}))["state"] == "conflict"


def test_unknown_when_there_is_no_seed_root_no_such_seed_or_the_base_is_not_a_seed(tmp_path):
    root = seed(tmp_path, {"pkg/mod.py": BASE})
    unknown = {"state": "unknown", "files": []}
    assert check_against_seed(DIFF, "seed:demo", None) == unknown
    assert check_against_seed(DIFF, "seed:nothing", root) == unknown
    assert check_against_seed(DIFF, "git:abc123", root) == unknown
    assert check_against_seed(DIFF, "seed:../demo", root) == unknown


def test_symlinks_in_the_seed_are_not_followed(tmp_path):
    root = seed(tmp_path, {"outside.txt": BASE})
    (root / "demo" / "pkg").mkdir()
    os.symlink(root / "demo" / "outside.txt", root / "demo" / "pkg" / "mod.py")
    result = check_against_seed(DIFF.split("--- /dev/null")[0], "seed:demo", root)
    assert result["files"] == [{"path": "pkg/mod.py", "status": "missing"}]


def test_a_new_file_from_diff_ruN_with_an_epoch_header_is_not_reported_missing(tmp_path):
    new = "--- a/pkg/fresh.py\t1970-01-01 00:00:00.000000000 +0000\n+++ b/pkg/fresh.py\t2026-10-12 08:00:00\n@@ -0,0 +1,2 @@\n+a = 1\n+b = 2\n"
    assert check_against_seed(new, "seed:demo", seed(tmp_path, {"pkg/other.py": "x"})) == {"state": "applies", "files": [{"path": "pkg/fresh.py", "status": "ok"}]}
    assert check_against_seed(new, "seed:demo", seed(tmp_path, {"pkg/fresh.py": "x"}))["files"][0]["status"] == "exists"
