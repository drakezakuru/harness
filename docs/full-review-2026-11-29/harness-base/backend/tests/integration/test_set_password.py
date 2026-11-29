"""Первичная настройка пароля владельца: команда задаёт пароль, вход работает, смена гасит сессии (PostgreSQL)."""

import os
import uuid

import httpx
import pytest

from swarmdeck import set_password
from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.config import ConfigError
from swarmdeck.services.owner_sessions import OwnerSessions

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=53)


async def test_the_command_sets_a_password_that_logs_in_and_a_change_ends_old_sessions(sessionmaker):
    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"c" * 32)
    app = create_app(sessionmaker, CookieSessionAuthenticator(sessions), owner_sessions=sessions, feed_signing_key=b"k" * 32)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 1)), base_url="https://t") as client:
        assert (await client.post("/api/auth/login", json={"password": "synthetic-first-pass", "remember": False})).status_code in (401, 403)
        await set_password.apply(sessions, "synthetic-first-pass")
        assert (await client.post("/api/auth/login", json={"password": "synthetic-first-pass", "remember": False})).status_code == 200
        assert (await client.get("/api/auth/session")).status_code == 200
        await set_password.apply(sessions, "synthetic-second-pass")
        assert (await client.get("/api/auth/session")).status_code == 401  # смена пароля закрыла прежнюю сессию
        assert (await client.post("/api/auth/login", json={"password": "synthetic-first-pass", "remember": False})).status_code in (401, 403)
        assert (await client.post("/api/auth/login", json={"password": "synthetic-second-pass", "remember": False})).status_code == 200


def test_the_password_is_read_from_a_private_file_only(tmp_path):
    path = tmp_path / "pw"
    path.write_bytes(b"synthetic-file-password\n")
    os.chmod(path, 0o600)
    assert set_password.read_password({"SWARMDECK_NEW_PASSWORD_FILE": str(path)}) == "synthetic-file-password"
    os.chmod(path, 0o644)
    with pytest.raises(ConfigError):
        set_password.read_password({"SWARMDECK_NEW_PASSWORD_FILE": str(path)})


def test_a_short_password_is_refused_without_echoing_it(monkeypatch, tmp_path, capsys):
    path = tmp_path / "pw"
    path.write_bytes(b"short")
    os.chmod(path, 0o600)
    monkeypatch.setenv("SWARMDECK_NEW_PASSWORD_FILE", str(path))
    assert set_password.main() == 2
    assert "short" not in capsys.readouterr().err
