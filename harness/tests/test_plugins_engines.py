"""S138-01: EnginesSpec, проверка совместимости и exact-version exemption (P1-CORE)."""

from __future__ import annotations

import pytest
from sqwidix.plugins import (
    EnginesCheck,
    EnginesSpec,
    PluginEnginesError,
    PluginManifest,
    check_engines,
    harness_version,
)


def manifest(engines: str = "", **overrides) -> PluginManifest:
    data = {"id": "demo.plugin", "name": "Demo", "version": "1.0.0", "engines": engines}
    data.update(overrides)
    return PluginManifest.from_dict(data)


@pytest.mark.parametrize(
    "spec,version,expected",
    [
        (">=1.0.0", "1.0.0", True),
        (">=1.0.0", "0.9.9", False),
        (">1.0.0", "1.0.0", False),
        (">1.0.0", "1.0.1", True),
        ("<=1.0.0", "1.0.0", True),
        ("<=1.0.0", "1.0.1", False),
        ("<1.0.0", "1.0.0", False),
        ("<1.0.0", "0.9.9", True),
        ("=1.0.0", "1.0.0", True),
        ("==1.0.0", "1.0.0", True),
        ("=1.0.0", "1.0.1", False),
        ("!=1.0.0", "1.0.0", False),
        ("!=1.0.0", "1.0.1", True),
        ("*", "0.0.1", True),
        ("*", "99.99.99", True),
    ],
)
def test_all_operators_and_boundaries(spec: str, version: str, expected: bool):
    assert EnginesSpec.parse(spec).matches(version) is expected


def test_comma_is_and():
    spec = EnginesSpec.parse(">=1.2.3,<2.0.0")
    assert spec.matches("1.9.9") is True
    assert spec.matches("2.0.0") is False


def test_whitespace_is_and():
    spec = EnginesSpec.parse(">=1.2.3   <2.0.0")
    assert spec.matches("1.5.0") is True
    assert spec.matches("2.0.0") is False


def test_operator_may_be_separated_by_spaces():
    spec = EnginesSpec.parse(">= 1.2.3 , < 2.0.0")
    assert spec.matches("1.5.0") is True
    assert spec.matches("1.0.0") is False


@pytest.mark.parametrize(
    "garbage",
    ["", "   ", ">=1.0", "1.0.0", "~>1.0.0", ">=1.0.0 || <2.0.0", ">=1.0.0-beta",
     "= ", "* >=1.0.0", "*1.0.0", ">=1.0.0,"],
)
def test_invalid_engines_syntax(garbage: str):
    with pytest.raises(PluginEnginesError) as exc:
        EnginesSpec.parse(garbage)
    assert exc.value.code == "plugin_engines_invalid"


def test_matches_rejects_invalid_current_version():
    with pytest.raises(PluginEnginesError):
        EnginesSpec.parse(">=1.0.0").matches("1.0")


def test_check_compatible_has_no_event():
    result = check_engines(manifest(">=1.0.0 <2.0.0"), "1.5.0")
    assert isinstance(result, EnginesCheck)
    assert result.ok and result.event is None
    assert result.current == "1.5.0" and result.required == ">=1.0.0 <2.0.0"


def test_check_incompatible_event_has_versions():
    result = check_engines(manifest(">=2.0.0"), "1.5.0")
    assert not result.ok
    assert result.event == "plugin_engines_incompatible"
    assert "2.0.0" in result.detail and "1.5.0" in result.detail


def test_exact_version_exemption_is_allowed_but_visible():
    result = check_engines(manifest(">=9.0.0", exempt=["0.1.5"]), "0.1.5")
    assert result.ok
    assert result.event == "plugin_engines_exempt"
    assert "0.1.5" in result.detail


def test_exemption_does_not_apply_to_other_versions():
    result = check_engines(manifest(">=9.0.0", exempt=["0.1.5"]), "0.1.4")
    assert not result.ok and result.event == "plugin_engines_incompatible"


def test_package_without_engines_is_invalid():
    result = check_engines(manifest("", kind="package"), "0.1.5")
    assert not result.ok and result.event == "plugin_engines_invalid"
    assert "engines" in result.detail


def test_legacy_without_engines_is_wildcard():
    result = check_engines(manifest("", kind="hooks"), "0.1.5")
    assert result.ok and result.event is None and result.required == "*"


def test_invalid_manifest_engines_is_invalid_event():
    result = check_engines(manifest(">=0.1"), "0.1.5")
    assert not result.ok and result.event == "plugin_engines_invalid"


def test_invalid_current_version_is_invalid_event():
    result = check_engines(manifest(">=1.0.0"), "1.5")
    assert not result.ok and result.event == "plugin_engines_invalid"


def test_real_harness_version_is_checked():
    current = harness_version()
    assert EnginesSpec.parse(f">={current}").matches(current)
    compatible = check_engines(manifest(">=0.1.0"))
    assert compatible.ok and compatible.current == current
    incompatible = check_engines(manifest(">=99.0.0"))
    assert not incompatible.ok and incompatible.event == "plugin_engines_incompatible"
    assert incompatible.current == current


def test_emit_receives_event_and_failure_does_not_break_check():
    events: list[dict] = []
    result = check_engines(manifest(">=99.0.0"), "0.1.5", emit=events.append)
    assert events == [{
        "event": "plugin_engines_incompatible", "plugin": "demo.plugin",
        "current": "0.1.5", "required": ">=99.0.0",
    }]
    assert result.event == "plugin_engines_incompatible"

    def broken(event: dict) -> None:
        raise RuntimeError("sink down")

    assert check_engines(manifest(">=99.0.0"), "0.1.5", emit=broken).ok is False
