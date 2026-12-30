"""Direct read-only check that the five release version literals stay in sync."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_VERSION = "0.1.52"
EXPECTED_TAG = "v0.1.5.2"
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def _toml_version(path: Path) -> str:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    return data["project"]["version"]


def _python_version(path: Path) -> str:
    match = re.search(r'^__version__\s*=\s*"([^"]+)"\s*$', path.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, f"missing __version__ literal in {path}"
    return match.group(1)


def _json_version(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["version"]


def _versions() -> dict[str, str]:
    return {
        "harness/pyproject.toml": _toml_version(REPO_ROOT / "harness" / "pyproject.toml"),
        "harness/src/harness/__init__.py": _python_version(REPO_ROOT / "harness" / "src" / "harness" / "__init__.py"),
        "harness-remote/pyproject.toml": _toml_version(REPO_ROOT / "harness-remote" / "pyproject.toml"),
        "harness-remote/src/harness_remote/__init__.py": _python_version(
            REPO_ROOT / "harness-remote" / "src" / "harness_remote" / "__init__.py"
        ),
        "harness-app/package.json": _json_version(REPO_ROOT / "harness-app" / "package.json"),
    }


def test_five_release_version_literals_are_identical_semver() -> None:
    versions = _versions()
    assert len(versions) == 5
    assert all(SEMVER_RE.match(value) for value in versions.values()), versions
    assert len(set(versions.values())) == 1, versions


def test_release_version_is_expected_candidate_version() -> None:
    versions = _versions()
    assert set(versions.values()) == {EXPECTED_VERSION}, versions


def test_internal_version_maps_to_release_tag() -> None:
    version = _toml_version(REPO_ROOT / "harness" / "pyproject.toml")
    major, minor, patch = (int(part) for part in version.split("."))
    assert major == 0 and minor == 1 and patch >= 50, version
    assert f"v0.1.5.{patch - 50}" == EXPECTED_TAG, version
