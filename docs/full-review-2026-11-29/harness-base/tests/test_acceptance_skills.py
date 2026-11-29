"""AC-10..AC-11: skill bundle discovery, disabled re-filter and reload diff."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermesrooms.skills import SkillBundleStore, parse_safe_yaml


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_ac10_discovery_slug_resolution_and_broken_file(tmp_path) -> None:
    bundles = tmp_path / "bundles"
    _write(
        bundles / "test.yaml",
        "name: Test Bundle\ndescription: demo\nskills: [alpha, beta]\ninstruction: |\n  Do the thing.\n",
    )
    _write(bundles / "bad.yml", "this is not a mapping\n")
    store = SkillBundleStore(bundles, available_skills={"alpha": "A payload", "beta": "B payload"})

    found = store.scan()
    assert set(found) == {"/test-bundle"}
    assert store.resolve("Test_Bundle") == "/test-bundle"
    assert store.resolve("/TEST-BUNDLE") == "/test-bundle"
    assert store.resolve("unknown") is None

    _write(
        bundles / "aaa.yaml",
        "name: Test Bundle\nskills:\n  - alpha\n",
    )
    duplicate = store.scan()
    assert set(duplicate) == {"/test-bundle"}
    assert duplicate["/test-bundle"]["path"].endswith("aaa.yaml")

    assert parse_safe_yaml("name: x\nskills:\n  - one\n  - two\n") == [{"name": "x", "skills": ["one", "two"]}]


def test_ac11_invocation_diff_and_file_crud(tmp_path) -> None:
    bundles = tmp_path / "bundles"
    _write(bundles / "pack.yaml", "name: Pack\nskills: [alpha, beta]\n")
    store = SkillBundleStore(bundles, available_skills={"alpha": "A payload", "beta": "B payload"})

    message, loaded, missing = store.build_message("pack", disabled=["beta"])
    assert loaded == ["alpha"] and missing == []
    assert "Bundle: Pack" in message and "A payload" in message
    assert "B payload" not in message
    assert "Disabled skills: beta" in message

    incomplete = SkillBundleStore(bundles, available_skills={"alpha": "A payload"})
    _message, loaded, missing = incomplete.build_message("pack")
    assert loaded == ["alpha"] and missing == ["beta"]

    before = store.reload_diff()
    assert before["added"] == [] and before["total"] == 1
    _write(bundles / "extra.yaml", "name: Extra\nskills: [alpha]\n")
    after = store.reload_diff()
    assert after["added"] == ["/extra"] and after["removed"] == []
    assert after["total"] == 2

    path = store.save("New One", ["alpha", "beta"], description="saved")
    assert path.exists() and store.get("new-one")["description"] == "saved"
    with pytest.raises(FileExistsError):
        store.save("New One", ["alpha"])
    removed = store.delete("New One")
    assert removed == path
    with pytest.raises(FileNotFoundError):
        store.delete("New One")
