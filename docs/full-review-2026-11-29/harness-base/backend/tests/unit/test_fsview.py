import hashlib
import json
import os

import pytest

from dontdo.guards.base import GuardViolation
from swarmdeck.services import fsview


@pytest.fixture
def root(tmp_path):
    base = tmp_path / "root"
    (base / "sub").mkdir(parents=True)
    (base / "sub" / "a.txt").write_text("привет", encoding="utf-8")
    (base / "b.txt").write_text("b")
    (base / ".env").write_text("X=1")
    (base / "id_rsa").write_text("k")
    (base / ".git").mkdir()
    (base / "bin.dat").write_bytes(b"\x00\x01\x02")
    (base / "latin.txt").write_bytes(b"\xff\xfe abc")
    return fsview.FsRoot("t", "Тест", str(base))


def code(violation):
    return violation.value.code


def test_list_sorts_dirs_first_and_hides_secrets(root):
    names = [(e["kind"], e["name"]) for e in fsview.list_dir(root)["entries"]]
    assert names == [("dir", "sub"), ("file", "b.txt"), ("file", "bin.dat"), ("file", "latin.txt")]
    assert fsview.list_dir(root, "sub")["entries"][0]["name"] == "a.txt"


@pytest.mark.parametrize("path", ["../x", "sub/../../x", "/etc/passwd", "sub//a.txt", "sub\\a.txt", "a\x00b"])
def test_traversal_and_absolute_paths_are_refused(root, path):
    for call in (fsview.list_dir, fsview.read_preview, fsview.open_download):
        with pytest.raises(GuardViolation):
            call(root, path)


@pytest.mark.parametrize("path", [".env", "id_rsa", ".git", ".git/config"])
def test_secret_names_refused(root, path):
    with pytest.raises(GuardViolation) as v:
        fsview.read_preview(root, path)
    assert code(v) == "forbidden"
    with pytest.raises(GuardViolation):
        fsview.open_download(root, path)


def test_symlinks_are_hidden_and_not_followed(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "o.txt").write_text("secret-ish")
    base = tmp_path / "root"
    os.symlink(outside, base / "link")
    os.symlink(outside / "o.txt", base / "flink")
    assert "link" not in [e["name"] for e in fsview.list_dir(root)["entries"]]
    for path in ("link", "link/o.txt", "flink"):
        with pytest.raises(GuardViolation) as v:
            fsview.read_preview(root, path)
        assert code(v) == "not_found"
    with pytest.raises(GuardViolation):
        fsview.list_dir(root, "link")


def test_preview_text_binary_and_truncation(root, tmp_path):
    assert fsview.read_preview(root, "sub/a.txt")["text"] == "привет"
    assert fsview.read_preview(root, "bin.dat")["binary"] is True
    assert fsview.read_preview(root, "latin.txt")["binary"] is True
    big = tmp_path / "root" / "big.txt"
    big.write_text("я" * (fsview.MAX_PREVIEW_BYTES))  # 2 байта на символ: срез падает внутри символа
    result = fsview.read_preview(root, "big.txt")
    assert result["truncated"] is True and result["binary"] is False and len(result["text"]) > 1000


def test_preview_redacts_secret_like_content(root, tmp_path):
    (tmp_path / "root" / "cfg.txt").write_text("-----BEGIN " + "PRIVATE KEY-----\nabc")
    result = fsview.read_preview(root, "cfg.txt")
    assert result["redacted"] is True and "BEGIN" not in result["text"]


def test_missing_and_directory_targets(root):
    with pytest.raises(GuardViolation) as v:
        fsview.read_preview(root, "nope.txt")
    assert code(v) == "not_found"
    with pytest.raises(GuardViolation):
        fsview.read_preview(root, "sub")
    with pytest.raises(GuardViolation) as v:
        fsview.list_dir(root, "nope")
    assert code(v) == "not_found"


def test_listing_is_capped(tmp_path):
    base = tmp_path / "many"
    base.mkdir()
    for i in range(fsview.MAX_LIST_ENTRIES + 5):
        (base / f"f{i:05}.txt").touch()
    result = fsview.list_dir(fsview.FsRoot("m", "m", str(base)))
    assert len(result["entries"]) == fsview.MAX_LIST_ENTRIES and result["truncated"] is True


def test_download_streams_and_limits(root, tmp_path, monkeypatch):
    blocks, name, size = fsview.open_download(root, "sub/a.txt")
    assert b"".join(blocks) == "привет".encode() and name == "a.txt" and size == len("привет".encode())
    monkeypatch.setattr(fsview, "MAX_DOWNLOAD_BYTES", 3)
    with pytest.raises(GuardViolation) as v:
        fsview.open_download(root, "sub/a.txt")
    assert code(v) == "payload_too_large"


@pytest.mark.skipif(os.geteuid() == 0, reason="root читает всё")
def test_unreadable_file_is_forbidden(root, tmp_path):
    target = tmp_path / "root" / "b.txt"
    target.chmod(0)
    with pytest.raises(GuardViolation) as v:
        fsview.read_preview(root, "b.txt")
    assert code(v) == "forbidden"


def test_roots_config(tmp_path):
    assert [r.id for r in fsview.load_roots({})] == ["app", "data", "work", "logs"]
    cfg = json.dumps([{"id": "x", "label": "X", "path": str(tmp_path)}])
    assert [(r.id, r.label) for r in fsview.load_roots({fsview.ROOTS_ENV: cfg})] == [("x", "X")]
    for bad in ("not json", '[{"id":"X","path":"/tmp"}]', '[{"id":"a","path":"rel"}]',
                '[{"id":"s","path":"/etc/swarmdeck/secrets"}]', '[{"id":"s","path":"/"}]'):
        with pytest.raises((ValueError, GuardViolation)):
            fsview.load_roots({fsview.ROOTS_ENV: bad})


def test_write_replaces_text_and_keeps_a_backup(root, tmp_path):
    backup = tmp_path / "backups"
    result = fsview.write_text(root, "sub/a.txt", "новый текст", backup_dir=str(backup))
    assert (tmp_path / "root" / "sub" / "a.txt").read_text("utf-8") == "новый текст"
    assert result["bytes"] == len("новый текст".encode()) and result["before_bytes"] == len("привет".encode())
    assert result["before_sha256"] != result["sha256"]
    assert result["backup"] and os.path.isfile(result["backup"])
    assert open(result["backup"], "rb").read().decode() == "привет"
    again = fsview.write_text(root, "sub/a.txt", "ещё", backup_dir=str(backup))
    assert again["before_sha256"] == result["sha256"]
    assert len(os.listdir(backup / "t")) == 2


def test_write_refuses_stale_expected_hash(root, tmp_path):
    with pytest.raises(GuardViolation) as v:
        fsview.write_text(root, "sub/a.txt", "x", expected_sha256="0" * 64, backup_dir=str(tmp_path / "b"))
    assert code(v) == "stale_revision"
    assert (tmp_path / "root" / "sub" / "a.txt").read_text("utf-8") == "привет"


def test_write_refuses_secrets_and_binaries(root, tmp_path):
    for path in (".env", "id_rsa", ".git/config"):
        with pytest.raises(GuardViolation) as v:
            fsview.write_text(root, path, "x", backup_dir=str(tmp_path / "b"))
        assert code(v) == "forbidden"
    with pytest.raises(GuardViolation) as v:
        fsview.write_text(root, "bin.dat", "x", backup_dir=str(tmp_path / "b"))
    assert code(v) == "validation_error"


def test_write_refuses_symlink_and_traversal(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "o.txt").write_text("o")
    os.symlink(outside / "o.txt", tmp_path / "root" / "flink")
    for path in ("flink", "../x", "/etc/passwd"):
        with pytest.raises(GuardViolation):
            fsview.write_text(root, path, "x", backup_dir=str(tmp_path / "b"))


def test_write_size_limit(root, tmp_path, monkeypatch):
    monkeypatch.setattr(fsview, "MAX_WRITE_BYTES", 4)
    with pytest.raises(GuardViolation) as v:
        fsview.write_text(root, "sub/a.txt", "12345", backup_dir=str(tmp_path / "b"))
    assert code(v) == "payload_too_large"


def test_preview_exposes_editable_and_hash(root):
    preview = fsview.read_preview(root, "sub/a.txt")
    assert preview["editable"] is True
    assert preview["sha256"] == hashlib.sha256("привет".encode()).hexdigest()
    assert fsview.read_preview(root, "bin.dat")["editable"] is False
