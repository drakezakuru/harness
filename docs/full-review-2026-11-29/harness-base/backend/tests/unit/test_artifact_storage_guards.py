"""ArtifactStorage: корень и подкаталоги — только настоящие каталоги с правами 0700, без symlink; помощники метаданных."""

import os
import stat
import uuid

import pytest

from swarmdeck.services import artifacts
from swarmdeck.services.artifacts import ArtifactClassification, ArtifactStorage, PinKind
from swarmdeck.wire.errors import ErrorCode, SwarmError


def code_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        call(*args, **kwargs)
    return info.value.code


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_storage_creates_a_private_root_and_tightens_a_wide_existing_one(tmp_path):
    fresh = ArtifactStorage(tmp_path / "a" / "b")
    assert mode(fresh.root) == 0o700
    wide = tmp_path / "wide"
    wide.mkdir()
    os.chmod(wide, 0o755)
    assert mode(ArtifactStorage(wide).root) == 0o700


def test_storage_refuses_a_file_or_a_symlink_as_root(tmp_path):
    plain = tmp_path / "file"
    plain.write_text("x")
    assert code_of(ArtifactStorage, plain) == ErrorCode.dependency_unavailable
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert code_of(ArtifactStorage, link) == ErrorCode.dependency_unavailable


def test_storage_records_trusted_producers_as_uuids_and_refuses_garbage(tmp_path):
    producer = uuid.uuid4()
    assert ArtifactStorage(tmp_path / "s", trusted_model_safe_producers=[str(producer)]).trusted_model_safe_producers == frozenset({producer})
    assert code_of(ArtifactStorage, tmp_path / "t", trusted_model_safe_producers=["не-uuid"]) == ErrorCode.validation_error


def test_root_fd_refuses_a_root_whose_mode_was_widened_or_that_vanished(tmp_path):
    storage = ArtifactStorage(tmp_path / "root")
    os.close(storage._root_fd())
    os.chmod(storage.root, 0o755)
    assert code_of(storage._root_fd) == ErrorCode.dependency_unavailable
    os.chmod(storage.root, 0o700)
    storage.root.rmdir()
    assert code_of(storage._root_fd) == ErrorCode.dependency_unavailable


def test_root_fd_refuses_a_root_replaced_by_a_symlink(tmp_path):
    storage = ArtifactStorage(tmp_path / "root")
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    storage.root.rmdir()
    storage.root.symlink_to(other)
    assert code_of(storage._root_fd) == ErrorCode.dependency_unavailable


def test_directory_helper_creates_private_subdirectories_and_refuses_wide_or_linked_ones(tmp_path):
    storage = ArtifactStorage(tmp_path / "root")
    root_fd = storage._root_fd()
    try:
        fd = storage._directory(root_fd, "ab", create=True)
        os.close(fd)
        assert mode(storage.root / "ab") == 0o700
        os.close(storage._directory(root_fd, "ab", create=True))  # повторное создание безвредно
        os.chmod(storage.root / "ab", 0o755)
        assert code_of(storage._directory, root_fd, "ab", create=False) == ErrorCode.dependency_unavailable
        assert code_of(storage._directory, root_fd, "нет", create=False) == ErrorCode.dependency_unavailable
        target = tmp_path / "elsewhere"
        target.mkdir()
        (storage.root / "lnk").symlink_to(target)
        assert code_of(storage._directory, root_fd, "lnk", create=True) == ErrorCode.dependency_unavailable
    finally:
        os.close(root_fd)


def test_write_all_writes_everything_in_chunks(tmp_path):
    path = tmp_path / "blob"
    data = os.urandom(300_000)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        ArtifactStorage._write_all(fd, data)
    finally:
        os.close(fd)
    assert path.read_bytes() == data


def test_helpers_convert_identifiers_and_enums_or_report_validation_error():
    value = uuid.uuid4()
    assert artifacts._as_uuid(value) is value and artifacts._as_uuid(str(value)) == value
    for bad in ("x", None, 5):
        assert code_of(artifacts._as_uuid, bad) == ErrorCode.validation_error
    assert artifacts._classification("secret") is ArtifactClassification.secret
    assert code_of(artifacts._classification, "public") == ErrorCode.validation_error
    assert code_of(artifacts._pin_kind, "forever") == ErrorCode.validation_error
    first = next(iter(PinKind))
    assert artifacts._pin_kind(first) is first and artifacts._pin_kind(first.value) is first


@pytest.mark.parametrize("media", ["text/plain", "image/png", "application/json", "text/html", "image/svg+xml", "application/pdf"])
def test_allowed_media_types_pass_metadata_check(media):
    artifacts._checked_metadata(media, ArtifactClassification.owner_private)


@pytest.mark.parametrize("media", ["application/x-sh", "text/x-python", "", None, 5, "TEXT/PLAIN", "video/mp4"])
def test_other_media_types_are_refused(media):
    assert code_of(artifacts._checked_metadata, media, ArtifactClassification.owner_private) == ErrorCode.validation_error
