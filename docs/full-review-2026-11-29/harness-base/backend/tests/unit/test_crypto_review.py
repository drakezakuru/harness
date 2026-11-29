"""Криптография C18: nonce не повторяется, сравнение HMAC — constant-time (мутации из ревью обязаны ловиться)."""

import os
import uuid

from swarmdeck.core import crypto
from swarmdeck.core.crypto import CryptoKeyRing, constant_time_equal, decrypt_secret, encrypt_secret


def test_every_encryption_of_the_same_secret_uses_a_fresh_nonce_and_a_different_ciphertext():
    key = os.urandom(32)
    credential_id = uuid.uuid4()
    sealed = [encrypt_secret("synthetic-" + "a" * 32, credential_id, "owner", 1, key=key, key_version=1) for _ in range(500)]
    assert len({item.nonce for item in sealed}) == len(sealed)
    assert len({item.ciphertext for item in sealed}) == len(sealed)
    assert all(len(item.nonce) == 12 for item in sealed)


def test_a_ciphertext_is_bound_to_its_credential_zone_and_version():
    key = os.urandom(32)
    ring = CryptoKeyRing({1: key}, 1)
    credential_id = uuid.uuid4()
    sealed = encrypt_secret("synthetic-" + "b" * 32, credential_id, "owner", 1, key=key, key_version=1)
    assert decrypt_secret(sealed, credential_id, "owner", 1, keys=ring).reveal_bytes() == ("synthetic-" + "b" * 32).encode()
    for other in (
        (uuid.uuid4(), "owner", 1),
        (credential_id, "harvested", 1),
        (credential_id, "owner", 2),
    ):
        try:
            decrypt_secret(sealed, *other, keys=ring)
        except crypto.CryptoError:
            continue
        raise AssertionError(f"расшифровка под чужой привязкой прошла: {other[1:]}")


def test_hmac_markers_are_compared_with_hmac_compare_digest(monkeypatch):
    calls = []
    real = crypto.hmac.compare_digest

    def spy(left, right):
        calls.append((len(left), len(right)))
        return real(left, right)

    monkeypatch.setattr(crypto.hmac, "compare_digest", spy)
    marker = os.urandom(32)
    assert constant_time_equal(marker, marker) is True
    assert constant_time_equal(marker, os.urandom(32)) is False
    assert calls == [(32, 32), (32, 32)]  # обычное `==` сюда не попадает
