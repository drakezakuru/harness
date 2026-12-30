"""Bounded-read resilience for progressive skill discovery.

A refused bounded read in one `SKILL.md` (oversized, nonregular or unreadable) must skip
only that entry instead of aborting the whole `SkillsProgressiveIndex`. Invalid frontmatter
and manifest digest mismatches remain fail-closed, and descriptions stay bounded/redacted.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from sqwidix.plugin_discovery import DiscoveryError
from sqwidix.skills_progressive import MAX_INDEX_BYTES, SkillsProgressiveIndex, _HEAD_BYTES


def _write_skill_bytes(root: Path, name: str, data: bytes) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_bytes(data)
    return path


def _write_skill(root: Path, name: str, text: str) -> Path:
    return _write_skill_bytes(root, name, text.encode("utf-8"))


def _skill_text(description: str, body: str = "BODY") -> str:
    return f"---\ndescription: {description}\n---\n{body}"


def _exact_size_skill(size: int, description: str) -> bytes:
    header = f"---\ndescription: {description}\n---\n".encode("utf-8")
    assert size >= len(header)
    return header + b"B" * (size - len(header))


def _write_manifest(root: Path, entries: list[dict[str, object]]) -> None:
    (root / "skills-index.json").write_text(
        json.dumps({"version": 1, "skills": entries}, ensure_ascii=False), encoding="utf-8"
    )


def _write_sidecar(root: Path, name: str, content: str) -> None:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.json").write_text(content, encoding="utf-8")


def test_oversized_valid_skill_read_refusal_skips_only_that_entry(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    oversized = _exact_size_skill(_HEAD_BYTES + 1, "Oversized skill")
    limit = _exact_size_skill(_HEAD_BYTES, "Limit skill")
    limit_path = _write_skill_bytes(root, "limit", limit)
    oversized_path = _write_skill_bytes(root, "huge", oversized)
    assert oversized_path.stat().st_size > _HEAD_BYTES
    assert limit_path.stat().st_size == _HEAD_BYTES

    # Synthetic token assembled at runtime; the description must stay redacted and bounded.
    token = "sk" + "-" + "Q" * 20
    beta_text = _skill_text(token + " " + "bounded-description " * 20, "BETA_BODY")
    beta_path = _write_skill(root, "beta", beta_text)

    _write_manifest(root, [
        {"name": "beta", "sha256": hashlib.sha256(beta_text.encode("utf-8")).hexdigest()},
        {"name": "limit", "sha256": hashlib.sha256(limit).hexdigest()},
        {"name": "huge", "sha256": hashlib.sha256(oversized).hexdigest()},
    ])

    idx = SkillsProgressiveIndex([root])

    assert idx.names() == ["beta", "limit"]
    assert idx.errors() == ()

    rendered = idx.render_index()
    assert len(rendered.encode("utf-8")) <= MAX_INDEX_BYTES
    assert "- beta:" in rendered and "- limit:" in rendered
    assert "huge" not in rendered and "Oversized skill" not in rendered
    assert "BETA_BODY" not in rendered
    assert token not in rendered and "[секрет вырезан]" in rendered
    description = next(line.removeprefix("- beta: ") for line in rendered.splitlines() if line.startswith("- beta: "))
    assert len(description) <= 140

    with pytest.raises(ValueError, match="не найден"):
        idx.view("huge")
    with pytest.raises(ValueError, match="не найден"):
        idx.base_dir("huge")

    viewed_beta = idx.view("beta")
    assert "<untrusted_content" in viewed_beta and "BETA_BODY" in viewed_beta
    viewed_limit = idx.view("limit")
    assert "<untrusted_content" in viewed_limit and "Limit skill" in viewed_limit


def test_refused_nonregular_and_symlink_skill_siblings_are_skipped(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    beta_path = _write_skill(root, "beta", _skill_text("Beta skill", "BETA_BODY"))
    assert beta_path.is_file()

    outside = tmp_path / "outside.md"
    outside.write_text(_skill_text("Outside skill", "OUTSIDE_BODY"), encoding="utf-8")

    linked_dir = root / "linked"
    linked_dir.mkdir()
    (linked_dir / "SKILL.md").symlink_to(outside)

    hard_dir = root / "hard"
    hard_dir.mkdir()
    try:
        os.link(outside, hard_dir / "SKILL.md")
    except OSError as exc:  # pragma: no cover - depends on host filesystem support
        pytest.skip(f"hardlinks unavailable: {type(exc).__name__}")

    pipe_supported = hasattr(os, "mkfifo")
    if pipe_supported:
        pipe_dir = root / "pipe"
        pipe_dir.mkdir()
        os.mkfifo(pipe_dir / "SKILL.md")

    idx = SkillsProgressiveIndex([root])

    assert idx.names() == ["beta"]
    assert idx.errors() == ()
    rendered = idx.render_index()
    for skipped in ("linked", "hard", "pipe" if pipe_supported else ""):
        if skipped:
            assert skipped not in rendered
    assert "beta" in rendered and "BETA_BODY" not in rendered
    with pytest.raises(ValueError, match="не найден"):
        idx.view("hard")
    if pipe_supported:
        with pytest.raises(ValueError, match="не найден"):
            idx.view("pipe")
    assert "BETA_BODY" in idx.view("beta")


def test_invalid_frontmatter_stays_refused_while_oversized_sibling_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "broken", "---\npaths: [5]\n---\nINVALID_BODY")
    _write_skill_bytes(root, "huge", _exact_size_skill(_HEAD_BYTES + 1, "Oversized sibling"))
    _write_skill(root, "beta", _skill_text("Beta skill", "BETA_BODY"))

    idx = SkillsProgressiveIndex([root])

    assert idx.names() == ["beta", "broken"]
    errors = dict(idx.errors())
    assert list(errors) == ["broken"]
    assert "невалидный frontmatter" in errors["broken"]

    rendered = idx.render_index()
    assert "huge" not in rendered and "Oversized sibling" not in rendered
    assert "- broken:" not in rendered and "INVALID_BODY" not in rendered
    assert "не загружены из-за невалидного frontmatter: broken" in rendered
    assert "- beta:" in rendered and "Beta skill" in rendered

    with pytest.raises(ValueError, match="fail-closed"):
        idx.view("broken")
    with pytest.raises(ValueError, match="не найден"):
        idx.view("huge")


def test_manifest_digest_mismatch_remains_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "beta", _skill_text("Beta skill", "BETA_BODY"))
    _write_manifest(root, [{"name": "beta", "sha256": hashlib.sha256(b"other bytes").hexdigest()}])

    with pytest.raises(DiscoveryError):
        SkillsProgressiveIndex([root])


@pytest.mark.parametrize("content", [
    "{not-json",
    "[]",
    json.dumps({"id": "huge", "name": "Huge", "version": "not-semver"}),
    json.dumps({"id": "huge", "name": "Huge", "version": "1.0.0", "unknown": True}),
])
def test_oversized_sibling_with_malformed_plugin_json_is_not_silently_skipped(
    tmp_path: Path, content: str
) -> None:
    """A declared sidecar must be validated before bounded-read refusal skips the skill."""
    root = tmp_path / "skills"
    _write_skill(root, "beta", _skill_text("Beta skill", "BETA_BODY"))
    _write_skill_bytes(root, "huge", _exact_size_skill(_HEAD_BYTES + 1, "Oversized sibling"))
    _write_sidecar(root, "huge", content)

    with pytest.raises(DiscoveryError):
        SkillsProgressiveIndex([root])


@pytest.mark.parametrize("declared", [
    "not-a-digest",
    "A" * 64,
    "a" * 63,
    123,
    None,
])
def test_oversized_sibling_with_malformed_declared_sha256_is_not_silently_skipped(
    tmp_path: Path, declared: object
) -> None:
    """A malformed declared digest shape must fail even when the body cannot be read."""
    root = tmp_path / "skills"
    _write_skill(root, "beta", _skill_text("Beta skill", "BETA_BODY"))
    _write_skill_bytes(root, "huge", _exact_size_skill(_HEAD_BYTES + 1, "Oversized sibling"))
    _write_manifest(root, [{"name": "huge", "sha256": declared}])

    with pytest.raises(DiscoveryError):
        SkillsProgressiveIndex([root])


@pytest.mark.parametrize("size", [40, _HEAD_BYTES])
@pytest.mark.parametrize("malformed", ["sidecar", "digest"])
def test_readable_malformed_sidecar_and_digest_stay_fail_closed(
    tmp_path: Path, size: int, malformed: str
) -> None:
    """Small and exact-4096 readable skills keep their existing fail-closed behavior."""
    root = tmp_path / "skills"
    _write_skill_bytes(root, "beta", _exact_size_skill(size, "Readable skill"))
    if malformed == "sidecar":
        _write_sidecar(root, "beta", "{not-json")
    else:
        _write_manifest(root, [{"name": "beta", "sha256": "not-a-digest"}])

    with pytest.raises(DiscoveryError):
        SkillsProgressiveIndex([root])


def test_readable_engine_incompatible_sidecar_with_wrong_digest_remains_fail_closed(
    tmp_path: Path,
) -> None:
    """A readable skill must verify its declared digest before allowed() can skip it."""
    root = tmp_path / "skills"
    _write_skill(root, "beta", _skill_text("Beta skill", "BETA_BODY"))
    _write_sidecar(root, "beta", json.dumps({
        "id": "beta", "name": "Beta skill", "version": "1.0.0", "engines": ">99.0.0",
    }))
    _write_manifest(root, [{
        "name": "beta", "sha256": hashlib.sha256(b"wrong declared bytes").hexdigest(),
    }])

    with pytest.raises(DiscoveryError):
        SkillsProgressiveIndex([root])


def test_well_formed_oversized_manifest_and_sidecar_are_skipped_without_aborting_siblings(
    tmp_path: Path,
) -> None:
    """Accepted bounded-read design: a well-formed oversized entry is skipped, siblings stay usable."""
    root = tmp_path / "skills"
    beta_text = _skill_text("Beta skill", "BETA_BODY")
    _write_skill(root, "beta", beta_text)
    oversized = _exact_size_skill(_HEAD_BYTES + 1, "Oversized sibling")
    _write_skill_bytes(root, "huge", oversized)
    _write_sidecar(root, "huge", json.dumps({"id": "huge", "name": "Huge skill", "version": "1.0.0"}))
    _write_manifest(root, [
        {"name": "beta", "sha256": hashlib.sha256(beta_text.encode("utf-8")).hexdigest()},
        {"name": "huge", "sha256": hashlib.sha256(oversized).hexdigest()},
    ])

    idx = SkillsProgressiveIndex([root])

    assert idx.names() == ["beta"]
    assert idx.errors() == ()
    assert "BETA_BODY" in idx.view("beta")
    with pytest.raises(ValueError, match="не найден"):
        idx.view("huge")


def test_oversized_well_formed_wrong_digest_is_not_verified_without_safe_read(tmp_path: Path) -> None:
    """Known boundary: full digest verification needs the refused body and is not claimed here.

    A well-formed but mismatched declared sha256 on an oversized skill is outside this
    metadata-shape proof; the entry is skipped at the bounded read without verifying its body.
    """
    root = tmp_path / "skills"
    _write_skill(root, "beta", _skill_text("Beta skill", "BETA_BODY"))
    _write_skill_bytes(root, "huge", _exact_size_skill(_HEAD_BYTES + 1, "Oversized sibling"))
    wrong = hashlib.sha256(b"unreadable body cannot be compared").hexdigest()
    _write_manifest(root, [{"name": "huge", "sha256": wrong}])

    idx = SkillsProgressiveIndex([root])

    assert idx.names() == ["beta"]
    assert idx.errors() == ()
    with pytest.raises(ValueError, match="не найден"):
        idx.view("huge")
