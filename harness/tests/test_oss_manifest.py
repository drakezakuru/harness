"""Контрактные тесты единого manifest-интерфейса open-core границы."""

from __future__ import annotations

import dataclasses
import hashlib
import json

import pytest

from harness.oss_manifest import (
    BOUNDARY_MARKER,
    MANIFEST_FORMAT,
    PUBLIC_CORE_MANIFEST,
    BoundaryError,
    SecretRef,
    assert_public_boundary,
    canonical_bytes,
    make_manifest,
    make_secret_ref,
    manifest_id,
    parse_canonical_bytes,
    parse_manifest,
)

GOLDEN = make_manifest(
    "demo",
    "public",
    "skill",
    capabilities=["memory", "skills"],
    skills=["review", "navigation"],
    entrypoint="harness.tools",
    version="2.1",
)
GOLDEN_BYTES = (
    '{"capabilities":["memory","skills"],"entrypoint":"harness.tools",'
    '"format":"harness-extension-v1","kind":"skill","name":"demo",'
    '"origin":"public","secret_refs":[],"skills":["navigation","review"],"version":"2.1"}'
)
KEY = "sk-" + "a" * 24


def test_golden_canonical_bytes_and_digest():
    data = canonical_bytes(GOLDEN)
    assert data == GOLDEN_BYTES.encode("utf-8")
    assert manifest_id(GOLDEN) == hashlib.sha256(GOLDEN_BYTES.encode("utf-8")).hexdigest()
    assert manifest_id(GOLDEN) == "245827bbf2b4bc97327b398590e2a98f0f4bf68e5e5aa5a22bc0531fe282b9e4"


def test_boundary_marker_and_format_are_stable():
    assert BOUNDARY_MARKER == "H-OSS-BOUNDARY"
    assert MANIFEST_FORMAT == "harness-extension-v1"


def test_permutations_do_not_change_id():
    shuffled = make_manifest(
        "demo",
        "public",
        "skill",
        capabilities=["skills", "memory"],
        skills=["navigation", "review"],
        entrypoint="harness.tools",
        version="2.1",
    )
    assert manifest_id(shuffled) == manifest_id(GOLDEN)
    with_refs_a = make_manifest(
        "x", "external", "keyscan",
        secret_refs=[make_secret_ref("B_KEY"), make_secret_ref("A_KEY")],
    )
    with_refs_b = make_manifest(
        "x", "external", "keyscan",
        secret_refs=[make_secret_ref("A_KEY"), make_secret_ref("B_KEY")],
    )
    assert manifest_id(with_refs_a) == manifest_id(with_refs_b)
    assert [ref.name for ref in with_refs_a.secret_refs] == ["A_KEY", "B_KEY"]


def test_every_field_changes_id():
    variants = [
        make_manifest("other", GOLDEN.origin, GOLDEN.kind, GOLDEN.capabilities, GOLDEN.skills, GOLDEN.entrypoint, (), GOLDEN.version),
        make_manifest(GOLDEN.name, "external", GOLDEN.kind, GOLDEN.capabilities, GOLDEN.skills, GOLDEN.entrypoint, (), GOLDEN.version),
        make_manifest(GOLDEN.name, GOLDEN.origin, "core", GOLDEN.capabilities, GOLDEN.skills, GOLDEN.entrypoint, (), GOLDEN.version),
        make_manifest(GOLDEN.name, GOLDEN.origin, GOLDEN.kind, ["memory"], GOLDEN.skills, GOLDEN.entrypoint, (), GOLDEN.version),
        make_manifest(GOLDEN.name, GOLDEN.origin, GOLDEN.kind, GOLDEN.capabilities, ["review"], GOLDEN.entrypoint, (), GOLDEN.version),
        make_manifest(GOLDEN.name, GOLDEN.origin, GOLDEN.kind, GOLDEN.capabilities, GOLDEN.skills, "harness.port", (), GOLDEN.version),
        make_manifest(GOLDEN.name, GOLDEN.origin, GOLDEN.kind, GOLDEN.capabilities, GOLDEN.skills, GOLDEN.entrypoint, (make_secret_ref("API_KEY"),), GOLDEN.version),
        make_manifest(GOLDEN.name, GOLDEN.origin, GOLDEN.kind, GOLDEN.capabilities, GOLDEN.skills, GOLDEN.entrypoint, (), "2.2"),
    ]
    base = manifest_id(GOLDEN)
    for variant in variants:
        assert manifest_id(variant) != base


def test_canonical_roundtrip_and_noncanonical_rejected():
    data = canonical_bytes(GOLDEN)
    assert parse_canonical_bytes(data) == GOLDEN
    assert parse_manifest(json.loads(data)) == GOLDEN
    with pytest.raises(BoundaryError):
        parse_canonical_bytes(json.dumps(GOLDEN.as_dict()).encode("utf-8"))
    with pytest.raises(BoundaryError):
        parse_canonical_bytes(b"\xff")
    with pytest.raises(BoundaryError):
        parse_canonical_bytes(b"{}")


def _item(**override):
    item = dict(GOLDEN.as_dict())
    item.update(override)
    return item


@pytest.mark.parametrize(
    "bad",
    [
        _item(format="manifest-v1"),
        _item(format=None),
        _item(origin="private"),
        _item(origin=True),
        _item(kind="keyscan-xyz"),
        _item(name="Bad"),
        _item(name=""),
        _item(name="x" * 65),
        _item(entrypoint="Harness.Tools"),
        _item(entrypoint="harness..tools"),
        _item(version="1.2.3.4.5"),
        _item(version=True),
        _item(capabilities="memory"),
        _item(capabilities=["memory", "memory"]),
        _item(capabilities=[1]),
        _item(capabilities=[True]),
        _item(skills=[None]),
        _item(secret_refs="A_KEY"),
        _item(secret_refs=[{"name": "A_KEY"}]),
        _item(secret_refs=[{"name": "A_KEY", "env": "", "path": "", "value": "x"}]),
        {key: value for key, value in GOLDEN.as_dict().items() if key != "version"},
        {**GOLDEN.as_dict(), "extra": 1},
        [],
        None,
        "demo",
    ],
)
def test_bad_manifests_rejected(bad):
    with pytest.raises(BoundaryError):
        parse_manifest(bad)


@pytest.mark.parametrize(
    "name,env,path",
    [
        ("a_key", "", ""),
        ("", "api_key", ""),
        ("A KEY", "", ""),
        ("A_KEY", "x" * 65, ""),
        ("A_KEY", "", "relative/secrets/key"),
        ("A_KEY", "", "/etc/a\x00b"),
        (KEY, "", ""),
        ("A_KEY", "", "/etc/" + KEY),
        (None, "", ""),
    ],
)
def test_bad_secret_refs_rejected(name, env, path):
    with pytest.raises(BoundaryError):
        make_secret_ref(name, env, path)


def test_secret_ref_carries_no_value_field():
    assert {field.name for field in dataclasses.fields(SecretRef)} == {"name", "env", "path"}
    assert make_secret_ref("API_KEY", "API_KEY_FILE", "/etc/swarmdeck/secrets/api.key").as_dict() == {
        "name": "API_KEY",
        "env": "API_KEY_FILE",
        "path": "/etc/swarmdeck/secrets/api.key",
    }


@pytest.mark.parametrize(
    "override",
    [
        {"name": KEY.lower()},
        {"entrypoint": "harness." + KEY.lower()},
        {"version": "1." + KEY[:8]},
        {"capabilities": [KEY.lower()]},
        {"skills": [KEY.lower()]},
        {"secret_refs": [{"name": "A_KEY", "env": "", "path": "/etc/" + KEY}]},
    ],
)
def test_inline_secret_values_are_never_accepted(override):
    kwargs = {key: value for key, value in GOLDEN.as_dict().items() if key != "format"}
    kwargs.update(override)
    with pytest.raises(BoundaryError):
        make_manifest(**kwargs)


def test_ref_path_with_secret_value_rejected_even_when_absolute():
    secret = "ghp_" + "b" * 24
    with pytest.raises(BoundaryError) as caught:
        ref = make_secret_ref("A_KEY", "", "/etc/" + secret)
        make_manifest("x", "external", "keyscan", secret_refs=(ref,))
    assert str(caught.value) == "secret_value"
    assert secret not in str(caught.value)


def test_public_core_manifest_is_valid_through_the_same_interface():
    assert_public_boundary(PUBLIC_CORE_MANIFEST)
    assert parse_canonical_bytes(canonical_bytes(PUBLIC_CORE_MANIFEST)) == PUBLIC_CORE_MANIFEST
    assert PUBLIC_CORE_MANIFEST.as_dict()["format"] == MANIFEST_FORMAT
