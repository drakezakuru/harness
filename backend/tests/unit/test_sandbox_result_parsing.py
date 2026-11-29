"""runtime.sandbox._read_result: результат кодера — недоверенный вход; любое отклонение от формы отвергается."""

import json
import os

import pytest

from dontdo.guards.base import GuardViolation
from swarmdeck.runtime import sandbox

RUN, TASK = "run-1", "task-1"
SECRET = "sk-" + "a" * 40


def good(**over):
    return {"run_id": RUN, "task_id": TASK, "outcome": "completed", "summary": "готово", "limitations": [], "files": ["out/a.txt"], **over}


def write(tmp_path, payload, *, raw=None):
    directory = tmp_path / ".swarmdeck"
    directory.mkdir(exist_ok=True)
    (directory / "result.json").write_bytes(raw if raw is not None else json.dumps(payload, ensure_ascii=False).encode())
    return tmp_path


def read(tmp_path):
    return sandbox._read_result(tmp_path, run_id=RUN, task_id=TASK)


def test_a_well_formed_result_is_returned_unchanged(tmp_path):
    assert read(write(tmp_path, good())) == good()


@pytest.mark.parametrize("outcome", ["completed", "partial", "failed"])
def test_all_three_outcomes_are_accepted(tmp_path, outcome):
    assert read(write(tmp_path, good(outcome=outcome)))["outcome"] == outcome


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (good(outcome="success"), "invalid result outcome"),
        (good(run_id="other"), "result identity mismatch"),
        (good(task_id="other"), "result identity mismatch"),
        (good(summary=""), "invalid summary"),
        (good(summary="   "), "invalid summary"),
        (good(summary="я" * 2001), "invalid summary"),
        (good(summary=5), "invalid summary"),
        (good(limitations="нет"), "invalid limitations"),
        (good(limitations=["x"] * 33), "invalid limitations"),
        (good(limitations=["x" * 501]), "invalid limitations"),
        (good(limitations=[5]), "invalid limitations"),
        (good(files="a"), "invalid file list"),
        (good(files=[f"f{n}" for n in range(5001)]), "invalid file list"),
        (good(files=["a", "a"]), "duplicate result path"),
        (good(files=[".swarmdeck"]), "sandbox metadata"),
        (good(files=[".swarmdeck/result.json"]), "sandbox metadata"),
        ([], "invalid result shape"),
        ({**good(), "extra": 1}, "invalid result shape"),
        ({key: value for key, value in good().items() if key != "files"}, "invalid result shape"),
    ],
    ids=lambda item: item if isinstance(item, str) else "",
)
def test_malformed_results_are_refused_with_a_specific_reason(tmp_path, payload, reason):
    with pytest.raises(ValueError, match=reason):
        read(write(tmp_path, payload))


@pytest.mark.parametrize("name", ["../escape", "/abs", "a/../../b", ""])
def test_unsafe_output_paths_are_refused(tmp_path, name):
    with pytest.raises((ValueError, GuardViolation)):
        read(write(tmp_path, good(files=[name])))


def test_a_secret_anywhere_in_the_result_is_refused(tmp_path):
    with pytest.raises(GuardViolation):
        read(write(tmp_path, good(summary=f"ключ {SECRET}")))
    with pytest.raises(GuardViolation):
        read(write(tmp_path, good(limitations=[SECRET])))


def test_duplicate_json_keys_are_refused_not_silently_last_wins(tmp_path):
    raw = b'{"run_id":"run-1","run_id":"run-1","task_id":"task-1","outcome":"completed","summary":"s","limitations":[],"files":[]}'
    with pytest.raises(ValueError, match="duplicate result field"):
        read(write(tmp_path, None, raw=raw))


def test_oversized_and_non_json_and_non_utf8_results_are_refused(tmp_path):
    with pytest.raises(ValueError, match="result too large"):
        read(write(tmp_path, None, raw=b" " * (sandbox.RESULT_LIMIT + 1)))
    with pytest.raises(ValueError):
        read(write(tmp_path, None, raw=b"not json"))
    with pytest.raises(ValueError):
        read(write(tmp_path, None, raw=b'{"summary":"\xff\xfe"}'))


def test_a_result_exactly_at_the_size_limit_is_read_but_still_validated(tmp_path):
    padded = json.dumps(good()).encode()
    padded += b" " * (sandbox.RESULT_LIMIT - len(padded))
    assert len(padded) == sandbox.RESULT_LIMIT
    assert read(write(tmp_path, None, raw=padded)) == good()


def test_a_missing_result_file_and_a_symlinked_result_are_refused(tmp_path):
    (tmp_path / ".swarmdeck").mkdir()
    with pytest.raises((OSError, GuardViolation)):
        read(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(good()))
    (tmp_path / ".swarmdeck" / "result.json").symlink_to(outside)
    with pytest.raises((OSError, GuardViolation)):
        read(tmp_path)


def test_a_symlinked_task_directory_is_refused(tmp_path):
    real = write(tmp_path / "real", good()) if (tmp_path / "real").mkdir() is None else None
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(OSError):
        read(link)


def test_write_file_creates_private_files_and_never_overwrites_or_follows_links(tmp_path):
    path = tmp_path / "boot.txt"
    sandbox._write_file(path, "данные".encode())
    assert path.read_bytes() == "данные".encode() and (os.stat(path).st_mode & 0o777) == 0o600
    with pytest.raises(FileExistsError):
        sandbox._write_file(path, "другое".encode())
    link = tmp_path / "link.txt"
    link.symlink_to(tmp_path / "target.txt")
    with pytest.raises(OSError):
        sandbox._write_file(link, b"x")
    assert not (tmp_path / "target.txt").exists()
