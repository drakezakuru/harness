"""S138-03: capability-манифест, consent-гейт и store согласий (P3-CAP)."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqwidix.plugin_capabilities import (
    CAPABILITIES,
    CapabilityError,
    CapabilityStoreError,
    ConsentRecord,
    consent_store_path,
    find_consent,
    grant_consent,
    load_consents,
    missing_consent,
    parse_consent,
    require_consent,
    save_consents,
    utc_now_iso,
    validate_capabilities,
)


def _record(plugin_id: str = "demo.pack", digest: str = "a" * 64, **overrides) -> ConsentRecord:
    data = {
        "id": plugin_id,
        "sha256": digest,
        "capabilities": ["fs.write"],
        "granted_at": "2026-12-12T10:00:00Z",
    }
    data.update(overrides)
    return ConsentRecord(**data)


def _store(tmp_path: Path) -> Path:
    return consent_store_path(tmp_path)


def test_exactly_four_capability_ids():
    assert CAPABILITIES == ("tools.override", "network.egress", "fs.write", "hooks.install")


def test_validate_accepts_all_four_and_returns_canonical_order():
    assert validate_capabilities(list(CAPABILITIES)) == CAPABILITIES
    assert validate_capabilities(["hooks.install", "tools.override"]) == ("tools.override", "hooks.install")
    assert validate_capabilities([]) == ()


@pytest.mark.parametrize("value", ["fs.write", None, 1, {"fs.write": True}])
def test_validate_rejects_non_list(value):
    with pytest.raises(CapabilityError) as exc:
        validate_capabilities(value)
    assert exc.value.code == "capability_invalid"


@pytest.mark.parametrize("value", [["fs.write", "fs.write"], [1], [""]])
def test_validate_rejects_duplicates_and_non_strings(value):
    with pytest.raises(CapabilityError) as exc:
        validate_capabilities(value)
    assert exc.value.code == "capability_invalid"


@pytest.mark.parametrize("unknown", ["shell.exec", "filesystem.write", "network", "tools.override "])
def test_unknown_capability_is_fail_closed(unknown: str):
    with pytest.raises(CapabilityError) as exc:
        validate_capabilities([unknown])
    assert exc.value.code == "capability_unknown"
    assert "неизвестная capability" in str(exc.value)


def test_parse_consent_from_cli_string_and_sequence():
    assert parse_consent(None) == ()
    assert parse_consent("") == ()
    assert parse_consent("tools.override, fs.write") == ("tools.override", "fs.write")
    assert parse_consent(["fs.write"]) == ("fs.write",)


def test_parse_consent_rejects_unknown_id():
    with pytest.raises(CapabilityError) as exc:
        parse_consent("tools.override,shell.exec")
    assert exc.value.code == "capability_unknown"


def test_require_consent_full_and_extra_known_capability():
    assert require_consent(["fs.write"], ("fs.write",)) == ("fs.write",)
    assert require_consent(["fs.write"], ("fs.write", "network.egress")) == ("fs.write",)
    assert require_consent([], ()) == ()


def test_require_consent_missing_all_lists_exact_ids():
    with pytest.raises(CapabilityError) as exc:
        require_consent(["fs.write", "tools.override"], (), plugin_id="demo.pack")
    assert exc.value.code == "capability_consent_required"
    assert exc.value.missing == ("tools.override", "fs.write")
    assert "demo.pack" in str(exc.value)
    assert "tools.override, fs.write" in str(exc.value)


def test_require_consent_partial_lists_only_missing():
    with pytest.raises(CapabilityError) as exc:
        require_consent(["fs.write", "tools.override"], ("fs.write",))
    assert exc.value.code == "capability_consent_required"
    assert exc.value.missing == ("tools.override",)
    assert missing_consent(["fs.write", "tools.override"], "fs.write") == ("tools.override",)


def test_consent_store_roundtrip_is_0600_and_atomic(tmp_path: Path):
    store = _store(tmp_path)
    record = _record()
    save_consents(store, {record.id: record})
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    loaded = load_consents(store)
    assert loaded == {record.id: record}
    payload = json.loads(store.read_text(encoding="utf-8"))
    assert payload == {"version": 1, "consents": [record.to_dict()]}
    assert not list(store.parent.glob("*.tmp"))


def test_load_missing_store_is_empty(tmp_path: Path):
    assert load_consents(tmp_path / ".harness" / "plugin-consents.json") == {}


def test_grant_and_find_consent_tie_to_exact_sha(tmp_path: Path):
    store = _store(tmp_path)
    record = grant_consent(store, "demo.pack", "b" * 64, ["fs.write"])
    assert find_consent(store, "demo.pack", "b" * 64) == record
    assert find_consent(store, "demo.pack", "c" * 64) is None
    assert find_consent(store, "other.pack", "b" * 64) is None
    assert record.granted_at.endswith("Z")


def test_new_sha_replaces_consent_record(tmp_path: Path):
    store = _store(tmp_path)
    grant_consent(store, "demo.pack", "b" * 64, ["fs.write"], now=datetime(2026, 12, 12, 10, 0, tzinfo=UTC))
    second = grant_consent(
        store, "demo.pack", "c" * 64, ["fs.write", "tools.override"],
        now=datetime(2026, 12, 12, 11, 0, tzinfo=UTC),
    )
    records = load_consents(store)
    assert list(records) == ["demo.pack"]
    assert records["demo.pack"] == second
    assert records["demo.pack"].sha256 == "c" * 64
    assert records["demo.pack"].capabilities == ("tools.override", "fs.write")
    assert records["demo.pack"].granted_at == "2026-12-12T11:00:00Z"
    assert find_consent(store, "demo.pack", "b" * 64) is None


def test_grant_preserves_other_records(tmp_path: Path):
    store = _store(tmp_path)
    grant_consent(store, "one.pack", "1" * 64, ["fs.write"])
    grant_consent(store, "two.pack", "2" * 64, [])
    assert sorted(load_consents(store)) == ["one.pack", "two.pack"]


def test_malformed_store_is_rejected_and_not_overwritten(tmp_path: Path):
    store = _store(tmp_path)
    store.parent.mkdir(parents=True)
    store.write_text("{not json", encoding="utf-8")
    store.chmod(0o600)
    before = store.read_bytes()
    with pytest.raises(CapabilityStoreError) as exc:
        load_consents(store)
    assert exc.value.code == "capability_store_invalid"
    with pytest.raises(CapabilityStoreError):
        grant_consent(store, "demo.pack", "b" * 64, ["fs.write"])
    assert store.read_bytes() == before


def test_store_symlink_is_rejected(tmp_path: Path):
    target = tmp_path / "outside.json"
    target.write_text('{"version": 1, "consents": []}', encoding="utf-8")
    store = _store(tmp_path)
    store.parent.mkdir(parents=True)
    store.symlink_to(target)
    with pytest.raises(CapabilityStoreError):
        load_consents(store)
    with pytest.raises(CapabilityStoreError):
        grant_consent(store, "demo.pack", "b" * 64, ["fs.write"])
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1, "consents": []}


@pytest.mark.parametrize(
    "payload",
    [
        {"version": 1, "consents": [{"id": "demo.pack", "sha256": "a" * 64, "capabilities": [], "granted_at": "2026-12-12T10:00:00Z", "extra": 1}]},
        {"version": 1, "consents": [{"id": "demo.pack", "sha256": "a" * 64, "capabilities": ["shell.exec"], "granted_at": "2026-12-12T10:00:00Z"}]},
        {"version": 2, "consents": []},
        {"version": 1, "consents": [], "extra": []},
    ],
)
def test_store_structure_is_strict(tmp_path: Path, payload: dict):
    store = _store(tmp_path)
    store.parent.mkdir(parents=True)
    store.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(CapabilityStoreError):
        load_consents(store)


def test_consent_record_roundtrip_and_timestamp_validation():
    record = _record()
    assert ConsentRecord.from_dict(record.to_dict()) == record
    with pytest.raises(CapabilityStoreError):
        _record(granted_at="yesterday")
    with pytest.raises(CapabilityStoreError):
        _record(sha256="not-a-sha")


def test_utc_now_iso_is_canonical():
    assert utc_now_iso(datetime(2026, 12, 12, 10, 0, 0, 123456, tzinfo=UTC)) == "2026-12-12T10:00:00Z"
    naive = datetime(2026, 12, 12, 10, 0, 0)
    assert utc_now_iso(naive) == "2026-12-12T10:00:00Z"
