"""Наложение патча в памяти и статические проверки результата: без запуска кода."""

from swarmdeck.services import patch_check, patch_checks


def seed(tmp_path, files):
    root = tmp_path / "seeds" / "demo"
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path / "seeds"


def patched(tmp_path, files, diff):
    result = patch_check.patched_files(diff, "seed:demo", seed(tmp_path, files))
    return None if result is None else {item["path"]: item["lines"] for item in result}


def test_a_replacement_keeps_the_context_and_changes_only_the_marked_lines(tmp_path):
    diff = "--- a/m.py\n+++ b/m.py\n@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"
    assert patched(tmp_path, {"m.py": "a\nb\nc\nd\n"}, diff) == {"m.py": ["a", "B", "c", "d"]}


def test_inserts_deletes_and_several_hunks_in_one_file(tmp_path):
    diff = (
        "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,3 @@\n a\n+inserted\n b\n"
        "@@ -5,2 +6,1 @@\n e\n-f\n"
    )
    assert patched(tmp_path, {"m.py": "a\nb\nc\nd\ne\nf\ng\n"}, diff) == {"m.py": ["a", "inserted", "b", "c", "d", "e", "g"]}


def test_the_hunk_is_found_even_when_the_lines_moved(tmp_path):
    diff = "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n x\n-y\n+Y\n"
    assert patched(tmp_path, {"m.py": "p1\np2\np3\nx\ny\nz\n"}, diff) == {"m.py": ["p1", "p2", "p3", "x", "Y", "z"]}


def test_a_new_file_is_built_from_the_plus_lines_and_a_deleted_file_has_no_lines(tmp_path):
    diff = "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+x = 1\n+y = 2\n--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n"
    assert patched(tmp_path, {"old.py": "gone\n"}, diff) == {"new.py": ["x = 1", "y = 2"], "old.py": None}


def test_a_patch_that_does_not_fit_gives_none_not_a_guess(tmp_path):
    changed = "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n a\n-b\n+B\n"
    assert patched(tmp_path, {"m.py": "a\nother\n"}, changed) is None
    assert patched(tmp_path, {}, changed) is None  # файла нет
    exists = "--- /dev/null\n+++ b/m.py\n@@ -0,0 +1 @@\n+x\n"
    assert patched(tmp_path, {"m.py": "уже есть\n"}, exists) is None
    assert patch_check.patched_files(changed, "не-заготовка", tmp_path) is None and patch_check.patched_files(changed, "seed:demo", None) is None


def report(tmp_path, files, diff):
    return patch_checks.run_checks(diff, "seed:demo", seed(tmp_path, files))


def test_python_syntax_is_parsed_not_run_and_the_message_does_not_echo_the_source_line(tmp_path):
    good = report(tmp_path, {"m.py": "a = 1\n"}, "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n")
    assert [(item["check"], item["result"], item["detail"]) for item in good] == [("python_syntax", "passed", None)]
    bad = report(tmp_path, {"m.py": "a = 1\n"}, "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a = 1\n+key = 'sk-secret-value-here' +\n")
    assert bad[0]["result"] == "failed" and bad[0]["detail"].startswith("строка 1:") and "sk-secret" not in bad[0]["detail"]
    assert patch_checks.failed(bad) == ["m.py"] and patch_checks.failed(good) == []


def test_importing_or_running_the_patched_code_never_happens(tmp_path):
    marker = tmp_path / "ran"
    code = f"open({str(marker)!r}, 'w').write('x')\n"
    diff = f"--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a = 1\n+{code.strip()}\n"
    assert report(tmp_path, {"m.py": "a = 1\n"}, diff)[0]["result"] == "passed"
    assert not marker.exists()


def test_deeply_nested_source_is_reported_as_failed_instead_of_crashing(tmp_path):
    nested = "(" * 5000 + "1" + ")" * 5000
    diff = f"--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a = 1\n+x = {nested}\n"
    result = report(tmp_path, {"m.py": "a = 1\n"}, diff)
    assert result[0]["result"] == "failed"


def test_json_is_parsed_and_other_types_and_deletions_are_skipped_with_a_reason(tmp_path):
    files = {"c.json": '{"a": 1}\n', "n.md": "t\n", "gone.py": "x\n"}
    diff = (
        '--- a/c.json\n+++ b/c.json\n@@ -1 +1 @@\n-{"a": 1}\n+{"a": \n'
        "--- a/n.md\n+++ b/n.md\n@@ -1 +1 @@\n-t\n+u\n"
        "--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
    )
    by_path = {item["path"]: item for item in report(tmp_path, files, diff)}
    assert (by_path["c.json"]["check"], by_path["c.json"]["result"]) == ("json_syntax", "failed")
    assert (by_path["n.md"]["check"], by_path["n.md"]["result"]) == ("none", "skipped") and by_path["n.md"]["digest"].startswith("sha256:")
    assert (by_path["gone.py"]["result"], by_path["gone.py"]["detail"], by_path["gone.py"]["digest"]) == ("skipped", "файл удаляется", None)


def test_the_digest_covers_the_patched_content_and_changes_with_it(tmp_path):
    one = report(tmp_path, {"m.py": "a = 1\n"}, "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n")[0]
    two = report(tmp_path, {"m.py": "a = 1\n"}, "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a = 1\n+a = 3\n")[0]
    assert one["digest"] != two["digest"] and one["bytes"] == len("a = 2\n")


def test_a_patch_that_does_not_fit_gives_no_report(tmp_path):
    assert report(tmp_path, {"m.py": "other\n"}, "--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n") == []
