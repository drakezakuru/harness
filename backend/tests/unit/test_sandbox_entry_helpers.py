"""Помощники входа песочницы: чтение входов, JSON без дублей, адрес шлюза, список созданных файлов, запись результата."""

import json
import os

import pytest

from dontdo.guards.base import GuardViolation
from swarmdeck.sandbox import entry

SECRET = "sk-" + "a" * 40


def test_json_rejects_duplicate_keys_and_invalid_utf8():
    assert entry._json(b'{"a": 1}') == {"a": 1}
    with pytest.raises(ValueError, match="duplicate"):
        entry._json(b'{"a": 1, "a": 2}')
    with pytest.raises(UnicodeDecodeError):
        entry._json(b'{"a": "\xff"}')


@pytest.mark.parametrize(
    "value",
    ["ftp://gw", "http://", "http://u:p@gw", "http://u@gw", "http://gw/?q=1", "http://gw/#f", "gw"],
)
def test_gateway_accepts_only_plain_http_urls(value):
    with pytest.raises(ValueError, match="invalid gateway"):
        entry._gateway(value)


def test_gateway_accepts_plain_http_and_https():
    assert entry._gateway("http://gw:8000/v1") == "http://gw:8000/v1"
    assert entry._gateway("https://gw.example") == "https://gw.example"


def test_read_enforces_the_limit_and_refuses_links(tmp_path):
    (tmp_path / "in.txt").write_bytes(b"12345")
    assert entry._read(tmp_path, "in.txt") == b"12345"
    assert entry._read(tmp_path, "in.txt", limit=5) == b"12345"
    with pytest.raises(ValueError, match="too large"):
        entry._read(tmp_path, "in.txt", limit=4)
    (tmp_path / "link.txt").symlink_to(tmp_path / "in.txt")
    with pytest.raises((OSError, GuardViolation)):
        entry._read(tmp_path, "link.txt")


def test_created_files_skip_metadata_links_and_unsafe_names(tmp_path):
    (tmp_path / ".swarmdeck").mkdir()
    (tmp_path / ".swarmdeck" / "result.json").write_text("{}")
    (tmp_path / "b.txt").write_text("b")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text("a")
    (tmp_path / "link.txt").symlink_to(tmp_path / "b.txt")
    (tmp_path / "dirlink").symlink_to(tmp_path / "sub")
    assert entry._created_files(tmp_path) == ["b.txt", "sub/a.txt"]


def test_created_files_refuse_too_many_outputs(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, "MAX_FILES", 2)
    for name in "abc":
        (tmp_path / name).write_text(name)
    with pytest.raises(ValueError, match="too many"):
        entry._created_files(tmp_path)


def test_created_files_never_list_secret_looking_names(tmp_path):
    (tmp_path / f"{SECRET}.txt").write_text("x")
    with pytest.raises(GuardViolation):
        entry._created_files(tmp_path)


def test_write_result_is_private_and_rejects_secrets_and_oversize(tmp_path, monkeypatch):
    (tmp_path / ".swarmdeck").mkdir()
    entry._write_result(tmp_path, {"summary": "готово"})
    target = tmp_path / ".swarmdeck" / "result.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {"summary": "готово"}
    assert os.stat(target).st_mode & 0o777 == 0o600
    with pytest.raises(GuardViolation):
        entry._write_result(tmp_path, {"summary": SECRET})
    monkeypatch.setattr(entry, "MAX_RESULT", 10)
    with pytest.raises(ValueError, match="too large"):
        entry._write_result(tmp_path, {"summary": "очень длинный итог"})
    monkeypatch.undo()
    assert json.loads(target.read_text(encoding="utf-8")) == {"summary": "готово"}
