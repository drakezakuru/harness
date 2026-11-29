"""Приём ключа: проверка входных полей до обращения к БД (сессия не нужна — любой отказ происходит раньше)."""

from datetime import UTC, datetime

import pytest

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.services.credentials import ingest_credential
from swarmdeck.wire.errors import ErrorCode, SwarmError

KEYS = CryptoKeyRing({1: b"m" * 32}, 1)
SECRET = "synthetic-" + "secret-" + "x" * 24
LEAK = "sk-" + "Ab3dE6gH" * 5


async def ingest(**changes):
    values = {"provider": "acme", "kind": "api_key", "label": "Ключ", "secret": SECRET, "master_keys": KEYS, "hmac_key": b"h" * 32,
              "actor_id": "owner", "owner_authorized": True, **changes}
    return await ingest_credential(None, **values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"provider": "Acme"}, "provider"), ({"provider": ""}, "provider"), ({"provider": "a b"}, "provider"), ({"provider": "a" * 70}, "provider"), ({"provider": 5}, "provider"),
        ({"kind": "password"}, "kind"), ({"kind": ""}, "kind"),
        ({"label": ""}, "label"), ({"label": " пробелы по краям "}, "label"), ({"label": "я" * 70}, "label"), ({"label": 5}, "label"),
        ({"provenance": "x" * 3000}, "provenance"), ({"provenance": 5}, "provenance"),
        ({"expires_at": datetime(2030, 1, 1)}, "expires_at"),  # без часового пояса
        ({"hmac_version": 0}, "hmac_version"), ({"hmac_version": True}, "hmac_version"), ({"hmac_version": "1"}, "hmac_version"),
        ({"zone": "elsewhere"}, "zone"),
        ({"actor_id": ""}, "actor_id"), ({"actor_id": "a" * 200}, "actor_id"), ({"actor_id": 5}, "actor_id"),
    ],
)
async def test_a_malformed_field_is_named_in_the_refusal(changes, field):
    with pytest.raises(SwarmError) as error:
        await ingest(**changes)
    assert error.value.code is ErrorCode.validation_error and error.value.field_errors[0].field == field


@pytest.mark.parametrize("field", ["label", "provenance", "actor_id"])
async def test_a_secret_in_metadata_is_refused_and_never_echoed(field):
    with pytest.raises(SwarmError) as error:
        await ingest(**{field: f"вот ключ {LEAK}"})
    assert LEAK not in repr(error.value) and LEAK not in str(error.value)


async def test_an_owner_zone_key_needs_the_owner_flag_and_a_harvested_one_needs_the_claim_path():
    with pytest.raises(SwarmError) as owner:
        await ingest(owner_authorized=False)
    assert owner.value.code is ErrorCode.forbidden
    with pytest.raises(SwarmError) as harvested:
        await ingest(zone="harvested", harvested_at=datetime(2026, 10, 12, tzinfo=UTC))  # без доверенного приёмника и согласия
    assert harvested.value.code in {ErrorCode.forbidden, ErrorCode.approval_required}


@pytest.mark.parametrize("secret", ["", "x" * 20000, b"\xff\xfe\xfd", "с\x00екрет-" + "x" * 20])
async def test_an_unusable_secret_is_refused(secret):
    with pytest.raises(SwarmError) as error:
        await ingest(secret=secret)
    assert error.value.code in {ErrorCode.validation_error, ErrorCode.payload_too_large}
