import pytest
from pydantic import TypeAdapter, ValidationError

from swarmdeck.wire import types as t


def test_text_fields_reject_nul_because_postgresql_cannot_store_it():
    adapter = TypeAdapter(t.text_max(100))
    assert adapter.validate_python("a\nb\tc") == "a\nb\tc"
    with pytest.raises(ValidationError):
        adapter.validate_python("a\x00b")


ID = TypeAdapter(t.ID)
REV = TypeAdapter(t.Revision)
MONEY = TypeAdapter(t.Money)
TIME = TypeAdapter(t.Time)
DIGEST = TypeAdapter(t.Digest)
CURSOR = TypeAdapter(t.Cursor)
COUNT = TypeAdapter(t.Count)

UUID_OK = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


@pytest.mark.parametrize("value", [UUID_OK, t.new_id()])
def test_id_accepts_lowercase_hyphenated_uuid(value):
    assert ID.validate_python(value) == value


@pytest.mark.parametrize(
    "value",
    [UUID_OK.upper(), UUID_OK.replace("-", ""), "{" + UUID_OK + "}", "g" * 36, "", 7, None],
)
def test_id_rejects_everything_else(value):
    with pytest.raises(ValidationError):
        ID.validate_python(value)


@pytest.mark.parametrize("value", ["0", "1", "42", str(t.INT64_MAX)])
def test_revision_accepts_decimal_strings_up_to_int64(value):
    assert REV.validate_python(value) == value


@pytest.mark.parametrize("value", ["", "01", "-1", "1.0", " 1", "1 ", str(t.INT64_MAX + 1), 5, "٣"])
def test_revision_rejects_non_canonical_numbers(value):
    with pytest.raises(ValidationError):
        REV.validate_python(value)


@pytest.mark.parametrize("value", ["0", "49", "0.75", "0.123456789012", "999999999999.999999999999"])
def test_money_accepts_decimal_strings(value):
    assert MONEY.validate_python(value) == value


@pytest.mark.parametrize(
    "value", ["", "-1", "1e3", ".5", "5.", "0.1234567890123", "1000000000000", "0.5 ", 0.5, 1]
)
def test_money_rejects_floats_exponents_and_overflow(value):
    with pytest.raises(ValidationError):
        MONEY.validate_python(value)


def test_time_requires_utc_microseconds_and_real_calendar_date():
    ok = "2026-10-08T22:55:17.522000Z"
    assert TIME.validate_python(ok) == ok
    for bad in [
        "2026-10-08T22:55:17Z",
        "2026-10-08T22:55:17.522+00:00",
        "2026-02-30T00:00:00.000000Z",
        "2026-10-08 22:55:17.522000Z",
        "2026-13-01T00:00:00.000000Z",
    ]:
        with pytest.raises(ValidationError):
            TIME.validate_python(bad)


def test_time_roundtrip():
    dt = t.parse_time("2026-10-08T22:55:17.522000Z")
    assert t.format_time(dt) == "2026-10-08T22:55:17.522000Z"
    with pytest.raises(ValueError):
        t.format_time(dt.replace(tzinfo=None))


def test_digest_and_cursor():
    good = "sha256:" + "a" * 64
    assert DIGEST.validate_python(good) == good
    for bad in ["a" * 64, "sha256:" + "A" * 64, "sha256:" + "a" * 63, "sha1:" + "a" * 40]:
        with pytest.raises(ValidationError):
            DIGEST.validate_python(bad)
    raw = bytes(range(40))
    cursor = t.encode_cursor(raw)
    assert "=" not in cursor and CURSOR.validate_python(cursor) == cursor
    assert t.decode_cursor(cursor) == raw
    for bad in ["", "a=", "a b", "x" * 2049]:
        with pytest.raises(ValidationError):
            CURSOR.validate_python(bad)


def test_count_is_strict_integer_within_js_safe_range():
    assert COUNT.validate_python(0) == 0
    assert COUNT.validate_python(t.COUNT_MAX) == t.COUNT_MAX
    for bad in [-1, t.COUNT_MAX + 1, True, 1.5, "1"]:
        with pytest.raises(ValidationError):
            COUNT.validate_python(bad)


def test_money_conversion_uses_shortest_form_and_rounds_reserve_up():
    from decimal import Decimal

    assert t.decimal_to_money(Decimal("0.60")) == "0.6"
    assert t.decimal_to_money(Decimal("49")) == "49"
    assert t.decimal_to_money(Decimal("0E-12")) == "0"
    assert t.decimal_to_money(Decimal("0.1234567890121"), round_up=True) == "0.123456789013"
    with pytest.raises(ValueError):
        t.decimal_to_money(Decimal("0.1234567890121"))
    for bad in [Decimal("-0.1"), Decimal("NaN"), Decimal("Infinity"), Decimal("1E12")]:
        with pytest.raises(ValueError):
            t.decimal_to_money(bad)
    assert t.money_to_decimal("0.75") == Decimal("0.75")


def test_text_limit_counts_utf8_bytes():
    adapter = TypeAdapter(t.text_max(4))
    assert adapter.validate_python("abcd") == "abcd"
    assert adapter.validate_python("жж") == "жж"
    with pytest.raises(ValidationError):
        adapter.validate_python("жжж")
