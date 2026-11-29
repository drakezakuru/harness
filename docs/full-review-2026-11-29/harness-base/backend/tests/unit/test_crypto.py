from __future__ import annotations

import os
import uuid

import pytest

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
    load_key_reference,
    read_external_key,
    rewrap_secret,
    validate_distinct_keys,
    validate_secret,
)


@pytest.fixture
def crypto_material() -> tuple[str, bytes, bytes]:
    value = "credential-" + os.urandom(32).hex()
    return value, os.urandom(32), os.urandom(32)


def test_aes_gcm_round_trip_hides_secret_from_ciphertext_and_repr(crypto_material) -> None:
    value, key, hmac_key = crypto_material
    validate_distinct_keys(key, hmac_key)
    credential_id = uuid.uuid4()
    ring = CryptoKeyRing({1: key}, current_version=1)
    encrypted = encrypt_secret(value, credential_id, "owner", 1, key=key, key_version=1)

    assert value.encode() not in encrypted.ciphertext
    assert len(encrypted.nonce) == 12
    assert encrypted.crypto_version == "aes-256-gcm-v1"
    assert value not in repr(encrypted)
    assert value not in repr(SecretValue(value))
    assert value not in str(SecretValue(value))

    decrypted = decrypt_secret(encrypted, credential_id, "owner", 1, keys=ring)
    try:
        assert decrypted.reveal_bytes() == value.encode()
    finally:
        decrypted.clear()


@pytest.mark.parametrize(
    ("credential_id", "zone", "secret_version"),
    [
        (uuid.UUID(int=1), "owner", 1),
        (uuid.UUID(int=0), "harvested", 1),
        (uuid.UUID(int=0), "owner", 2),
    ],
)
def test_authenticated_data_substitution_fails(
    crypto_material: tuple[str, bytes, bytes],
    credential_id: uuid.UUID,
    zone: str,
    secret_version: int,
) -> None:
    value, key, _ = crypto_material
    original_id = uuid.UUID(int=0)
    encrypted = encrypt_secret(value, original_id, "owner", 1, key=key, key_version=1)
    ring = CryptoKeyRing({1: key}, current_version=1)

    with pytest.raises(CryptoError) as caught:
        decrypt_secret(encrypted, credential_id, zone, secret_version, keys=ring)
    assert value not in str(caught.value)


@pytest.mark.parametrize("damage", ["ciphertext", "nonce", "tag"])
def test_ciphertext_nonce_and_tag_tampering_fails(
    crypto_material: tuple[str, bytes, bytes], damage: str
) -> None:
    value, key, _ = crypto_material
    encrypted = encrypt_secret(value, uuid.UUID(int=4), "owner", 1, key=key, key_version=1)
    if damage == "ciphertext":
        ciphertext = bytes([encrypted.ciphertext[0] ^ 1]) + encrypted.ciphertext[1:]
        changed = EncryptedSecret(ciphertext, encrypted.nonce, 1)
    elif damage == "nonce":
        nonce = bytes([encrypted.nonce[0] ^ 1]) + encrypted.nonce[1:]
        changed = EncryptedSecret(encrypted.ciphertext, nonce, 1)
    else:
        ciphertext = encrypted.ciphertext[:-1] + bytes([encrypted.ciphertext[-1] ^ 1])
        changed = EncryptedSecret(ciphertext, encrypted.nonce, 1)
    with pytest.raises(CryptoError):
        decrypt_secret(
            changed,
            uuid.UUID(int=4),
            "owner",
            1,
            keys=CryptoKeyRing({1: key}, current_version=1),
        )


def test_key_rotation_keeps_old_version_readable_until_rewrapped(
    crypto_material: tuple[str, bytes, bytes],
) -> None:
    value, old_key, _ = crypto_material
    new_key = os.urandom(32)
    credential_id = uuid.uuid4()
    old_only = CryptoKeyRing({1: old_key}, current_version=1)
    both = CryptoKeyRing({1: old_key, 2: new_key}, current_version=2)
    old_ciphertext = encrypt_secret(value, credential_id, "harvested", 7, key=old_key, key_version=1)

    rewrapped = rewrap_secret(
        old_ciphertext,
        credential_id,
        "harvested",
        7,
        keys=both,
        new_key_version=2,
    )
    before = decrypt_secret(old_ciphertext, credential_id, "harvested", 7, keys=old_only)
    after = decrypt_secret(rewrapped, credential_id, "harvested", 7, keys=both)
    try:
        assert before.reveal_bytes() == after.reveal_bytes() == value.encode()
        assert old_ciphertext.key_version == 1
        assert rewrapped.key_version == 2
    finally:
        before.clear()
        after.clear()


def test_fingerprint_comparison_and_key_separation(crypto_material: tuple[str, bytes, bytes]) -> None:
    value, key, hmac_key = crypto_material
    marker = fingerprint_secret(value, hmac_key)
    assert marker == fingerprint_secret(SecretValue(value), hmac_key)
    assert constant_time_equal(marker, marker)
    assert not constant_time_equal(marker, fingerprint_secret(value + "x", hmac_key))
    with pytest.raises(CryptoConfigurationError):
        validate_distinct_keys(key, key)


def test_master_key_file_requires_private_permissions_and_exact_length(tmp_path) -> None:
    key_path = tmp_path / "master.key"
    key_path.write_bytes(os.urandom(32))
    key_path.chmod(0o600)
    assert len(read_external_key(key_path)) == 32

    key_path.chmod(0o644)
    with pytest.raises(CryptoConfigurationError):
        read_external_key(key_path)

    key_path.chmod(0o600)
    key_path.write_bytes(os.urandom(31))
    with pytest.raises(CryptoConfigurationError):
        read_external_key(key_path)


def test_env_variable_is_a_file_reference(tmp_path, monkeypatch) -> None:
    key_path = tmp_path / "master.key"
    key_path.write_bytes(os.urandom(32))
    key_path.chmod(0o600)
    monkeypatch.setenv("SWARMDECK_MASTER_KEY_FILE", str(key_path))
    assert load_key_reference("SWARMDECK_MASTER_KEY_FILE") == key_path.read_bytes()

    monkeypatch.setenv("SWARMDECK_MASTER_KEY_FILE", "not-a-key-file")
    with pytest.raises(CryptoConfigurationError):
        load_key_reference("SWARMDECK_MASTER_KEY_FILE")


@pytest.mark.parametrize("invalid", ["", " ", "  value", "value ", "x\n", "a\x00b"])
def test_secret_validation_rejects_empty_and_whitespace_traps(invalid: str) -> None:
    with pytest.raises(ValueError):
        validate_secret(invalid)


def test_secret_limit_is_measured_in_utf8_bytes() -> None:
    assert len(validate_secret("я" * (16 * 1024 // 2))) == 16 * 1024
    with pytest.raises(ValueError):
        validate_secret("я" * (16 * 1024 // 2 + 1))


def test_request_marker_is_keyed_and_metadata_bound(crypto_material) -> None:
    value, _, hmac_key = crypto_material
    first = fingerprint_secret_request(value, {"provider": "provider"}, hmac_key)
    replay = fingerprint_secret_request(value, {"provider": "provider"}, hmac_key)
    changed = fingerprint_secret_request(value, {"provider": "other"}, hmac_key)
    assert first == replay
    assert first != changed
    assert value.encode() not in first
