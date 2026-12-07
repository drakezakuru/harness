"""Тесты open-core границы: публичное ядро, приватные манифесты, чистые секреты."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from sqwidix import children
from sqwidix import oss_manifest as om
from sqwidix.oss_manifest import (
    KINDS,
    PRIVATE_KINDS,
    PUBLIC_CORE,
    PUBLIC_CORE_MANIFEST,
    BoundaryError,
    SecretProvider,
)

PUBLIC_ROOT = Path(om.__file__).resolve().parent
REQUIRED_CORE = {
    "lifecycle", "scheduler", "placer", "subagents", "session", "resume",
    "skills", "memory", "prompt", "mode", "node-orchestration", "roles",
}
REQUIRED_SKILLS = {"navigation", "research-citations", "implementation", "tests", "review", "report"}


def test_generic_skills_are_exactly_the_public_allowlist():
    assert om.GENERIC_SKILLS == REQUIRED_SKILLS
    assert set(PUBLIC_CORE_MANIFEST.skills) == REQUIRED_SKILLS


def test_public_core_declares_all_orchestration_capabilities():
    assert REQUIRED_CORE <= PUBLIC_CORE
    assert set(PUBLIC_CORE_MANIFEST.capabilities) == PUBLIC_CORE


def test_public_roles_are_generic_only():
    assert set(children.ROLES) == om.GENERIC_ROLES
    assert not (set(children.ROLES) & PRIVATE_KINDS)


def test_public_core_manifest_passes_public_boundary():
    om.assert_public_boundary(PUBLIC_CORE_MANIFEST)
    assert om.is_public(PUBLIC_CORE_MANIFEST)
    assert not om.is_private(PUBLIC_CORE_MANIFEST)


@pytest.mark.parametrize(
    "override,code",
    [
        ({"kind": "keyscan"}, "public_kind"),
        ({"kind": "account-reg"}, "public_kind"),
        ({"kind": "freebie-hunter"}, "public_kind"),
        ({"skills": ["keyscan"]}, "public_skill"),
        ({"skills": ["custom-hunter"]}, "public_skill"),
        ({"capabilities": ["credential-harvest"]}, "public_capability"),
        ({"origin": "external"}, "not_public"),
        ({"name": "acme-keyscan"}, "public_name"),
        ({"entrypoint": "harness.keyscan"}, "public_entrypoint"),
        ({"entrypoint": "acme_account_reg"}, "public_entrypoint"),
    ],
)
def test_public_manifest_rejects_private_features(override, code):
    manifest = dataclasses.replace(PUBLIC_CORE_MANIFEST, **override)
    with pytest.raises(BoundaryError) as caught:
        om.assert_public_boundary(manifest)
    assert str(caught.value) == code


def test_public_manifest_rejects_relative_secret_path():
    manifest = dataclasses.replace(
        PUBLIC_CORE_MANIFEST, secret_refs=(om.SecretRef("API_KEY", "", "secrets/api.key"),)
    )
    with pytest.raises(BoundaryError) as caught:
        om.assert_public_boundary(manifest)
    assert str(caught.value) == "public_secret_path"


@pytest.mark.parametrize("kind", sorted(PRIVATE_KINDS))
def test_private_features_live_outside_public_repo(kind):
    manifest = om.make_manifest(
        f"acme-{kind}",
        "external",
        kind,
        entrypoint=f"acme.{kind.replace('-', '_')}",
        secret_refs=(om.make_secret_ref("ACME_API_KEY", "ACME_KEY_FILE", "/etc/swarmdeck/secrets/acme.key"),),
    )
    om.assert_private_boundary(manifest)
    assert om.is_private(manifest)
    assert not om.is_public(manifest)
    assert om.parse_canonical_bytes(om.canonical_bytes(manifest)) == manifest
    with pytest.raises(BoundaryError) as caught:
        om.assert_public_boundary(manifest)
    assert str(caught.value) == "not_public"


def test_private_manifest_rejects_public_origin_and_unknown_kind():
    with pytest.raises(BoundaryError) as caught:
        om.assert_private_boundary(PUBLIC_CORE_MANIFEST)
    assert str(caught.value) == "not_external"
    bogus = dataclasses.replace(PUBLIC_CORE_MANIFEST, origin="external", kind="unknown-kind")
    with pytest.raises(BoundaryError) as caught:
        om.assert_private_boundary(bogus)
    assert str(caught.value) == "private_kind"
    assert "unknown-kind" not in KINDS


def test_secret_provider_is_a_clean_interface_only():
    assert getattr(SecretProvider, "_is_protocol", False) is True
    assert {name for name in vars(SecretProvider) if not name.startswith("_")} == {"resolve"}

    class ExternalVault:
        def resolve(self, ref: om.SecretRef) -> str:
            return {"ACME_KEY": "resolved-outside-public"}[ref.name]

    provider: SecretProvider = ExternalVault()
    assert provider.resolve(om.make_secret_ref("ACME_KEY")) == "resolved-outside-public"


def _private_manifest(kind: str = "keyscan", name: str = "acme-keyscan") -> om.ExtensionManifest:
    return om.make_manifest(
        name, "external", kind,
        entrypoint=f"acme.{kind.replace('-', '_')}",
        secret_refs=(om.make_secret_ref("ACME_API_KEY", "ACME_KEY_FILE", "/etc/swarmdeck/secrets/acme.key"),),
    )


def test_external_loader_reads_private_manifests_through_same_interface(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    manifest = _private_manifest()
    (external / "keyscan.json").write_bytes(om.canonical_bytes(manifest))
    loaded = om.load_external_manifests(external, public_root=PUBLIC_ROOT)
    assert loaded == (manifest,)
    om.assert_private_boundary(loaded[0])
    assert loaded[0].secret_refs[0].path == "/etc/swarmdeck/secrets/acme.key"


def test_external_loader_rejects_public_manifest(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (external / "core.json").write_bytes(om.canonical_bytes(PUBLIC_CORE_MANIFEST))
    with pytest.raises(BoundaryError) as caught:
        om.load_external_manifests(external, public_root=PUBLIC_ROOT)
    assert str(caught.value) == "not_external"


def test_external_loader_rejects_directory_inside_public_tree(tmp_path):
    public = tmp_path / "public"
    plugins = public / "plugins"
    plugins.mkdir(parents=True)
    with pytest.raises(BoundaryError) as caught:
        om.load_external_manifests(plugins, public_root=public)
    assert str(caught.value) == "external_inside_public"
    with pytest.raises(BoundaryError) as caught:
        om.load_external_manifests(PUBLIC_ROOT)
    assert str(caught.value) == "external_inside_public"


def test_external_loader_rejects_duplicates_symlinks_and_bad_json(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (external / "a.json").write_bytes(om.canonical_bytes(_private_manifest()))
    (external / "b.json").write_bytes(om.canonical_bytes(_private_manifest()))
    with pytest.raises(BoundaryError) as caught:
        om.load_external_manifests(external, public_root=PUBLIC_ROOT)
    assert str(caught.value) == "external_duplicate_name"
    (external / "b.json").unlink()
    (external / "link.json").symlink_to(external / "a.json")
    with pytest.raises(BoundaryError) as caught:
        om.load_external_manifests(external, public_root=PUBLIC_ROOT)
    assert str(caught.value) == "external_manifest_symlink"
    (external / "link.json").unlink()
    (external / "a.json").write_bytes(b"\xff")
    with pytest.raises(BoundaryError) as caught:
        om.load_external_manifests(external, public_root=PUBLIC_ROOT)
    assert str(caught.value) == "external_manifest_json"


def test_public_tree_has_no_private_features_or_secrets():
    report = om.scan_public_tree(PUBLIC_ROOT)
    assert report.ok, f"private={report.private_modules}, secrets={report.secret_values}"
    assert om.assert_public_tree_clean(PUBLIC_ROOT) == report


def _synthetic_tree(root: Path, secret: str) -> None:
    root.mkdir()
    (root / "clean.py").write_text("import json\n", encoding="utf-8")
    (root / "keyscan.py").write_text("import json\n", encoding="utf-8")
    (root / "pkg").mkdir()
    (root / "pkg" / "account_reg.py").write_text("x = 1\n", encoding="utf-8")
    (root / "bad_import.py").write_text("from keyscan import scan\n", encoding="utf-8")
    (root / "leak.py").write_text(f'TOKEN = "{secret}"\n', encoding="utf-8")


def test_tree_scan_detects_private_modules_imports_and_secret_values(tmp_path):
    secret = "sk-" + "c" * 24
    root = tmp_path / "public"
    _synthetic_tree(root, secret)
    report = om.scan_public_tree(root)
    assert {"keyscan.py", "pkg/account_reg.py", "bad_import.py"} <= set(report.private_modules)
    assert "leak.py:openai_key" in report.secret_values
    assert report.ok is False
    with pytest.raises(BoundaryError) as caught:
        om.assert_public_tree_clean(root)
    assert str(caught.value) == "public_tree_private_modules"


def test_tree_scan_secret_only_tree_fails_closed_without_leaking_value(tmp_path):
    secret = "ghp_" + "d" * 24
    root = tmp_path / "public"
    root.mkdir()
    (root / "leak.json").write_text(json.dumps({"token": secret}), encoding="utf-8")
    with pytest.raises(BoundaryError) as caught:
        om.assert_public_tree_clean(root)
    assert str(caught.value) == "public_tree_secret_values"
    assert secret not in str(caught.value)


def test_tree_scan_skips_caches_and_symlinks(tmp_path):
    root = tmp_path / "public"
    root.mkdir()
    cache = root / "__pycache__"
    cache.mkdir()
    (cache / "keyscan.py").write_text("import keyscan\n", encoding="utf-8")
    (root / "real.py").write_text("x = 1\n", encoding="utf-8")
    (root / "link.py").symlink_to(root / "real.py")
    report = om.scan_public_tree(root)
    assert report.ok, f"private={report.private_modules}, secrets={report.secret_values}"
