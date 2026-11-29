"""services.files: чистые помощники — id, имена, корни, чтение по дескриптору, проверка содержимого."""

import os
import uuid

import pytest

from swarmdeck.services import files
from swarmdeck.services.artifacts import ArtifactClassification
from swarmdeck.wire.errors import ErrorCode, SwarmError

SECRET = "sk-" + "a" * 40


def code_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        call(*args, **kwargs)
    return info.value.code


def test_as_uuid_accepts_uuid_and_string_and_refuses_the_rest():
    value = uuid.UUID(int=5)
    assert files._as_uuid(value) is value and files._as_uuid(str(value)) == value
    for bad in ("не-uuid", None, 5):
        assert code_of(files._as_uuid, bad) == ErrorCode.validation_error


def test_classification_accepts_enum_and_value_only():
    assert files._classification("secret") is ArtifactClassification.secret
    assert files._classification(ArtifactClassification.owner_private) is ArtifactClassification.owner_private
    assert code_of(files._classification, "public-ish") == ErrorCode.validation_error


@pytest.mark.parametrize("name", ["../escape", "/abs/path", "a/../../b", "a\x00b", ""])
def test_safe_name_refuses_traversal_absolute_and_empty_names(name):
    with pytest.raises(SwarmError):
        files._safe_name(name)


def test_safe_name_refuses_secrets_in_the_name_and_keeps_good_paths():
    assert files._safe_name("notes/today.md") == "notes/today.md"
    with pytest.raises(SwarmError):
        files._safe_name(f"{SECRET}.txt")


def test_root_path_matches_by_uuid_whatever_the_key_type(tmp_path):
    root = uuid.UUID(int=9)
    assert files._root_path({str(root): tmp_path}, root) == tmp_path
    assert files._root_path({root: str(tmp_path)}, root) == tmp_path
    assert code_of(files._root_path, {uuid.UUID(int=1): tmp_path}, root) == ErrorCode.not_found
    assert code_of(files._root_path, {"bad": tmp_path}, root) == ErrorCode.validation_error


def test_open_root_needs_a_real_directory_and_refuses_symlinks_and_missing(tmp_path):
    fd = files._open_root(tmp_path)
    os.close(fd)
    plain = tmp_path / "file"
    plain.write_text("x")
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    for bad in (plain, link, tmp_path / "нет"):
        assert code_of(files._open_root, bad) == ErrorCode.dependency_unavailable


def test_open_root_without_o_path_support_is_dependency_unavailable(tmp_path, monkeypatch):
    monkeypatch.delattr(files.os, "O_PATH", raising=False)
    assert code_of(files._open_root, tmp_path) == ErrorCode.dependency_unavailable


def test_hash_bytes_is_prefixed_sha256():
    assert files._hash_bytes(b"") == "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_read_fd_reads_from_the_start_in_chunks_and_enforces_the_limit(tmp_path):
    path = tmp_path / "data"
    payload = os.urandom(files._CHUNK_SIZE * 2 + 7)
    path.write_bytes(payload)
    fd = os.open(path, os.O_RDONLY)
    try:
        os.lseek(fd, 10, os.SEEK_SET)  # смещение сбрасывается
        assert files._read_fd(fd, max_bytes=len(payload)) == payload
        assert code_of(files._read_fd, fd, max_bytes=len(payload) - 1) == ErrorCode.payload_too_large
    finally:
        os.close(fd)


def test_validate_content_encodes_checks_type_size_and_secrets():
    plain = ArtifactClassification.owner_private
    assert files._validate_content("привет", plain) == "привет".encode()
    assert code_of(files._validate_content, b"bytes", plain) == ErrorCode.validation_error
    assert code_of(files._validate_content, "x" * (files.MAX_FILE_BYTES + 1), plain) == ErrorCode.payload_too_large
    with pytest.raises(SwarmError):
        files._validate_content(f"token {SECRET}", plain)
    assert files._validate_content(f"token {SECRET}", ArtifactClassification.secret).startswith(b"token ")


# --- чтение и подготовка файлов в корне ---

import hashlib  # noqa: E402
from types import SimpleNamespace  # noqa: E402


def meta(root_id, name, content: bytes):
    return SimpleNamespace(
        root_id=str(root_id), relative_name=name, bytes=len(content), content_digest="sha256:" + hashlib.sha256(content).hexdigest(),
    )


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "root"
    path.mkdir()
    return path


ROOT_ID = uuid.UUID(int=21)


@pytest.mark.parametrize(
    ("name", "expected"),
    [("a.html", "text/html"), ("a.HTM", "text/html"), ("a.json", "application/json"), ("a.md", "text/markdown"), ("a.markdown", "text/markdown"),
     ("a.svg", "image/svg+xml"), ("a.txt", "text/plain"), ("a.py", "text/plain"), ("README", "text/plain"), ("a.bin", "text/plain"), ("a.png", "text/plain")],
)
def test_text_mime_type_maps_known_suffixes_and_falls_back_to_plain_text(name, expected):
    assert files._text_mime_type(name) == expected


def test_read_file_content_returns_text_for_a_file_that_matches_its_metadata(root):
    content = "привет\n".encode()
    (root / "notes").mkdir()
    (root / "notes" / "a.txt").write_bytes(content)
    assert files.read_file_content({ROOT_ID: root}, meta(ROOT_ID, "notes/a.txt", content)) == "привет\n"


def test_read_file_content_refuses_a_file_changed_after_the_metadata_was_taken(root):
    (root / "a.txt").write_bytes(b"new!")
    for stale in (meta(ROOT_ID, "a.txt", b"old"), meta(ROOT_ID, "a.txt", b"new?")):  # другой размер / тот же размер, другой хеш
        assert code_of(files.read_file_content, {ROOT_ID: root}, stale) == ErrorCode.dependency_unavailable


def test_read_file_content_refuses_non_utf8_bytes(root):
    raw = b"\xff\xfe\x00"
    (root / "b.bin").write_bytes(raw)
    assert code_of(files.read_file_content, {ROOT_ID: root}, meta(ROOT_ID, "b.bin", raw)) == ErrorCode.dependency_unavailable


def test_read_file_content_refuses_links_directories_missing_files_and_unsafe_names(root, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("секрет")
    (root / "link.txt").symlink_to(outside)
    (root / "dir").mkdir()
    for name in ("link.txt", "dir", "нет.txt", "../outside.txt", "/abs.txt"):
        with pytest.raises(SwarmError):
            files.read_file_content({ROOT_ID: root}, meta(ROOT_ID, name, "секрет".encode()))


def test_read_file_content_for_an_unknown_root_is_not_found(root):
    assert code_of(files.read_file_content, {}, meta(ROOT_ID, "a.txt", b"x")) == ErrorCode.not_found


def test_stage_file_writes_a_private_exclusive_temporary_file_next_to_the_target(root):
    (root / "notes").mkdir()
    files._stage_file(root, "notes/a.txt", ".a.txt.staging", "данные".encode())
    staged = root / "notes" / ".a.txt.staging"
    assert staged.read_bytes() == "данные".encode() and (os.stat(staged).st_mode & 0o777) == 0o600
    assert code_of(files._stage_file, root, "notes/a.txt", ".a.txt.staging", b"x") == ErrorCode.dependency_unavailable  # O_EXCL: чужой временный файл не затирается
    assert staged.read_bytes() == "данные".encode()


def test_stage_file_refuses_a_missing_parent_and_a_traversing_name(root):
    with pytest.raises(SwarmError):
        files._stage_file(root, "нет-каталога/a.txt", ".s", b"x")
    with pytest.raises(SwarmError):
        files._stage_file(root, "../a.txt", ".s", b"x")
    assert not list(root.rglob(".s"))


def test_stage_file_refuses_when_there_is_not_enough_free_space_or_inodes(root, monkeypatch):
    from dontdo.guards import space

    for stat in (space.FsStat(free_bytes=5, free_inodes=10), space.FsStat(free_bytes=100, free_inodes=0)):
        monkeypatch.setattr(space, "statvfs", lambda path, stat=stat: stat)
        assert code_of(files._stage_file, root, "a.txt", ".s", b"x" * 10) == ErrorCode.resource_wait
        assert not (root / ".s").exists()
    monkeypatch.setattr(space, "statvfs", lambda path: space.FsStat(free_bytes=100, free_inodes=0, inodes_tracked=False))
    files._stage_file(root, "a.txt", ".s", b"x" * 10)  # ФС без таблицы inode: проверяются только байты
    assert (root / ".s").read_bytes() == b"x" * 10


def test_remove_staged_file_deletes_it_and_never_raises_or_follows_links(root, tmp_path):
    (root / ".s").write_bytes(b"x")
    files._remove_staged_file(root, "a.txt", ".s")
    assert not (root / ".s").exists()
    files._remove_staged_file(root, "a.txt", ".s")  # повторное удаление безвредно
    files._remove_staged_file(tmp_path / "нет-корня", "a.txt", ".s")
    files._remove_staged_file(root, "../a.txt", ".s")
    target = tmp_path / "keep.txt"
    target.write_text("остаётся")
    (root / ".link").symlink_to(target)
    files._remove_staged_file(root, "a.txt", ".link")  # удаляется сама ссылка, но не её цель
    assert target.read_text() == "остаётся"
