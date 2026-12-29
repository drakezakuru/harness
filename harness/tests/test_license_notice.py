"""MIT license and NOTICE provenance checks for the OSS harness package."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
NOTICE_PATHS = (ROOT / "NOTICE", REPO_ROOT / "harness-remote" / "NOTICE")
CANONICAL_WARRANTY_DISCLAIMER = (
    'THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR',
    "IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,",
    "FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE",
    "AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER",
    "LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,",
    "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE",
    "SOFTWARE.",
)


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _notice_texts() -> tuple[tuple[Path, str], ...]:
    return tuple((path, path.read_text(encoding="utf-8")) for path in NOTICE_PATHS)


def test_license_is_mit():
    text = _read("LICENSE")
    assert text.startswith("MIT License")
    assert "Copyright (c) 2026 SwarmDeck contributors" in text
    assert "Permission is hereby granted, free of charge" in text
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in text
    assert "\n".join(CANONICAL_WARRANTY_DISCLAIMER) in text


def test_pyproject_declares_mit_license_file():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["license"] == "MIT"
    assert "LICENSE" in data["project"]["license-files"]
    assert (ROOT / "LICENSE").is_file()
    for path in NOTICE_PATHS:
        assert path.is_file()
        assert (path.parent / "LICENSE").is_file()


def test_notice_attributes_verified_upstream_mit_code():
    for path, text in _notice_texts():
        for marker in (
            "Hermes (hermes-reverse agent)",
            "Copyright (c) 2025 Nous Research",
            "MIT License",
            "/srv/reversea/hermes-reverse/repo/LICENSE",
            "Permission is hereby granted, free of charge",
        ):
            assert marker in text, (path, marker)


def test_notice_preserves_full_canonical_warranty_disclaimer():
    disclaimer = "\n".join(CANONICAL_WARRANTY_DISCLAIMER)
    for license_path in (ROOT / "LICENSE", REPO_ROOT / "harness-remote" / "LICENSE"):
        assert disclaimer in license_path.read_text(encoding="utf-8"), license_path
    for path, text in _notice_texts():
        lines = text.splitlines()
        for line in CANONICAL_WARRANTY_DISCLAIMER:
            assert line in lines, (path, line)
        assert disclaimer in text, path


def test_notice_records_compatibility_and_copy_rule():
    for path, notice in _notice_texts():
        text = notice.lower()
        normalized = " ".join(text.split())
        assert "license compatibility" in text, path
        assert "mit -> mit is compatible" in text, path
        assert "no source code was copied" in text, path
        assert "verify the upstream" in text, path
        assert "warranty disclaimer are preserved above" in normalized, path


def test_notice_references_current_project_rule_path():
    rule_doc = REPO_ROOT / "docs" / "harness" / "ИСТОЧНИКИ-ИДЕЙ.md"
    assert rule_doc.is_file()
    assert "## Лицензии" in rule_doc.read_text(encoding="utf-8")
    assert (REPO_ROOT / "AGENTS.md").is_file()
    for path, text in _notice_texts():
        assert 'docs/harness/ИСТОЧНИКИ-ИДЕЙ.md §"Лицензии"' in text, path
        assert "AGENTS.md" in text, path
        assert "harness/docs" not in text, path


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
    app_pkg = json.loads((repo / "harness-app" / "package.json").read_text(encoding="utf-8"))

    assert "AGPL-3.0-or-later" in app_lic
    assert "AGPL-3.0-or-later" in backend_lic
    assert app_pkg["license"] == "AGPL-3.0-or-later"
    assert "AGPL-3.0-or-later" in app_notice
    assert "roles/local/" in app_notice
    assert "roles/local/" in notices
    assert "quarantined" in notices.lower()
    assert "no hoplite" in notices.lower()
