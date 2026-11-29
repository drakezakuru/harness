"""db.bootstrap: запись секретных файлов и строки подключения — без сервера БД."""

import os
import stat
from urllib.parse import quote

import pytest

from swarmdeck.db import bootstrap

PASSWORD = "p@ss:w/rd #1"


def test_write_secret_creates_a_private_file_and_reports_it(tmp_path):
    written, kept = [], []
    bootstrap._write_secret(tmp_path, "csrf.key", b"x" * 40, written, kept)
    path = tmp_path / "csrf.key"
    assert path.read_bytes() == b"x" * 40 and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (written, kept) == (["csrf.key"], [])


def test_write_secret_never_overwrites_an_existing_file(tmp_path):
    (tmp_path / "master.key").write_bytes(b"old")
    written, kept = [], []
    bootstrap._write_secret(tmp_path, "master.key", b"new", written, kept)
    assert (tmp_path / "master.key").read_bytes() == b"old" and (written, kept) == ([], ["master.key"])


def test_write_secret_refuses_to_follow_a_symlink(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_bytes(b"keep")
    (tmp_path / "hmac.key").symlink_to(target)
    written, kept = [], []
    bootstrap._write_secret(tmp_path, "hmac.key", b"new", written, kept)
    assert target.read_bytes() == b"keep" and kept == ["hmac.key"]


def test_write_secret_does_not_widen_the_mode_under_a_permissive_umask(tmp_path):
    old = os.umask(0)
    try:
        bootstrap._write_secret(tmp_path, "feed.key", b"x", [], [])
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "feed.key").stat().st_mode) == 0o600


@pytest.mark.parametrize(("kind", "prefix"), [("app", "postgresql+asyncpg://"), ("retention", "postgresql+asyncpg://"), ("migrator", "postgresql://")])
def test_url_style_dsns_escape_user_password_and_database(kind, prefix):
    dsn = bootstrap._dsn(kind, "sw user", PASSWORD, "127.0.0.1", 5432, "sw db")
    assert dsn.startswith(prefix) and "@127.0.0.1:5432/" in dsn and dsn.endswith(quote("sw db"))
    assert quote("sw user") in dsn and quote(PASSWORD) in dsn and PASSWORD not in dsn


@pytest.mark.parametrize("kind", ["backup", "restore"])
def test_libpq_style_dsns_for_the_other_logins(kind):
    dsn = bootstrap._dsn(kind, "u", "pw", "/var/run/postgresql", 5433, "db")
    assert dsn == "host=/var/run/postgresql port=5433 user=u password=pw dbname=db"


def test_logins_and_key_files_are_consistent():
    suffixes = [login.suffix for login in bootstrap.LOGINS]
    assert len(set(suffixes)) == len(suffixes) and len({login.file for login in bootstrap.LOGINS}) == len(suffixes)
    assert all(login.member_of in bootstrap.GROUP_ROLES for login in bootstrap.LOGINS if login.member_of is not None)
    assert [login.suffix for login in bootstrap.LOGINS if login.createdb] == ["restore"]  # CREATEDB — только проверке восстановления
    assert {name: size for name, size in bootstrap.KEY_FILES.items() if size != 32} == {"csrf.key": 40, "feed.key": 40}
