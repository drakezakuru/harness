"""S138-02: inert manifests, scoped selection and atomic project rules."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest
from conftest import make_config
from sqwidix import plugins_store
from sqwidix.commands import CommandError, load_project_commands
from sqwidix.mcp import McpError
from sqwidix.mcp_stdio import load_trusted_mcp_file
from sqwidix.plugin_discovery import DiscoveryError, discover_plugins
from sqwidix.plugins import harness_version
from sqwidix.plugins_store import PluginStoreError, load_patterns, set_enabled
from sqwidix.skills_progressive import SkillsProgressiveIndex
from sqwidix.tools import workspace_capabilities
from sqwidix.trust import TRUST_STORE_ENV, TrustStore


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv(TRUST_STORE_ENV, str(tmp_path / "trusted" / "work.toml"))
    TrustStore().trust(root)
    return root


def put(path: Path, value: str | dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) if isinstance(value, dict) else value, encoding="utf-8")
    return path


def test_rules_last_match_and_builtin_immunity(ws: Path) -> None:
    assert load_patterns(ws) == ()
    assert not (ws / ".harness").exists()
    assert set_enabled(ws, "*", enable=False) == ("-*",)
    assert set_enabled(ws, "doc?", enable=True) == ("-*", "doc?")
    put(ws / ".harness/commands/docs.md", "Docs")
    put(ws / ".harness/commands/other.md", "Other")
    snapshot = discover_plugins(ws)
    assert snapshot.inspect("docs")["enabled"] is True
    assert snapshot.inspect("other")["enabled"] is False
    assert snapshot.inspect("docs")["reason"] == "pattern"
    assert snapshot.inspect("builtin.policy")["reason"] == "builtin"
    assert snapshot.inspect("builtin.redaction")["enabled"] is True
    assert set_enabled(ws, "doc?", enable=False) == ("-*", "-doc?")
    assert load_patterns(ws) == ("-*", "-doc?")
    assert stat.S_IMODE((ws / ".harness/plugins.toml").stat().st_mode) == 0o600


@pytest.mark.parametrize("value", [
    "enabled = 1", "enabled = [true]", 'enabled = ["-"]', 'enabled = ["**/tools"]',
    'enabled = ["[a-z]"]', "other = []", "enabled = []\nother = false", "{",
])
def test_invalid_store_is_never_replaced_or_interpreted_as_default(ws: Path, value: str) -> None:
    store = put(ws / ".harness/plugins.toml", value)
    with pytest.raises(PluginStoreError):
        set_enabled(ws, "docs", enable=True)
    assert store.read_text() == value
    with pytest.raises(PluginStoreError):
        discover_plugins(ws)


@pytest.mark.parametrize("part", ["project", "marker", "store"])
def test_store_does_not_follow_symlinks(ws: Path, part: str) -> None:
    target = put(ws / ".harness/plugins.toml", 'enabled = ["*"]')
    project = ws.parent / "alias"
    if part == "project":
        project.symlink_to(ws, target_is_directory=True)
    else:
        project.mkdir()
        TrustStore().trust(project)
        if part == "marker":
            (project / ".harness").symlink_to(target.parent, target_is_directory=True)
        else:
            (project / ".harness").mkdir()
            (project / ".harness/plugins.toml").symlink_to(target)
    with pytest.raises(PluginStoreError):
        set_enabled(project, "docs", enable=False)
    with pytest.raises(PluginStoreError):
        load_patterns(project)
    assert target.read_text() == 'enabled = ["*"]'


def test_atomic_failure_keeps_previous_rules(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = put(ws / ".harness/plugins.toml", 'enabled = ["-docs"]')

    def fail(*_args, **_kwargs):
        raise OSError("fixture")

    with monkeypatch.context() as patch:
        patch.setattr("sqwidix.atomic_write.os.replace", fail)
        with pytest.raises(PluginStoreError, match="plugin_store_write_failed"):
            set_enabled(ws, "docs", enable=True)
    assert load_patterns(ws) == ("-docs",)
    assert list(store.parent.iterdir()) == [store]


@pytest.mark.parametrize("existing", [True, False])
def test_store_rolls_back_on_post_publish_error(ws: Path, monkeypatch: pytest.MonkeyPatch, existing: bool) -> None:
    store = ws / ".harness/plugins.toml"
    if existing:
        put(store, "enabled = []\n")
    sync = os.fsync
    failed = False

    def sync_once(fd: int):
        nonlocal failed
        if stat.S_ISDIR(os.fstat(fd).st_mode) and not failed:
            failed = True
            raise OSError("temporary fixture failure")
        return sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr("sqwidix.atomic_write.os.fsync", sync_once)
        with pytest.raises(PluginStoreError, match="plugin_store_write_failed"):
            set_enabled(ws, "docs", enable=False)
    assert failed and store.exists() is existing
    if existing:
        assert store.read_text() == "enabled = []\n"


def test_changed_preimage_is_not_overwritten(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = put(ws / ".harness/plugins.toml", "enabled = []")
    write = plugins_store.atomic_write_bytes

    def changed(*args, **kwargs):
        store.write_text('enabled = ["-other"]')
        return write(*args, **kwargs)

    monkeypatch.setattr(plugins_store, "atomic_write_bytes", changed)
    with pytest.raises(PluginStoreError, match="plugin_store_write_failed"):
        set_enabled(ws, "docs", enable=True)
    assert load_patterns(ws) == ("-other",)


def test_project_and_global_inventory_is_pure_and_sorted(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = ws / ".harness"
    skill = put(marker / "skills/notes/SKILL.md", "private instruction text")
    digest = hashlib.sha256(skill.read_bytes()).hexdigest()
    put(marker / "skills/skills-index.json", {"skills": [{"name": "notes", "sha256": digest, "version": "1.2.0"}]})
    put(Path.home() / ".cache/sqwidix/skills/shared/SKILL.md", "shared")
    command = put(marker / "commands/docs.md", "command body")
    put(marker / "hooks.json", {"hooks": [{"name": "report", "command": ["inert"]}, {"event": "Stop"}]})
    put(marker / "mcp.json", {"servers": {"docs-api": {
        "headers": {"X-Example": "fixture-value", "Authorization": "not displayed"},
        "env": {"EXAMPLE": "private setting"}, "command": "inert", "enabled": False,
    }}})
    put(marker / "plugins/extra/plugin.json", {
        "id": "extra", "name": "Extra", "version": "1.0.1", "capabilities": ["fs.write"],
        "engines": ">99.0.0", "exempt": [harness_version()],
    })

    def unexpected(*_args, **_kwargs):
        pytest.fail("data-only inspection must not start runtime loaders")

    monkeypatch.setattr("sqwidix.mcp_stdio._read_server", unexpected)
    monkeypatch.setattr("sqwidix.skills_progressive.SkillsProgressiveIndex.view", unexpected)
    monkeypatch.setattr("sqwidix.commands.load_project_commands", unexpected)
    catalog = discover_plugins(ws)
    assert [item.manifest.id for item in catalog.entries] == [
        "builtin.policy", "builtin.redaction", "docs", "docs-api", "extra", "hook-2", "notes", "report", "shared",
    ]
    assert catalog.inspect("docs")["sha256"] == hashlib.sha256(command.read_bytes()).hexdigest()
    assert catalog.inspect("notes")["sha256"] == digest
    assert catalog.inspect("notes")["version"] == "1.2.0"
    assert catalog.inspect("notes")["reason"] == "default"
    assert catalog.inspect("shared")["source"] == "global"
    assert catalog.inspect("extra")["engines_status"]["event"] == "plugin_engines_exempt"
    assert catalog.inspect("extra")["capabilities"] == ["fs.write"]
    assert catalog.inspect("docs-api")["header_names"] == ["Authorization", "X-Example"]
    assert not catalog.inspect("docs-api")["enabled"]
    text = json.dumps([catalog.inspect(e.manifest.id) for e in catalog.entries])
    for value in ("private instruction", "command body", "inert", "fixture-value", "private setting", "not displayed"):
        assert value not in text
    assert not (marker / "plugins.toml").exists()


def test_skip_links_and_secret_paths(ws: Path) -> None:
    marker = ws / ".harness"
    target = put(ws / "ordinary.md", "sample")
    put(marker / "commands/id_rsa.md", "unused")
    put(marker / "commands/notes.md", "notes")
    (marker / "commands/link.md").symlink_to(target)
    (marker / "mcp.json").symlink_to(target)
    put(marker / "skills/secrets/item/SKILL.md", "unused")
    (marker / "skills/link").symlink_to(ws, target_is_directory=True)
    assert [e.manifest.id for e in discover_plugins(ws).entries] == ["builtin.policy", "builtin.redaction", "notes"]


@pytest.mark.parametrize("data", [
    "{", '{"hooks": [], "hooks": []}', '{"hooks": [null]}', '{"hooks": [{"name": "builtin.policy"}]}',
])
def test_invalid_inventory_fails_closed(ws: Path, data: str) -> None:
    put(ws / ".harness/hooks.json", data)
    with pytest.raises(DiscoveryError):
        discover_plugins(ws)


def test_duplicate_legacy_ids_fail_closed(ws: Path) -> None:
    put(ws / ".harness/commands/docs.md", "notes")
    put(ws / ".harness/skills/docs/SKILL.md", "notes")
    with pytest.raises(DiscoveryError, match="plugin_duplicate_id"):
        discover_plugins(ws)


def test_disabled_commands_skip_loading_without_granting_hash_trust(ws: Path) -> None:
    path = put(ws / ".harness/commands/docs.md", "notes")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    set_enabled(ws, "docs", enable=False)
    assert load_project_commands(ws, trusted_hashes={}) == {}
    set_enabled(ws, "docs", enable=True)
    with pytest.raises(CommandError, match="untrusted"):
        load_project_commands(ws, trusted_hashes={})
    assert load_project_commands(ws, trusted_hashes={"docs": digest})["docs"].sha256 == digest
    put(path.parent / "plugin.json", {"id": "docpack", "version": "1.0.0", "engines": ">99.0.0"})
    assert load_project_commands(ws, trusted_hashes={"docs": digest}) == {}
    assert not discover_plugins(ws).inspect("docs")["enabled"]


def test_mcp_profile_is_explicit_private_and_filtered(ws: Path) -> None:
    # The profile's directory components must be owner-controlled; the default
    # umask on some CI hosts is 002 (0775), so pin the private mode explicitly.
    profile_dir = ws.parent / "profiles"
    profile_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.chmod(0o700)
    profile = put(profile_dir / "mcp.json", {"servers": {"docs": {
        "transport": "http", "url": "https://docs.example.invalid/", "headers": {"X-Test": "value"},
    }}})
    profile.chmod(0o600)
    assert discover_plugins(ws, trusted_mcp_file=profile).inspect("docs")["header_names"] == ["X-Test"]
    assert len(load_trusted_mcp_file(profile, workspace=ws)) == 1
    set_enabled(ws, "doc*", enable=False)
    assert load_trusted_mcp_file(profile, workspace=ws) == ()
    profile.chmod(0o644)
    with pytest.raises(McpError):
        load_trusted_mcp_file(profile, workspace=ws)
    with pytest.raises(DiscoveryError):
        discover_plugins(ws, trusted_mcp_file=profile)


def test_skills_gate_covers_scan_view_and_incompatible_sidecar(ws: Path) -> None:
    root = ws / ".harness/skills"
    put(root / "docs/SKILL.md", "Documentation")
    put(root / "old/SKILL.md", "Earlier")
    put(root / "old/plugin.json", {"id": "old", "version": "1.0.0", "engines": "<0.0.1"})
    index = SkillsProgressiveIndex([root])
    assert index.names() == ["docs"]
    assert "Documentation" in index.view("docs")
    set_enabled(ws, "doc*", enable=False)
    assert SkillsProgressiveIndex([root]).names() == []
    with pytest.raises(ValueError):
        index.view("docs")
    assert discover_plugins(ws).inspect("old")["engines_status"]["event"] == "plugin_engines_incompatible"


def test_skill_index_engines_are_consistent_at_discovery_and_loading(ws: Path) -> None:
    root = ws / ".harness/skills"
    put(root / "docs/SKILL.md", "Documentation")
    put(root / "skills-index.json", {"skills": [{"name": "docs", "engines": "<0.0.1"}]})
    assert SkillsProgressiveIndex([root]).names() == []
    assert discover_plugins(ws).inspect("docs")["enabled"] is False


def test_global_skills_keep_project_rules_when_project_root_is_skipped(ws: Path) -> None:
    root = ws.parent / "shared"
    put(root / "notes/SKILL.md", "Notes")
    put(root / "public/SKILL.md", "Public")
    set_enabled(ws, "notes", enable=False)
    (ws / ".harness/skills").symlink_to(root, target_is_directory=True)
    cfg = make_config(ws.parent, workspace={"root": str(ws)}, skills={"enabled": True, "root": str(root)})
    skills = workspace_capabilities(cfg).skills_index
    assert skills is not None and skills.names() == ["public"]
    with pytest.raises(ValueError):
        skills.view("notes")
