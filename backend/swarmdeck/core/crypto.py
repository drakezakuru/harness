"""Шифрование секретов и работа с внешними ключами."""

from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import hmac
import os
import stat
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

CRYPTO_VERSION = "aes-256-gcm-v1"
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
MAX_SECRET_BYTES = 16 * 1024

_EVP_CTRL_GCM_SET_IVLEN = 0x9
_EVP_CTRL_GCM_GET_TAG = 0x10
_EVP_CTRL_GCM_SET_TAG = 0x11
_OPENSSL: ctypes.CDLL | None = None


class CryptoConfigurationError(RuntimeError):
    """Внешний криптографический ключ нельзя безопасно использовать."""

    def __init__(self) -> None:
        super().__init__("Криптографическая конфигурация недоступна.")


class CryptoError(RuntimeError):
    """Зашифрованный секрет нельзя безопасно прочитать или записать."""

    def __init__(self) -> None:
        super().__init__("Операция с секретом не выполнена.")


class SecretValue:
    """Обёртка значения, которое нельзя случайно вывести через repr или str."""

    __slots__ = ("_buffer",)

    def __init__(self, value: str | bytes | bytearray | memoryview) -> None:
        if isinstance(value, str):
            try:
                encoded = value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("Некорректный секрет.") from None
        elif isinstance(value, (bytes, bytearray, memoryview)):
            encoded = bytes(value)
        else:
            raise ValueError("Некорректный секрет.")
        self._buffer = bytearray(encoded)

    @classmethod
    def _from_owned_buffer(cls, value: bytearray) -> SecretValue:
        secret = cls.__new__(cls)
        secret._buffer = value
        return secret

    def __repr__(self) -> str:
        return "SecretValue([REDACTED])"

    def __str__(self) -> str:
        return "[REDACTED]"

    def __len__(self) -> int:
        return len(self._buffer)

    def reveal_bytes(self) -> bytes:
        """Возвращает копию только для доверенного транспорта, который отправляет секрет."""
        return bytes(self._buffer)

    def clear(self) -> None:
        """Обнуляет принадлежащий обёртке буфер после завершения использования."""
        self._buffer[:] = b"\x00" * len(self._buffer)

    def _copy_for_crypto(self) -> bytes:
        return bytes(self._buffer)


@dataclass(frozen=True, slots=True, repr=False)
class EncryptedSecret:
    ciphertext: bytes = field(repr=False)
    nonce: bytes = field(repr=False)
    key_version: int
    crypto_version: str = CRYPTO_VERSION

    def __repr__(self) -> str:
        return (
            f"EncryptedSecret(key_version={self.key_version}, "
            f"crypto_version={self.crypto_version!r})"
        )


class CryptoKeyRing:
    """Набор внешних ключей с текущей версией для новых записей."""

    __slots__ = ("_keys", "current_version")

    def __init__(self, keys: Mapping[int, bytes], current_version: int) -> None:
        copied: dict[int, bytes] = {}
        for version, key in keys.items():
            if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                raise CryptoConfigurationError()
            try:
                material = bytes(key)
            except (TypeError, ValueError):
                raise CryptoConfigurationError() from None
            if len(material) != KEY_BYTES:
                raise CryptoConfigurationError()
            copied[version] = material
        if (
            isinstance(current_version, bool)
            or not isinstance(current_version, int)
            or current_version < 1
            or current_version not in copied
        ):
            raise CryptoConfigurationError()
        self._keys = copied
        self.current_version = current_version

    def __repr__(self) -> str:
        versions = ",".join(str(version) for version in sorted(self._keys))
        return f"CryptoKeyRing(current_version={self.current_version}, versions=[{versions}])"

    def key_for(self, version: int) -> bytes:
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise CryptoError()
        try:
            return self._keys[version]
        except KeyError:
            raise CryptoError() from None


def read_external_key(path: str | os.PathLike[str]) -> bytes:
    """Читает ровно 32 байта из отдельного файла с правами не шире 0600."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise CryptoConfigurationError() from None
    try:
        metadata = os.fstat(fd)
        mode = stat.S_IMODE(metadata.st_mode)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or (hasattr(os, "getuid") and metadata.st_uid != os.getuid())
            or mode & 0o077
            or not mode & 0o400
        ):
            raise CryptoConfigurationError()
        material = bytearray()
        while len(material) < KEY_BYTES + 1:
            chunk = os.read(fd, KEY_BYTES + 1 - len(material))
            if not chunk:
                break
            material.extend(chunk)
        if len(material) != KEY_BYTES:
            raise CryptoConfigurationError()
        return bytes(material)
    except OSError:
        raise CryptoConfigurationError() from None
    finally:
        os.close(fd)


def load_key_reference(variable: str) -> bytes:
    """Загружает ключ по переменной окружения, содержащей только путь к файлу."""
    if variable not in {"SWARMDECK_MASTER_KEY_FILE", "SWARMDECK_HMAC_KEY_FILE"}:
        raise CryptoConfigurationError()
    path = os.environ.get(variable)
    if not path:
        raise CryptoConfigurationError()
    return read_external_key(path)


def load_crypto_key_ring(
    current_version: int,
    key_files: Mapping[int, str | os.PathLike[str]],
) -> CryptoKeyRing:
    """Загружает текущий и предыдущие ключи для постепенной ротации."""
    keys = {version: read_external_key(path) for version, path in key_files.items()}
    return CryptoKeyRing(keys, current_version)


def _secret_bytes(secret: SecretValue | str | bytes | bytearray | memoryview) -> bytes:
    if isinstance(secret, SecretValue):
        return secret._copy_for_crypto()
    if isinstance(secret, str):
        try:
            return secret.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Некорректный секрет.") from None
    if isinstance(secret, (bytes, bytearray, memoryview)):
        return bytes(secret)
    raise ValueError("Некорректный секрет.")


def validate_secret(secret: SecretValue | str | bytes | bytearray | memoryview) -> SecretValue:
    """Проверяет UTF-8, размер и граничные пробелы без нормализации значения."""
    value = secret if isinstance(secret, SecretValue) else SecretValue(secret)
    encoded = value._copy_for_crypto()
    try:
        decoded = encoded.decode("utf-8")
    except UnicodeDecodeError:
        value.clear()
        raise ValueError("Некорректный секрет.") from None
    if (
        not encoded
        or len(encoded) > MAX_SECRET_BYTES
        or decoded != decoded.strip()
        or "\x00" in decoded
        or "\r" in decoded
        or "\n" in decoded
    ):
        value.clear()
        raise ValueError("Некорректный секрет.")
    return value


def fingerprint_secret(secret: SecretValue | str | bytes, hmac_key: bytes) -> bytes:
    """Строит HMAC-SHA256 для дедупликации, не возвращая исходное значение."""
    try:
        key = bytes(hmac_key)
    except (TypeError, ValueError):
        raise CryptoConfigurationError() from None
    if len(key) != KEY_BYTES:
        raise CryptoConfigurationError()
    raw = _secret_bytes(secret)
    return hmac.new(key, raw, hashlib.sha256).digest()


def fingerprint_secret_request(
    secret: SecretValue | str | bytes,
    metadata: Mapping[str, str | None],
    hmac_key: bytes,
) -> bytes:
    """Создаёт keyed marker запроса, включающий секрет и канонические metadata."""
    import json

    try:
        key = bytes(hmac_key)
        canonical = json.dumps(
            metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        raise CryptoConfigurationError() from None
    if len(key) != KEY_BYTES:
        raise CryptoConfigurationError()
    raw = _secret_bytes(secret)
    message = b"swarmdeck-secret-command-v1\\x00" + canonical + b"\\x00" + raw
    return hmac.new(key, message, hashlib.sha256).digest()


def constant_time_equal(left: bytes, right: bytes) -> bool:
    """Сравнивает HMAC-значения функцией constant-time."""
    return hmac.compare_digest(left, right)


def validate_distinct_keys(master_key: bytes, hmac_key: bytes) -> None:
    """Отклоняет повторное использование одного ключа для шифрования и HMAC."""
    if (
        not isinstance(master_key, bytes)
        or not isinstance(hmac_key, bytes)
        or len(master_key) != KEY_BYTES
        or len(hmac_key) != KEY_BYTES
    ):
        raise CryptoConfigurationError()
    if hmac.compare_digest(master_key, hmac_key):
        raise CryptoConfigurationError()


def _openssl() -> ctypes.CDLL:
    global _OPENSSL
    if _OPENSSL is not None:
        return _OPENSSL
    library = ctypes.util.find_library("crypto")
    if library is None:
        raise CryptoError()
    try:
        openssl = ctypes.CDLL(library)
        openssl.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        openssl.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
        openssl.EVP_aes_256_gcm.restype = ctypes.c_void_p
        openssl.EVP_EncryptInit_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        openssl.EVP_EncryptInit_ex.restype = ctypes.c_int
        openssl.EVP_EncryptUpdate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        openssl.EVP_EncryptUpdate.restype = ctypes.c_int
        openssl.EVP_EncryptFinal_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        openssl.EVP_EncryptFinal_ex.restype = ctypes.c_int
        openssl.EVP_DecryptInit_ex.argtypes = openssl.EVP_EncryptInit_ex.argtypes
        openssl.EVP_DecryptInit_ex.restype = ctypes.c_int
        openssl.EVP_DecryptUpdate.argtypes = openssl.EVP_EncryptUpdate.argtypes
        openssl.EVP_DecryptUpdate.restype = ctypes.c_int
        openssl.EVP_DecryptFinal_ex.argtypes = openssl.EVP_EncryptFinal_ex.argtypes
        openssl.EVP_DecryptFinal_ex.restype = ctypes.c_int
        openssl.EVP_CIPHER_CTX_ctrl.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        openssl.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
    except (AttributeError, OSError):
        raise CryptoError() from None
    _OPENSSL = openssl
    return openssl


def _aad(credential_id: uuid.UUID | str, zone: str, secret_version: int) -> bytes:
    try:
        canonical_id = str(uuid.UUID(str(credential_id)))
    except (ValueError, TypeError, AttributeError):
        raise CryptoError() from None
    if (
        zone not in {"owner", "harvested"}
        or isinstance(secret_version, bool)
        or not isinstance(secret_version, int)
        or secret_version < 1
    ):
        raise CryptoError()
    return f"swarmdeck-credential-v1:{canonical_id}:{zone}:{secret_version}".encode("ascii")


def encrypt_secret(
    secret: SecretValue | str | bytes | bytearray | memoryview,
    credential_id: uuid.UUID | str,
    zone: str,
    secret_version: int,
    *,
    key: bytes,
    key_version: int,
) -> EncryptedSecret:
    """Шифрует секрет AES-256-GCM с новым nonce и привязкой к строке/версии."""
    try:
        raw_key = bytes(key)
    except (TypeError, ValueError):
        raise CryptoConfigurationError() from None
    if (
        len(raw_key) != KEY_BYTES
        or isinstance(key_version, bool)
        or not isinstance(key_version, int)
        or key_version < 1
    ):
        raise CryptoConfigurationError()
    plaintext = _secret_bytes(secret)
    if len(plaintext) > MAX_SECRET_BYTES:
        raise CryptoError()
    nonce = os.urandom(NONCE_BYTES)
    associated = _aad(credential_id, zone, secret_version)
    openssl = _openssl()
    ctx = openssl.EVP_CIPHER_CTX_new()
    if not ctx:
        raise CryptoError()
    key_buffer = ctypes.create_string_buffer(raw_key, len(raw_key))
    nonce_buffer = ctypes.create_string_buffer(nonce, len(nonce))
    aad_buffer = ctypes.create_string_buffer(associated, len(associated))
    input_buffer = ctypes.create_string_buffer(plaintext, max(1, len(plaintext)))
    output_buffer = ctypes.create_string_buffer(max(1, len(plaintext) + 16))
    tag_buffer = ctypes.create_string_buffer(TAG_BYTES)
    try:
        cipher = openssl.EVP_aes_256_gcm()
        if not openssl.EVP_EncryptInit_ex(ctx, cipher, None, None, None):
            raise CryptoError()
        if not openssl.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_IVLEN, NONCE_BYTES, None):
            raise CryptoError()
        if not openssl.EVP_EncryptInit_ex(
            ctx,
            None,
            None,
            ctypes.cast(key_buffer, ctypes.c_void_p),
            ctypes.cast(nonce_buffer, ctypes.c_void_p),
        ):
            raise CryptoError()
        output_len = ctypes.c_int()
        if not openssl.EVP_EncryptUpdate(
            ctx, None, ctypes.byref(output_len), ctypes.cast(aad_buffer, ctypes.c_void_p), len(associated)
        ):
            raise CryptoError()
        if not openssl.EVP_EncryptUpdate(
            ctx,
            ctypes.cast(output_buffer, ctypes.c_void_p),
            ctypes.byref(output_len),
            ctypes.cast(input_buffer, ctypes.c_void_p),
            len(plaintext),
        ):
            raise CryptoError()
        total = output_len.value
        final_len = ctypes.c_int()
        if not openssl.EVP_EncryptFinal_ex(
            ctx,
            ctypes.cast(ctypes.byref(output_buffer, total), ctypes.c_void_p),
            ctypes.byref(final_len),
        ):
            raise CryptoError()
        total += final_len.value
        if not openssl.EVP_CIPHER_CTX_ctrl(
            ctx, _EVP_CTRL_GCM_GET_TAG, TAG_BYTES, ctypes.cast(tag_buffer, ctypes.c_void_p)
        ):
            raise CryptoError()
        return EncryptedSecret(output_buffer.raw[:total] + tag_buffer.raw[:TAG_BYTES], nonce, key_version)
    except CryptoError:
        raise
    except Exception:
        raise CryptoError() from None
    finally:
        openssl.EVP_CIPHER_CTX_free(ctx)
        ctypes.memset(key_buffer, 0, KEY_BYTES)
        ctypes.memset(input_buffer, 0, max(1, len(plaintext)))
        ctypes.memset(output_buffer, 0, max(1, len(plaintext) + 16))


def decrypt_secret(
    encrypted: EncryptedSecret,
    credential_id: uuid.UUID | str,
    zone: str,
    secret_version: int,
    *,
    keys: CryptoKeyRing,
) -> SecretValue:
    """Проверяет AES-GCM tag и возвращает обёртку без утечки в repr/ошибки."""
    if encrypted.crypto_version != CRYPTO_VERSION or len(encrypted.nonce) != NONCE_BYTES:
        raise CryptoError()
    if len(encrypted.ciphertext) < TAG_BYTES:
        raise CryptoError()
    associated = _aad(credential_id, zone, secret_version)
    raw_key = keys.key_for(encrypted.key_version)
    ciphertext = encrypted.ciphertext[:-TAG_BYTES]
    tag = encrypted.ciphertext[-TAG_BYTES:]
    openssl = _openssl()
    ctx = openssl.EVP_CIPHER_CTX_new()
    if not ctx:
        raise CryptoError()
    key_buffer = ctypes.create_string_buffer(raw_key, len(raw_key))
    nonce_buffer = ctypes.create_string_buffer(encrypted.nonce, len(encrypted.nonce))
    aad_buffer = ctypes.create_string_buffer(associated, len(associated))
    input_buffer = ctypes.create_string_buffer(ciphertext, max(1, len(ciphertext)))
    output_buffer = ctypes.create_string_buffer(max(1, len(ciphertext) + 16))
    tag_buffer = ctypes.create_string_buffer(tag, len(tag))
    try:
        cipher = openssl.EVP_aes_256_gcm()
        if not openssl.EVP_DecryptInit_ex(ctx, cipher, None, None, None):
            raise CryptoError()
        if not openssl.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_IVLEN, NONCE_BYTES, None):
            raise CryptoError()
        if not openssl.EVP_DecryptInit_ex(
            ctx,
            None,
            None,
            ctypes.cast(key_buffer, ctypes.c_void_p),
            ctypes.cast(nonce_buffer, ctypes.c_void_p),
        ):
            raise CryptoError()
        output_len = ctypes.c_int()
        if not openssl.EVP_DecryptUpdate(
            ctx, None, ctypes.byref(output_len), ctypes.cast(aad_buffer, ctypes.c_void_p), len(associated)
        ):
            raise CryptoError()
        if not openssl.EVP_DecryptUpdate(
            ctx,
            ctypes.cast(output_buffer, ctypes.c_void_p),
            ctypes.byref(output_len),
            ctypes.cast(input_buffer, ctypes.c_void_p),
            len(ciphertext),
        ):
            raise CryptoError()
        total = output_len.value
        if not openssl.EVP_CIPHER_CTX_ctrl(
            ctx, _EVP_CTRL_GCM_SET_TAG, TAG_BYTES, ctypes.cast(tag_buffer, ctypes.c_void_p)
        ):
            raise CryptoError()
        final_len = ctypes.c_int()
        if not openssl.EVP_DecryptFinal_ex(
            ctx,
            ctypes.cast(ctypes.byref(output_buffer, total), ctypes.c_void_p),
            ctypes.byref(final_len),
        ):
            raise CryptoError()
        total += final_len.value
        plaintext = bytearray(output_buffer.raw[:total])
        return SecretValue._from_owned_buffer(plaintext)
    except CryptoError:
        raise
    except Exception:
        raise CryptoError() from None
    finally:
        openssl.EVP_CIPHER_CTX_free(ctx)
        ctypes.memset(key_buffer, 0, KEY_BYTES)
        ctypes.memset(output_buffer, 0, max(1, len(ciphertext) + 16))


def rewrap_secret(
    encrypted: EncryptedSecret,
    credential_id: uuid.UUID | str,
    zone: str,
    secret_version: int,
    *,
    keys: CryptoKeyRing,
    new_key_version: int,
) -> EncryptedSecret:
    """Перешифровывает ключом новой версии, пока старый ключ остаётся доступен для чтения."""
    new_key = keys.key_for(new_key_version)
    plaintext = decrypt_secret(encrypted, credential_id, zone, secret_version, keys=keys)
    try:
        return encrypt_secret(
            plaintext,
            credential_id,
            zone,
            secret_version,
            key=new_key,
            key_version=new_key_version,
        )
    finally:
        plaintext.clear()
