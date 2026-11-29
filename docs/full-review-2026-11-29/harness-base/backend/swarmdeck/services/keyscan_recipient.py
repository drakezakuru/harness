"""Получатель ключей keyscan («Маратик»): адрес чата и токен бота — настройка владельца.

Почему файл, а не таблица: в проде схема 0093, миграции 0094 нет, а новые миграции
не делаются. Поэтому настройка живёт в JSON-файле вне БД, и токен в нём лежит только
шифром AES-256-GCM (`swarmdeck.core.crypto`), как прочие секреты проекта.

Бот `researchers/bots/keyscan-tg-live.py` читает два plaintext-файла:
`/etc/swarmdeck/secrets/keyscan/tg_bot.token` и `tg_chat_id` (права 600). Формат этих
файлов не меняется: после сохранения настроек сервис атомарно переписывает их, и бот
продолжает работать без правок. Наружу (в API и панель) токен не отдаётся — только
признак `token_set`.

Контракт:
  * `load()` → `{chat_id, token_set, updated_at}`;
  * `save(chat_id, token | None)` → тот же публичный снимок;
  * `resolve()` → `(token, chat_id)` для отправителя; если хранилища ещё нет, читает
    старые plaintext-файлы бота (совместимость при первом включении).

Ошибки типизированные и не содержат значений полей: токен не попадает ни в `repr`,
ни в текст исключения.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import stat
import tempfile
import uuid
from datetime import UTC, datetime
from typing import Any

from swarmdeck.core.crypto import (
    CryptoConfigurationError,
    CryptoError,
    CryptoKeyRing,
    EncryptedSecret,
    SecretValue,
    decrypt_secret,
    encrypt_secret,
    read_external_key,
)

STORE_ENV = "KEYSCAN_RECIPIENT_STORE"
DEFAULT_STORE_PATH = "/var/lib/swarmdeck/keyscan/recipient.json"
SECRETS_DIR = "/etc/swarmdeck/secrets/keyscan"
TOKEN_FILENAME = "tg_bot.token"
CHAT_FILENAME = "tg_chat_id"
STORE_VERSION = 1

# Постоянный идентификатор записи для AAD шифра: строка не живёт в БД credentials,
# поэтому UUID выводится из назначения, а не из случайного значения.
RECIPIENT_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck:keyscan:recipient")
ZONE = "owner"
SECRET_VERSION = 1

_CHAT_ID = re.compile(r"^-?\d{5,20}$")
_CHAT_USERNAME = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,31}$")
_TOKEN = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")
_TOKEN_MAX = 512
_STORE_MAX_BYTES = 64 * 1024
_PLAIN_MAX_BYTES = 4096


class RecipientError(RuntimeError):
    """Базовая ошибка получателя: текст общий, значения полей и токен не раскрываются."""

    code = "recipient_unavailable"

    def __init__(self, message: str = "Получатель ключей недоступен.") -> None:
        super().__init__(message)


class RecipientValidationError(RecipientError):
    """Адрес чата или токен не прошли проверку."""

    code = "validation_error"

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__("Некорректные данные получателя ключей.")

    def __repr__(self) -> str:
        return f"RecipientValidationError(field={self.field!r})"


class RecipientNotConfigured(RecipientError):
    """Ни хранилища, ни старых файлов бота нет: отправлять некуда."""

    code = "recipient_not_configured"

    def __init__(self) -> None:
        super().__init__("Получатель ключей не настроен.")


class RecipientStoreError(RecipientError):
    """Файл настроек нельзя прочитать или записать."""

    code = "recipient_store_unavailable"

    def __init__(self) -> None:
        super().__init__("Хранилище получателя ключей недоступно.")


class RecipientCorrupt(RecipientError):
    """Хранилище есть, но его структура или шифртекст повреждены."""

    code = "recipient_corrupt"

    def __init__(self) -> None:
        super().__init__("Хранилище получателя ключей повреждено.")


class RecipientCryptoError(RecipientError):
    """Ключ шифрования недоступен или зашифрованный токен не расшифровывается."""

    code = "recipient_crypto_unavailable"

    def __init__(self) -> None:
        super().__init__("Не удалось прочитать зашифрованный токен получателя.")


def _store_path(store_path: str | os.PathLike[str] | None) -> str:
    if store_path is not None:
        return os.fspath(store_path)
    return os.environ.get(STORE_ENV, "").strip() or DEFAULT_STORE_PATH


def _secrets_dir(secrets_dir: str | os.PathLike[str] | None) -> str:
    if secrets_dir is not None:
        return os.fspath(secrets_dir)
    return SECRETS_DIR


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _normalize_chat_id(value: object) -> str:
    if not isinstance(value, str):
        raise RecipientValidationError("chat_id")
    text = value.strip()
    if not (_CHAT_ID.fullmatch(text) or _CHAT_USERNAME.fullmatch(text)):
        raise RecipientValidationError("chat_id")
    return text


def _normalize_token(value: object) -> str | None:
    """Пустая строка — «не менять»; проверенный токен возвращается без краевых пробелов."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise RecipientValidationError("token")
    text = value.strip()
    if not text:
        return None
    if len(text) > _TOKEN_MAX or not _TOKEN.fullmatch(text):
        raise RecipientValidationError("token")
    return text


def _master_key_ring(keys: CryptoKeyRing | None) -> CryptoKeyRing:
    if keys is not None:
        if not isinstance(keys, CryptoKeyRing):
            raise RecipientCryptoError()
        return keys
    path = os.environ.get("SWARMDECK_MASTER_KEY_FILE", "").strip()
    if not path:
        raise RecipientCryptoError()
    try:
        return CryptoKeyRing({1: read_external_key(path)}, 1)
    except CryptoConfigurationError:
        raise RecipientCryptoError() from None


def _encrypt(token: str, keys: CryptoKeyRing | None) -> dict[str, Any]:
    ring = _master_key_ring(keys)
    secret: SecretValue | None = None
    try:
        secret = SecretValue(token)
        encrypted = encrypt_secret(
            secret,
            RECIPIENT_ID,
            ZONE,
            SECRET_VERSION,
            key=ring.key_for(ring.current_version),
            key_version=ring.current_version,
        )
    except CryptoError:
        raise RecipientCryptoError() from None
    finally:
        if secret is not None:
            secret.clear()
    return {
        "ciphertext": base64.b64encode(encrypted.ciphertext).decode("ascii"),
        "nonce": base64.b64encode(encrypted.nonce).decode("ascii"),
        "key_version": encrypted.key_version,
        "crypto_version": encrypted.crypto_version,
    }


def _decrypt(blob: dict[str, Any], keys: CryptoKeyRing | None) -> str:
    try:
        encrypted = EncryptedSecret(
            ciphertext=base64.b64decode(blob["ciphertext"], validate=True),
            nonce=base64.b64decode(blob["nonce"], validate=True),
            key_version=blob["key_version"],
            crypto_version=blob["crypto_version"],
        )
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise RecipientCorrupt() from None
    if not isinstance(encrypted.key_version, int) or isinstance(encrypted.key_version, bool):
        raise RecipientCorrupt()
    if not isinstance(encrypted.crypto_version, str):
        raise RecipientCorrupt()
    secret: SecretValue | None = None
    try:
        secret = decrypt_secret(
            encrypted, RECIPIENT_ID, ZONE, SECRET_VERSION, keys=_master_key_ring(keys)
        )
        return secret.reveal_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise RecipientCorrupt() from None
    except CryptoError:
        raise RecipientCryptoError() from None
    finally:
        if secret is not None:
            secret.clear()


def _token_blob(value: object) -> dict[str, Any] | None:
    """Структурная проверка блока токена: без декодирования и без ключа."""
    if not isinstance(value, dict):
        return None
    if not all(isinstance(value.get(key), str) for key in ("ciphertext", "nonce", "crypto_version")):
        return None
    version = value.get("key_version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        return None
    return value


def _read_store(path: str, *, tolerate_corrupt: bool = False) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise RecipientStoreError() from None
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            if tolerate_corrupt:
                return None
            raise RecipientCorrupt()
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(descriptor, 8192)
            if not chunk:
                break
            size += len(chunk)
            if size > _STORE_MAX_BYTES:
                if tolerate_corrupt:
                    return None
                raise RecipientCorrupt()
            chunks.append(chunk)
    except OSError:
        raise RecipientStoreError() from None
    finally:
        os.close(descriptor)
    try:
        value = json.loads(b"".join(chunks))
    except (ValueError, UnicodeDecodeError):
        if tolerate_corrupt:
            return None
        raise RecipientCorrupt() from None
    if not isinstance(value, dict) or value.get("version") != STORE_VERSION:
        if tolerate_corrupt:
            return None
        raise RecipientCorrupt()
    return value


def _read_plain(path: str) -> str:
    """Чтение plaintext-файла бота: отсутствие — пустая строка, ошибка — типизированная."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return ""
    except OSError:
        raise RecipientStoreError() from None
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            return ""
        data = os.read(descriptor, _PLAIN_MAX_BYTES)
    except OSError:
        raise RecipientStoreError() from None
    finally:
        os.close(descriptor)
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise RecipientCorrupt() from None


def _prepare_directory(directory: str) -> None:
    """Каталог для записи: свой создаём/держим 700, чужой не пере-chmod-им.

    `/etc/swarmdeck/secrets/keyscan` принадлежит root (служба получает доступ
    через ACL). `chmod` чужого каталога падал бы с PermissionError, поэтому
    права ужесточаем только у каталога, которым владеет текущий пользователь.
    """
    try:
        if not os.path.isdir(directory):
            os.makedirs(directory, mode=0o700, exist_ok=True)
        if os.stat(directory).st_uid == os.getuid():
            os.chmod(directory, 0o700)
        if not os.access(directory, os.W_OK | os.X_OK):
            raise RecipientStoreError()
    except OSError:
        raise RecipientStoreError() from None


def _fsync_directory(directory: str) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _atomic_write(path: str, data: bytes, *, mode: int = 0o600) -> None:
    """tmp в том же каталоге → fsync → replace → fsync каталога; целевой файл не бывает частичным."""
    directory = os.path.dirname(os.path.abspath(path))
    _prepare_directory(directory)
    descriptor: int | None = None
    temporary: str | None = None
    try:
        descriptor, temporary = tempfile.mkstemp(
            dir=directory, prefix=f".{os.path.basename(path)}.", suffix=".tmp"
        )
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
        _fsync_directory(directory)
    except OSError:
        raise RecipientStoreError() from None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _write_store(path: str, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    _atomic_write(path, data)


def load(*, store_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Публичный снимок настройки: только хранилище, токен не расшифровывается."""
    raw = _read_store(_store_path(store_path))
    if raw is None:
        return {"chat_id": "", "token_set": False, "updated_at": ""}
    chat_id = raw.get("chat_id")
    updated_at = raw.get("updated_at")
    if not isinstance(chat_id, str) or not isinstance(updated_at, str):
        raise RecipientCorrupt()
    token_set = _token_blob(raw.get("token")) is not None
    return {"chat_id": chat_id, "token_set": token_set, "updated_at": updated_at}


def save(
    chat_id: str,
    token: str | None = None,
    *,
    store_path: str | os.PathLike[str] | None = None,
    secrets_dir: str | os.PathLike[str] | None = None,
    keys: CryptoKeyRing | None = None,
) -> dict[str, Any]:
    """Сохранить получателя: шифртекст в хранилище, plaintext-файлы бота — атомарно.

    `token=None` или пустая строка — не менять сохранённый токен и не трогать
    `tg_bot.token`. При первом сохранении токен обязателен.
    """
    chat = _normalize_chat_id(chat_id)
    new_token = _normalize_token(token)
    path = _store_path(store_path)
    directory = _secrets_dir(secrets_dir)
    token_path = os.path.join(directory, TOKEN_FILENAME)

    previous = _read_store(path, tolerate_corrupt=True)
    previous_blob = _token_blob(previous.get("token")) if previous is not None else None
    if new_token is None and previous_blob is None:
        raise RecipientValidationError("token")

    updated_at = _now()
    payload: dict[str, Any] = {
        "version": STORE_VERSION,
        "chat_id": chat,
        "updated_at": updated_at,
    }
    if new_token is not None:
        payload["token"] = _encrypt(new_token, keys)
    elif previous_blob is not None:
        payload["token"] = previous_blob

    _write_store(path, payload)
    _atomic_write(os.path.join(directory, CHAT_FILENAME), chat.encode("utf-8"))
    if new_token is not None:
        _atomic_write(token_path, new_token.encode("utf-8"))
    return {"chat_id": chat, "token_set": True, "updated_at": updated_at}


def resolve(
    *,
    store_path: str | os.PathLike[str] | None = None,
    secrets_dir: str | os.PathLike[str] | None = None,
    keys: CryptoKeyRing | None = None,
) -> tuple[str, str]:
    """Токен и адрес чата для отправителя. Секрет возвращается только вызывающему коду."""
    path = _store_path(store_path)
    directory = _secrets_dir(secrets_dir)
    raw = _read_store(path)
    if raw is not None:
        chat_id = raw.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id:
            raise RecipientCorrupt()
        blob = _token_blob(raw.get("token"))
        if blob is None:
            raise RecipientNotConfigured()
        return _decrypt(blob, keys), chat_id

    token = _read_plain(os.path.join(directory, TOKEN_FILENAME))
    chat_id = _read_plain(os.path.join(directory, CHAT_FILENAME))
    if not token or not chat_id:
        raise RecipientNotConfigured()
    return token, chat_id
