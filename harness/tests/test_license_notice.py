"""MIT license and NOTICE provenance checks for the OSS harness package."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_license_is_mit():
    text = _read("LICENSE")
    assert text.startswith("MIT License")
    assert "Copyright (c) 2026 SwarmDeck contributors" in text
    assert "Permission is hereby granted, free of charge" in text
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in text


def test_pyproject_declares_mit_license_file():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["license"] == "MIT"
    assert "LICENSE" in data["project"]["license-files"]
    assert (ROOT / "LICENSE").is_file()
    assert (ROOT / "NOTICE").is_file()


def test_notice_attributes_verified_upstream_mit_code():
    text = _read("NOTICE")
    for marker in (
        "Hermes (hermes-reverse agent)",
        "Copyright (c) 2025 Nous Research",
        "MIT License",
        "/srv/reversea/hermes-reverse/repo/LICENSE",
        "Permission is hereby granted, free of charge",
    ):
        assert marker in text


def test_notice_records_compatibility_and_copy_rule():
    text = _read("NOTICE").lower()
    assert "license compatibility" in text
    assert "mit -> mit is compatible" in text
    assert "no source code was copied" in text
    assert "verify the upstream" in text


def test_no_unattributed_third_party_header_in_sources():
    suspicious = ("copyright (c)", "spdx-license", "adapted from", "licensed under the apache")
    for path in (ROOT / "src" / "harness").rglob("*.py"):
        assert not any(marker in path.read_text(encoding="utf-8").lower() for marker in suspicious), path


def test_repo_agpl_and_third_party_notices_present():
    repo = ROOT.parent
    app_lic = (repo / "harness-app" / "LICENSE").read_text(encoding="utf-8")
    backend_lic = (repo / "backend" / "LICENSE").read_text(encoding="utf-8")
    app_notice = (repo / "harness-app" / "NOTICE").read_text(encoding="utf-8")
    notices = (repo / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    cargo = tomllib.loads((repo / "harness-app" / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8"))

    assert "AGPL-3.0-or-later" in app_lic
    assert "AGPL-3.0-or-later" in backend_lic
    assert cargo["package"]["license"] == "AGPL-3.0-or-later"
    assert "AGPL-3.0-or-later" in app_notice
    assert "roles/local/" in app_notice
    assert "roles/local/" in notices
    assert "quarantined" in notices.lower()
    assert "no hoplite" in notices.lower()
