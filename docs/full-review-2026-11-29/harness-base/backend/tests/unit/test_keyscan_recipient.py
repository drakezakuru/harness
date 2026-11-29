"""Получатель ключей keyscan: шифр в хранилище, права 600, атомарность, fallback и API.

Токен в тестах синтетический и собирается на лету, чтобы сам репозиторий не выглядел
как файл с настоящим секретом.
"""

from __future__ import annotations

import json
import stat
import uuid

import httpx
import pytest
from fastapi import FastAPI

from swarmdeck.api.app import error_response
from swarmdeck.api.auth import AuthContext, PrincipalKind
from swarmdeck.api.routes import keyscan
from swarmdeck.api.routes.keyscan import authenticate
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.services import keyscan_recipient
from swarmdeck.wire.errors import SwarmError

KEY = b"k" * 32
RING = CryptoKeyRing({1: KEY}, 1)
OTHER_RING = CryptoKeyRing({1: b"x" * 32}, 1)
# Telegram-подобная форма без настоящего значения: 9 цифр, двоеточие, 40 символов.
TOKEN = "123456789:" + "a" * 40
OTHER_TOKEN = "987654321:" + "b" * 40
CHAT = "-1001234567890"
API = "/api/keyscan/recipient"


@pytest.fixture
def paths(tmp_path):
    return tmp_path / "state" / "recipient.json", tmp_path / "secrets" / "keyscan"


def save(paths, chat=CHAT, token=TOKEN, *, keys=RING):
    store, secrets = paths
    return keyscan_recipient.save(
        chat, token, store_path=store, secrets_dir=secrets, keys=keys
    )


def test_save_encrypts_token_writes_600_and_bot_files(paths):
    view = save(paths)
    store, secrets = paths

    assert view["chat_id"] == CHAT and view["token_set"] is True and view["updated_at"]
    raw = store.read_text(encoding="utf-8")
    assert TOKEN not in raw and "a" * 40 not in raw
    document = json.loads(raw)
    assert document["version"] == 1
    assert document["token"]["crypto_version"] == "aes-256-gcm-v1"
    assert document["token"]["key_version"] == 1
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.parent.stat().st_mode) == 0o700

    # Формат файлов бота не изменился: он читает их через strip().
    assert (secrets / "tg_chat_id").read_text(encoding="utf-8") == CHAT
    assert (secrets / "tg_bot.token").read_text(encoding="utf-8") == TOKEN
    assert stat.S_IMODE((secrets / "tg_chat_id").stat().st_mode) == 0o600
    assert stat.S_IMODE((secrets / "tg_bot.token").stat().st_mode) == 0o600
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o700


def test_load_hides_token_and_resolve_returns_it(paths):
    save(paths)
    store, secrets = paths
    view = keyscan_recipient.load(store_path=store)
    assert set(view) == {"chat_id", "token_set", "updated_at"}
    assert view["chat_id"] == CHAT and view["token_set"] is True
    assert TOKEN not in json.dumps(view)
    assert keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=RING) == (TOKEN, CHAT)


def test_save_without_token_keeps_ciphertext_and_does_not_touch_bot_token_file(paths):
    save(paths)
    store, secrets = paths
    before = json.loads(store.read_text(encoding="utf-8"))["token"]
    (secrets / "tg_bot.token").write_text("sentinel", encoding="utf-8")

    view = save(paths, chat="-1009999999999", token=None)

    assert view["chat_id"] == "-1009999999999" and view["token_set"] is True
    assert json.loads(store.read_text(encoding="utf-8"))["token"] == before
    assert (secrets / "tg_bot.token").read_text(encoding="utf-8") == "sentinel"
    # Отправитель берёт токен из хранилища, а не из подменённого файла.
    assert keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=RING) == (
        TOKEN,
        "-1009999999999",
    )


@pytest.mark.parametrize("token", [None, "", "   "])
def test_first_save_requires_token(paths, token):
    with pytest.raises(keyscan_recipient.RecipientValidationError) as info:
        save(paths, token=token)
    assert info.value.field == "token"
    assert not paths[0].exists()


def test_second_save_rotates_the_token_in_store_and_bot_file(paths):
    save(paths)
    store, secrets = paths
    before = json.loads(store.read_text(encoding="utf-8"))["token"]
    view = save(paths, token=OTHER_TOKEN)
    assert view["token_set"] is True
    assert json.loads(store.read_text(encoding="utf-8"))["token"] != before
    assert (secrets / "tg_bot.token").read_text(encoding="utf-8") == OTHER_TOKEN
    assert keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=RING) == (
        OTHER_TOKEN,
        CHAT,
    )


def test_first_save_requires_token_even_if_legacy_files_exist(paths):
    store, secrets = paths
    secrets.mkdir(parents=True)
    (secrets / "tg_chat_id").write_text(CHAT, encoding="utf-8")
    (secrets / "tg_bot.token").write_text(TOKEN, encoding="utf-8")
    with pytest.raises(keyscan_recipient.RecipientValidationError):
        save(paths, token=None)
    assert not store.exists()


@pytest.mark.parametrize(
    "chat",
    ["", "1234", "123456789012345678901", "not-a-chat", "@", "@ab", "user@example.com", 12345],
)
def test_invalid_chat_id_is_rejected(paths, chat):
    with pytest.raises(keyscan_recipient.RecipientValidationError) as info:
        save(paths, chat=chat)  # type: ignore[arg-type]
    assert info.value.field == "chat_id"
    assert not paths[0].exists()


@pytest.mark.parametrize(
    "token",
    ["", "12345:" + "a" * 40, "123456789:" + "a" * 20, "123456789:" + "a" * 40 + "!", 12345],
)
def test_invalid_token_is_rejected(paths, token):
    with pytest.raises(keyscan_recipient.RecipientValidationError) as info:
        save(paths, token=token)  # type: ignore[arg-type]
    assert info.value.field == "token"
    assert not paths[0].exists()


def test_username_chat_id_is_accepted(paths):
    view = save(paths, chat="@maratik")
    assert view["chat_id"] == "@maratik"


def test_legacy_files_are_a_fallback_for_resolve_only(paths):
    store, secrets = paths
    secrets.mkdir(parents=True)
    (secrets / "tg_chat_id").write_text(CHAT, encoding="utf-8")
    (secrets / "tg_bot.token").write_text(TOKEN + "\n", encoding="utf-8")

    # load() — только хранилище: панель не выдаёт старые файлы за сохранённую настройку.
    assert keyscan_recipient.load(store_path=store) == {
        "chat_id": "",
        "token_set": False,
        "updated_at": "",
    }
    assert keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=RING) == (TOKEN, CHAT)


def test_missing_everything_is_not_configured(paths):
    store, secrets = paths
    assert keyscan_recipient.load(store_path=store) == {
        "chat_id": "",
        "token_set": False,
        "updated_at": "",
    }
    with pytest.raises(keyscan_recipient.RecipientNotConfigured):
        keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=RING)


def test_corrupt_store_is_typed_and_can_be_repaired_by_a_new_token(paths):
    store, secrets = paths
    store.parent.mkdir(parents=True)
    store.write_text("{broken", encoding="utf-8")
    with pytest.raises(keyscan_recipient.RecipientCorrupt):
        keyscan_recipient.load(store_path=store)
    with pytest.raises(keyscan_recipient.RecipientCorrupt):
        keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=RING)

    view = save(paths)
    assert view["token_set"] is True
    assert keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=RING) == (TOKEN, CHAT)


def test_wrong_or_missing_key_is_typed_and_never_leaks_the_token(paths):
    save(paths)
    store, secrets = paths
    with pytest.raises(keyscan_recipient.RecipientCryptoError) as info:
        keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=OTHER_RING)
    assert TOKEN not in str(info.value) and TOKEN not in repr(info.value)

    # Без ключа шифрования resolve тоже не расшифровывает и не печатает секрет.
    with pytest.raises(keyscan_recipient.RecipientCryptoError) as info:
        keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=None)
    assert TOKEN not in str(info.value) and TOKEN not in repr(info.value)


def test_failed_atomic_replace_keeps_previous_store_and_leaves_no_temp_files(paths, monkeypatch):
    save(paths)
    store, secrets = paths
    before = store.read_bytes()

    def boom(*args, **kwargs):
        raise OSError("replace failed")

    monkeypatch.setattr(keyscan_recipient.os, "replace", boom)
    with pytest.raises(keyscan_recipient.RecipientStoreError):
        save(paths, chat="-1009999999999", token=OTHER_TOKEN)

    assert store.read_bytes() == before
    assert list(store.parent.glob(".*.tmp")) == []


def test_store_path_comes_from_environment(tmp_path, monkeypatch):
    store = tmp_path / "custom" / "recipient.json"
    secrets = tmp_path / "secrets"
    monkeypatch.setenv("KEYSCAN_RECIPIENT_STORE", str(store))
    keyscan_recipient.save(CHAT, TOKEN, secrets_dir=secrets, keys=RING)
    assert store.exists()
    assert keyscan_recipient.load()["chat_id"] == CHAT


# --- API -------------------------------------------------------------------


def owner_ctx():
    return AuthContext(
        principal_id=uuid.uuid4(), principal_kind=PrincipalKind.owner, owner_id=uuid.uuid4()
    )


def service_ctx():
    return AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.service)


def app_for(auth, keys=RING):
    app = FastAPI()
    app.include_router(keyscan.router)
    app.add_exception_handler(SwarmError, error_response)
    app.dependency_overrides[authenticate] = lambda: auth
    app.state.credential_keys = keys
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def api_paths(tmp_path, monkeypatch):
    store = tmp_path / "state" / "recipient.json"
    secrets = tmp_path / "secrets" / "keyscan"
    monkeypatch.setenv("KEYSCAN_RECIPIENT_STORE", str(store))
    monkeypatch.setattr(keyscan_recipient, "SECRETS_DIR", str(secrets))
    return store, secrets


async def test_api_put_and_get_never_return_the_token(api_paths):
    store, secrets = api_paths
    async with app_for(owner_ctx()) as client:
        saved = await client.put(API, json={"chat_id": CHAT, "token": TOKEN})
        assert saved.status_code == 200
        assert set(saved.json()) == {"chat_id", "token_set", "updated_at"}
        assert saved.json()["chat_id"] == CHAT and saved.json()["token_set"] is True
        assert TOKEN not in saved.text and "a" * 40 not in saved.text
        assert saved.headers["Cache-Control"] == "no-store"

        loaded = await client.get(API)
        assert loaded.status_code == 200
        assert set(loaded.json()) == {"chat_id", "token_set", "updated_at"}
        assert TOKEN not in loaded.text

    assert TOKEN not in store.read_text(encoding="utf-8")
    assert (secrets / "tg_bot.token").read_text(encoding="utf-8") == TOKEN


async def test_api_token_is_optional_after_first_save(api_paths):
    async with app_for(owner_ctx()) as client:
        assert (await client.put(API, json={"chat_id": CHAT, "token": TOKEN})).status_code == 200
        second = await client.put(API, json={"chat_id": "@maratik"})
        assert second.status_code == 200 and second.json()["token_set"] is True
    store, secrets = api_paths
    assert keyscan_recipient.resolve(store_path=store, secrets_dir=secrets, keys=RING) == (
        TOKEN,
        "@maratik",
    )


@pytest.mark.parametrize("auth", [service_ctx()])
async def test_api_is_owner_only(api_paths, auth):
    store, _ = api_paths
    async with app_for(auth) as client:
        assert (await client.get(API)).status_code == 403
        assert (await client.put(API, json={"chat_id": CHAT, "token": TOKEN})).status_code == 403
    assert not store.exists()


async def test_api_validation_is_400_and_does_not_echo_values(api_paths):
    store, _ = api_paths
    async with app_for(owner_ctx()) as client:
        first = await client.put(API, json={"chat_id": CHAT})
        assert first.status_code == 400 and first.json() == {"ok": False, "error": "invalid_token"}
        assert TOKEN not in first.text

        bad_chat = await client.put(API, json={"chat_id": "not-a-chat", "token": TOKEN})
        assert bad_chat.status_code == 400 and bad_chat.json()["error"] == "invalid_chat_id"
        assert TOKEN not in bad_chat.text

        bad_token = await client.put(API, json={"chat_id": CHAT, "token": "bad-token"})
        assert bad_token.status_code == 400 and bad_token.json()["error"] == "invalid_token"
        assert "bad-token" not in bad_token.text

        extra = await client.put(API, json={"chat_id": CHAT, "token": TOKEN, "extra": 1})
        assert extra.status_code == 400 and extra.json() == {"ok": False, "error": "invalid_body"}
        assert TOKEN not in extra.text
    assert not store.exists()
