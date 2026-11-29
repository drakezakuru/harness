"""Проверка адреса и имён источника: что можно записать как base_url, цены и алиасы (SSRF, секреты, форма)."""

import uuid
from decimal import Decimal

import pytest

from swarmdeck.services import sources
from swarmdeck.services.sources import _base_url, _price, _validate_names
from swarmdeck.wire.errors import ErrorCode, SwarmError

KEY = "sk-" + "Ab3dE6gH" * 5


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://api.acme.example/v1", "https://api.acme.example/v1"),
        ("https://api.acme.example/v1/", "https://api.acme.example/v1"),
        ("https://API.Acme.Example:443/v1", "https://api.acme.example/v1"),
        ("https://api.acme.example/v1/models/", "https://api.acme.example/v1/models"),
        ("https://8.8.8.8/v1", "https://8.8.8.8/v1"),
        ("https://api.acme.example", "https://api.acme.example"),
    ],
)
def test_an_ordinary_provider_address_is_normalized(raw, expected):
    assert _base_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://api.acme.example/v1",  # без TLS
        "ftp://api.acme.example/v1",
        "https://user:pass@api.acme.example/v1",  # учётные данные в адресе
        "https://api.acme.example/v1?key=1",  # запрос
        "https://api.acme.example/v1#frag",
        "https://127.0.0.1/v1", "https://[::1]/v1", "https://0.0.0.0/v1",  # петля (имя localhost отсекается при соединении, по разрешению DNS)
        "https://api.acme.example:8443/v1",  # нестандартный порт
        "https://169.254.169.254/latest",  # метаданные облака
        "https://10.0.0.5/v1", "https://192.168.1.1/v1",  # частные сети
        "https://api.acme.example/v1/" + KEY,  # секрет в пути
        "https://" + "a" * 3000 + ".example/v1",  # слишком длинный
        "", "not a url", "https:///v1",
    ],
)
def test_unsafe_or_malformed_provider_addresses_are_refused(raw):
    with pytest.raises(SwarmError):
        _base_url(raw)


def test_a_non_string_address_is_refused():
    for bad in (None, 5, b"https://api.acme.example"):
        with pytest.raises(SwarmError):
            _base_url(bad)


def test_a_loopback_address_is_accepted_only_for_a_bridge_on_the_allowlist():
    with pytest.raises(SwarmError):
        _base_url("http://127.0.0.1:12007/v1", "provider")  # обычный источник — только публичный TLS-адрес
    with pytest.raises(SwarmError):
        _base_url("http://127.0.0.1:12007/v1", "bridge")  # мост вне списка SWARMDECK_BRIDGE_URLS не разрешён


@pytest.mark.parametrize(("raw", "expected"), [(None, None), ("0", Decimal("0")), (1, Decimal(1)), ("0.0015", Decimal("0.0015")), (Decimal("2.5"), Decimal("2.5"))])
def test_prices_are_non_negative_finite_decimals(raw, expected):
    assert _price(raw, "p") == expected


@pytest.mark.parametrize("raw", ["-1", "abc", "NaN", "Infinity", "-Infinity", "1000000000000", [], object()])
def test_other_prices_are_refused(raw):
    with pytest.raises(SwarmError) as error:
        _price(raw, "input_price_usd_per_million")
    assert error.value.field_errors[0].field == "input_price_usd_per_million"


def test_model_aliases_are_deduplicated_in_order_and_checked_for_form_and_secrets():
    assert _validate_names(["fast", "kimi-k3", "fast", "org/model:free+x"], "model_aliases") == ["fast", "kimi-k3", "org/model:free+x"]
    assert _validate_names([], "model_aliases") == []
    for bad in (["пробел нельзя"], [" lead"], ["a b"], ["-start"], [""], [5], "fast", [KEY], ["x" * 129]):
        with pytest.raises(SwarmError):
            _validate_names(bad, "model_aliases")
    with pytest.raises(SwarmError):
        _validate_names([f"m{i}" for i in range(129)], "model_aliases")  # больше 128 имён


def test_only_https_is_accepted_for_provider_sources_so_a_key_never_travels_in_clear_text():
    with pytest.raises(SwarmError) as error:
        _base_url("http://api.acme.example/v1")
    assert error.value.field_errors[0].field == "base_url"


def test_uuid_helper_accepts_uuid_and_text_and_names_the_bad_field():
    value = uuid.UUID(int=3)
    assert sources._uuid(value, "credential_id") == value and sources._uuid(str(value), "credential_id") == value
    for bad in ("не-uuid", None, 5, ""):
        with pytest.raises(SwarmError) as info:
            sources._uuid(bad, "credential_id")
        assert info.value.code == ErrorCode.validation_error and info.value.field_errors[0].field == "credential_id"


@pytest.mark.parametrize(("raw", "expected"), [("0", 0), ("7", 7), (12, 12)])
def test_revision_helper_accepts_non_negative_numbers_or_numeric_text(raw, expected):
    assert sources._revision(raw) == expected


@pytest.mark.parametrize("raw", ["-1", "abc", "1.5", "", -1, True, 1.5, None])
def test_revision_helper_refuses_everything_else(raw):
    with pytest.raises(SwarmError) as info:
        sources._revision(raw, "revision")
    assert info.value.code == ErrorCode.validation_error and info.value.field_errors[0].field == "revision"
