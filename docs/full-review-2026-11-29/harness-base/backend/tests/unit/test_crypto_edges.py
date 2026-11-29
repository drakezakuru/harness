"""core.crypto: отказные ветки — ключи, валидация секретов, привязка AAD, подмена шифртекста, ротация."""

import dataclasses
import os
import uuid

import pytest

from swarmdeck.core import crypto
from swarmdeck.core.crypto import (
    CryptoConfigurationError,
    CryptoError,
    CryptoKeyRing,
    EncryptedSecret,
    SecretValue,
    constant_time_equal,
    decrypt_secret,
    encrypt_secret,
    fingerprint_secret,
    fingerprint_secret_request,
    load_crypto_key_ring,
    load_key_reference,
    read_external_key,
    rewrap_secret,
    validate_distinct_keys,
    validate_secret,
)

K1, K2 = b"1" * 32, b"2" * 32
CRED = uuid.UUID(int=77)


def ring(current=1):
    return CryptoKeyRing({1: K1, 2: K2}, current)


def sealed(secret="синтетический-секрет", *, zone="owner", version=1, key=K1, key_version=1, cred=CRED):
    return encrypt_secret(secret, cred, zone, version, key=key, key_version=key_version)


def key_file(tmp_path, content=K1, mode=0o600, name="key"):
    path = tmp_path / name
    path.write_bytes(content)
    os.chmod(path, mode)
    return path


# --- SecretValue ---

@pytest.mark.parametrize("value", [5, None, ["x"], "\ud800"])
def test_secret_value_rejects_non_text_and_unencodable(value):
    with pytest.raises(ValueError):
        SecretValue(value)


def test_secret_value_never_prints_and_clear_zeroes_the_buffer():
    secret = SecretValue("пароль")
    assert "пароль" not in repr(secret) and "пароль" not in str(secret)
    length = len(secret)
    secret.clear()
    assert secret.reveal_bytes() == b"\x00" * length


@pytest.mark.parametrize("kind", [bytes, bytearray, memoryview])
def test_secret_value_accepts_binary_types(kind):
    assert SecretValue(kind(b"abc")).reveal_bytes() == b"abc"


# --- CryptoKeyRing / внешние ключи ---

@pytest.mark.parametrize(
    "keys",
    [{0: K1}, {True: K1}, {"1": K1}, {1: b"short"}, {1: None}, {1: K1 + b"x"}],
)
def test_key_ring_rejects_bad_versions_and_key_material(keys):
    with pytest.raises(CryptoConfigurationError):
        CryptoKeyRing(keys, 1)


@pytest.mark.parametrize("current", [0, True, "1", 3])
def test_key_ring_requires_a_known_integer_current_version(current):
    with pytest.raises(CryptoConfigurationError):
        CryptoKeyRing({1: K1, 2: K2}, current)


def test_key_ring_repr_lists_versions_but_no_key_bytes_and_key_for_rejects_unknown():
    text = repr(ring(2))
    assert "current_version=2" in text and "versions=[1,2]" in text and "1111" not in text
    assert ring().key_for(2) == K2
    for bad in (3, 0, True, "1"):
        with pytest.raises(CryptoError):
            ring().key_for(bad)


def test_read_external_key_accepts_exactly_32_bytes_with_private_mode(tmp_path):
    assert read_external_key(key_file(tmp_path)) == K1


@pytest.mark.parametrize(
    ("content", "mode"),
    [(K1, 0o644), (K1, 0o640), (K1, 0o200), (b"x" * 31, 0o600), (b"x" * 33, 0o600), (b"", 0o600)],
)
def test_read_external_key_refuses_open_modes_and_wrong_sizes(tmp_path, content, mode):
    with pytest.raises(CryptoConfigurationError):
        read_external_key(key_file(tmp_path, content, mode))


def test_read_external_key_refuses_missing_symlink_and_directory(tmp_path):
    with pytest.raises(CryptoConfigurationError):
        read_external_key(tmp_path / "нет")
    target = key_file(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(CryptoConfigurationError):
        read_external_key(link)
    with pytest.raises(CryptoConfigurationError):
        read_external_key(tmp_path)


def test_load_key_reference_only_knows_two_variables_and_needs_a_path(tmp_path, monkeypatch):
    with pytest.raises(CryptoConfigurationError):
        load_key_reference("PATH")
    monkeypatch.delenv("SWARMDECK_MASTER_KEY_FILE", raising=False)
    with pytest.raises(CryptoConfigurationError):
        load_key_reference("SWARMDECK_MASTER_KEY_FILE")
    monkeypatch.setenv("SWARMDECK_HMAC_KEY_FILE", str(key_file(tmp_path)))
    assert load_key_reference("SWARMDECK_HMAC_KEY_FILE") == K1


def test_load_crypto_key_ring_reads_every_version_file(tmp_path):
    loaded = load_crypto_key_ring(2, {1: key_file(tmp_path, K1, name="a"), 2: key_file(tmp_path, K2, name="b")})
    assert loaded.key_for(1) == K1 and loaded.current_version == 2
    with pytest.raises(CryptoConfigurationError):
        load_crypto_key_ring(3, {1: key_file(tmp_path, K1, name="c")})


# --- валидация и отпечатки ---

@pytest.mark.parametrize(
    "value",
    [b"\xff\xfe", "", " пробел", "пробел ", "a\x00b", "a\rb", "a\nb", "x" * (crypto.MAX_SECRET_BYTES + 1)],
)
def test_validate_secret_rejects_boundary_whitespace_controls_size_and_bad_utf8(value):
    secret = SecretValue(value)
    with pytest.raises(ValueError):
        validate_secret(secret)
    assert set(secret.reveal_bytes()) <= {0}  # отвергнутое значение обнуляется


def test_validate_secret_keeps_inner_spaces_and_returns_the_same_wrapper():
    secret = SecretValue("a b")
    assert validate_secret(secret) is secret
    assert validate_secret("ключ").reveal_bytes() == "ключ".encode()


def test_fingerprint_is_keyed_deterministic_and_checks_key_and_input():
    first = fingerprint_secret("s", K1)
    assert first == fingerprint_secret(SecretValue("s"), K1) == fingerprint_secret(b"s", K1)
    assert first != fingerprint_secret("s", K2) and len(first) == 32
    for bad_key in (b"short", None):
        with pytest.raises(CryptoConfigurationError):
            fingerprint_secret("s", bad_key)
    for bad_secret in (5, "\ud800"):
        with pytest.raises(ValueError):
            fingerprint_secret(bad_secret, K1)


def test_request_fingerprint_binds_metadata_secret_and_key():
    base = fingerprint_secret_request("s", {"a": "1", "b": None}, K1)
    assert base == fingerprint_secret_request("s", {"b": None, "a": "1"}, K1)  # порядок ключей не важен
    assert base != fingerprint_secret_request("s", {"a": "2", "b": None}, K1)
    assert base != fingerprint_secret_request("t", {"a": "1", "b": None}, K1)
    assert base != fingerprint_secret_request("s", {"a": "1", "b": None}, K2)
    assert base != fingerprint_secret("s", K1)
    for bad_metadata in ({"a": {1, 2}}, {"a": "\ud800"}):
        with pytest.raises(CryptoConfigurationError):
            fingerprint_secret_request("s", bad_metadata, K1)
    with pytest.raises(CryptoConfigurationError):
        fingerprint_secret_request("s", {}, b"short")


def test_constant_time_equal_and_distinct_key_validation():
    assert constant_time_equal(b"ab", b"ab") and not constant_time_equal(b"ab", b"ac")
    validate_distinct_keys(K1, K2)
    for master, mac in ((K1, K1), (K1, b"short"), (b"short", K2), (bytearray(K1), K2), (K1, None)):
        with pytest.raises(CryptoConfigurationError):
            validate_distinct_keys(master, mac)


# --- шифрование ---

def test_round_trip_for_text_binary_and_empty_secret():
    for value in ("секрет", b"\x00\xff", ""):
        encrypted = sealed(value)
        assert decrypt_secret(encrypted, CRED, "owner", 1, keys=ring()).reveal_bytes() == (value.encode() if isinstance(value, str) else value)


def test_each_encryption_has_a_fresh_nonce_and_repr_hides_material():
    one, two = sealed(), sealed()
    assert one.nonce != two.nonce and one.ciphertext != two.ciphertext
    assert "ciphertext" not in repr(one) and "key_version=1" in repr(one)


@pytest.mark.parametrize(
    "kwargs",
    [{"key": b"short"}, {"key": None}, {"key_version": 0}, {"key_version": True}, {"key_version": "1"}],
)
def test_encrypt_refuses_bad_key_or_version(kwargs):
    with pytest.raises(CryptoConfigurationError):
        sealed(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [{"cred": "не-uuid"}, {"cred": None}, {"zone": "other"}, {"version": 0}, {"version": True}, {"version": "1"}],
)
def test_encrypt_refuses_bad_binding_fields(kwargs):
    with pytest.raises(CryptoError):
        sealed(**kwargs)


def test_encrypt_refuses_oversized_and_non_text_secrets():
    with pytest.raises(CryptoError):
        sealed(b"x" * (crypto.MAX_SECRET_BYTES + 1))
    with pytest.raises(ValueError):
        sealed(5)


@pytest.mark.parametrize(
    ("cred", "zone", "version"),
    [(uuid.UUID(int=78), "owner", 1), (CRED, "harvested", 1), (CRED, "owner", 2)],
)
def test_decrypt_fails_when_bound_row_zone_or_version_differ(cred, zone, version):
    with pytest.raises(CryptoError):
        decrypt_secret(sealed(), cred, zone, version, keys=ring())


def test_decrypt_fails_on_any_tampering_and_malformed_envelopes():
    good = sealed()
    flipped = bytes([good.ciphertext[0] ^ 1]) + good.ciphertext[1:]
    bad_tag = good.ciphertext[:-1] + bytes([good.ciphertext[-1] ^ 1])
    variants = [
        dataclasses.replace(good, ciphertext=flipped),
        dataclasses.replace(good, ciphertext=bad_tag),
        dataclasses.replace(good, ciphertext=good.ciphertext[:8]),
        dataclasses.replace(good, nonce=bytes([good.nonce[0] ^ 1]) + good.nonce[1:]),
        dataclasses.replace(good, nonce=good.nonce[:-1]),
        dataclasses.replace(good, crypto_version="aes-256-gcm-v0"),
        dataclasses.replace(good, key_version=2),
        dataclasses.replace(good, key_version=9),
    ]
    for variant in variants:
        with pytest.raises(CryptoError):
            decrypt_secret(variant, CRED, "owner", 1, keys=ring())
    assert decrypt_secret(good, CRED, "owner", 1, keys=ring()).reveal_bytes() == "синтетический-секрет".encode()


def test_decrypt_error_message_reveals_nothing():
    try:
        decrypt_secret(sealed("очень-секретное"), CRED, "owner", 2, keys=ring())
    except CryptoError as exc:
        assert "очень-секретное" not in str(exc) and str(exc) == "Операция с секретом не выполнена."


def test_rewrap_moves_to_the_new_key_and_keeps_the_binding():
    old = sealed(key=K1, key_version=1)
    new = rewrap_secret(old, CRED, "owner", 1, keys=ring(), new_key_version=2)
    assert new.key_version == 2 and new.ciphertext != old.ciphertext
    assert decrypt_secret(new, CRED, "owner", 1, keys=ring()).reveal_bytes() == "синтетический-секрет".encode()
    with pytest.raises(CryptoError):
        decrypt_secret(new, CRED, "owner", 2, keys=ring())


def test_rewrap_refuses_unknown_target_version_and_tampered_source():
    with pytest.raises(CryptoError):
        rewrap_secret(sealed(), CRED, "owner", 1, keys=ring(), new_key_version=9)
    broken = dataclasses.replace(sealed(), ciphertext=b"\x00" * 40)
    with pytest.raises(CryptoError):
        rewrap_secret(broken, CRED, "owner", 1, keys=ring(), new_key_version=2)


def test_missing_openssl_is_a_crypto_error_and_a_successful_load_is_cached(monkeypatch):
    monkeypatch.setattr(crypto, "_OPENSSL", None)
    monkeypatch.setattr(crypto.ctypes.util, "find_library", lambda name: None)
    with pytest.raises(CryptoError):
        sealed()
    monkeypatch.undo()
    first = crypto._openssl()
    assert crypto._openssl() is first


def test_unloadable_openssl_library_is_a_crypto_error(monkeypatch):
    monkeypatch.setattr(crypto, "_OPENSSL", None)
    monkeypatch.setattr(crypto.ctypes.util, "find_library", lambda name: "/нет/такой/libcrypto.so")
    with pytest.raises(CryptoError):
        crypto._openssl()


def test_encrypted_secret_is_a_frozen_dataclass():
    with pytest.raises(dataclasses.FrozenInstanceError):
        sealed().key_version = 5  # type: ignore[misc]
    assert isinstance(sealed(), EncryptedSecret)


class FlakyOpenSsl:
    """Обёртка над настоящей libcrypto: n-й вызов выбранной функции возвращает 0 (или бросает исключение)."""

    def __init__(self, real, fail_name, fail_call=1, *, raises=False):
        self.real, self.fail_name, self.fail_call, self.raises = real, fail_name, fail_call, raises
        self.calls: dict[str, int] = {}

    def __getattr__(self, name):
        target = getattr(self.real, name)

        def call(*args):
            self.calls[name] = self.calls.get(name, 0) + 1
            if name == self.fail_name and self.calls[name] == self.fail_call:
                if self.raises:
                    raise RuntimeError("сбой")
                return None if name == "EVP_CIPHER_CTX_new" else 0
            return target(*args)

        return call


ENCRYPT_FAILURES = [
    ("EVP_CIPHER_CTX_new", 1), ("EVP_EncryptInit_ex", 1), ("EVP_CIPHER_CTX_ctrl", 1), ("EVP_EncryptInit_ex", 2),
    ("EVP_EncryptUpdate", 1), ("EVP_EncryptUpdate", 2), ("EVP_EncryptFinal_ex", 1), ("EVP_CIPHER_CTX_ctrl", 2),
]
DECRYPT_FAILURES = [
    ("EVP_CIPHER_CTX_new", 1), ("EVP_DecryptInit_ex", 1), ("EVP_CIPHER_CTX_ctrl", 1), ("EVP_DecryptInit_ex", 2),
    ("EVP_DecryptUpdate", 1), ("EVP_DecryptUpdate", 2), ("EVP_CIPHER_CTX_ctrl", 2), ("EVP_DecryptFinal_ex", 1),
]


@pytest.mark.parametrize(("name", "call"), ENCRYPT_FAILURES)
@pytest.mark.parametrize("raises", [False, True])
def test_encrypt_maps_every_openssl_failure_to_crypto_error_and_frees_the_context(monkeypatch, name, call, raises):
    if raises and name == "EVP_CIPHER_CTX_new":
        pytest.skip("исключение до контекста — другая ветка")
    flaky = FlakyOpenSsl(crypto._openssl(), name, call, raises=raises)
    monkeypatch.setattr(crypto, "_openssl", lambda: flaky)
    with pytest.raises(CryptoError):
        sealed()
    expected_frees = 0 if name == "EVP_CIPHER_CTX_new" else 1
    assert flaky.calls.get("EVP_CIPHER_CTX_free", 0) == expected_frees


@pytest.mark.parametrize(("name", "call"), DECRYPT_FAILURES)
@pytest.mark.parametrize("raises", [False, True])
def test_decrypt_maps_every_openssl_failure_to_crypto_error_and_frees_the_context(monkeypatch, name, call, raises):
    if raises and name == "EVP_CIPHER_CTX_new":
        pytest.skip("исключение до контекста — другая ветка")
    encrypted = sealed()
    flaky = FlakyOpenSsl(crypto._openssl(), name, call, raises=raises)
    monkeypatch.setattr(crypto, "_openssl", lambda: flaky)
    with pytest.raises(CryptoError):
        decrypt_secret(encrypted, CRED, "owner", 1, keys=ring())
    expected_frees = 0 if name == "EVP_CIPHER_CTX_new" else 1
    assert flaky.calls.get("EVP_CIPHER_CTX_free", 0) == expected_frees
