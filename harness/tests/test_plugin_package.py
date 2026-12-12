"""S139-07 + S138-03: формат плагин-пакета, установка, consent и откат (P3-CAP)."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest
from sqwidix import plugin_package
from sqwidix.plugin_capabilities import CapabilityError, find_consent, load_consents
from sqwidix.plugin_package import (
    PluginPackageError,
    install_plugin_package,
    parse_plugin_package,
)
from sqwidix.plugins import PluginManifestError, harness_version

DEFAULT_FILES: dict[str, bytes] = {
    "skills/demo/SKILL.md": b"---\nname: demo\ndescription: Demo skill\n---\n# Demo\n",
    "commands/build.md": b"# Build\n",
}


def default_manifest(**overrides) -> dict:
    data: dict = {
        "name": "demo.pack",
        "version": "1.0.0",
        "description": "Demo package",
        "engines": {"sqwidix": f">={harness_version()}"},
        "capabilities": ["fs.write"],
        "components": {
            "skills": ["skills/demo/SKILL.md"],
            "commands": ["commands/build.md"],
        },
    }
    data.update(overrides)
    return data


def manifest_without(*keys: str) -> dict:
    data = default_manifest()
    for key in keys:
        data.pop(key)
    return data


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _add_tar_file(tar: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(payload) if payload else None)


def tar_archive(
    manifest_obj: dict | None = None,
    files: dict[str, bytes] | None = None,
    *,
    include_manifest: bool = True,
    raw_manifest: bytes | None = None,
    members: tuple[tuple[tarfile.TarInfo, bytes | None], ...] = (),
) -> bytes:
    manifest_obj = default_manifest() if manifest_obj is None else manifest_obj
    files = DEFAULT_FILES if files is None else files
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.USTAR_FORMAT) as tar:
        if include_manifest:
            payload = raw_manifest if raw_manifest is not None else json.dumps(manifest_obj, ensure_ascii=False).encode()
            _add_tar_file(tar, "plugin.json", payload)
        for name, content in files.items():
            _add_tar_file(tar, name, content)
        for info, content in members:
            tar.addfile(info, io.BytesIO(content) if content is not None else None)
    return buffer.getvalue()


def zip_archive(
    manifest_obj: dict | None = None,
    files: dict[str, bytes] | None = None,
    *,
    include_manifest: bool = True,
    entries: tuple[tuple[str, bytes, int], ...] = (),
) -> bytes:
    manifest_obj = default_manifest() if manifest_obj is None else manifest_obj
    files = DEFAULT_FILES if files is None else files
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        if include_manifest:
            archive.writestr("plugin.json", json.dumps(manifest_obj, ensure_ascii=False).encode("utf-8"))
        for name, content in files.items():
            archive.writestr(name, content)
        for name, content, external_attr in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = external_attr
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return buffer.getvalue()


def install(
    data: bytes,
    workspace: Path,
    *,
    consent: tuple[str, ...] | str = ("fs.write",),
    **kwargs,
):
    return install_plugin_package(
        data, expected_sha256=sha256(data), workspace=workspace, consent=consent, **kwargs,
    )


def project_root(workspace: Path) -> Path:
    return workspace / ".harness" / "plugins"


def assert_no_traces(workspace: Path) -> None:
    assert not project_root(workspace).exists()
    assert not (workspace / ".harness" / "plugin-consents.json").exists()


# --- валидный пакет и установка ---

def test_parse_valid_tar_package_in_memory():
    data = tar_archive()
    package = parse_plugin_package(data, expected_sha256=sha256(data))
    assert (package.id, package.version, package.engines) == ("demo.pack", "1.0.0", f">={harness_version()}")
    assert package.capabilities == ("fs.write",)
    assert package.components.skills == ("skills/demo/SKILL.md",)
    assert package.components.commands == ("commands/build.md",)
    assert package.components.mcp is None and package.components.hooks is None
    assert package.file_names() == ("commands/build.md", "skills/demo/SKILL.md")
    assert package.manifest_dict()["components"]["mcp"] is None


def test_install_project_scope_writes_files_index_and_consent(tmp_path: Path):
    data = tar_archive()
    result = install(data, tmp_path)
    root = project_root(tmp_path)
    plugin_dir = root / "demo.pack"
    assert result.id == "demo.pack" and result.scope == "project"
    assert result.plugin_dir == plugin_dir
    assert (plugin_dir / "skills/demo/SKILL.md").read_bytes() == DEFAULT_FILES["skills/demo/SKILL.md"]
    assert (plugin_dir / "commands/build.md").read_bytes() == DEFAULT_FILES["commands/build.md"]
    installed_manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    assert installed_manifest["name"] == "demo.pack"
    assert installed_manifest["capabilities"] == ["fs.write"]
    assert result.files == ("commands/build.md", "plugin.json", "skills/demo/SKILL.md")
    for rel in ("plugin.json", "commands/build.md", "skills/demo/SKILL.md"):
        assert stat.S_IMODE((plugin_dir / rel).stat().st_mode) == 0o600

    index_file = root / "plugins-index.json"
    index = json.loads(index_file.read_text(encoding="utf-8"))
    assert index["version"] == 1
    record = index["plugins"][0]
    assert set(record) == {
        "id", "version", "sha256", "capabilities", "components", "installed_at", "scope",
    }
    assert record["id"] == "demo.pack"
    assert record["version"] == "1.0.0"
    assert record["sha256"] == sha256(data)
    assert record["capabilities"] == ["fs.write"]
    assert record["components"] == {
        "skills": ["skills/demo/SKILL.md"],
        "commands": ["commands/build.md"],
        "mcp": None,
        "hooks": None,
    }
    assert record["scope"] == "project"
    assert record["installed_at"].endswith("Z")
    assert stat.S_IMODE(index_file.stat().st_mode) == 0o600

    store = tmp_path / ".harness" / "plugin-consents.json"
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    consent = load_consents(store)["demo.pack"]
    assert consent.sha256 == sha256(data)
    assert consent.capabilities == ("fs.write",)
    assert result.consent == consent


def test_install_zip_package(tmp_path: Path):
    data = zip_archive()
    result = install(data, tmp_path)
    assert result.plugin_dir == project_root(tmp_path) / "demo.pack"
    assert (result.plugin_dir / "commands/build.md").read_bytes() == b"# Build\n"


def test_install_global_scope_uses_home_and_project_consent(tmp_path: Path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    home = tmp_path / "home"
    data = tar_archive()
    result = install(data, workspace, scope="global", home=home)
    assert result.scope == "global"
    assert result.plugin_dir == home / ".config" / "sqwidix" / "plugins" / "demo.pack"
    assert result.index_file == home / ".config" / "sqwidix" / "plugins" / "plugins-index.json"
    assert result.plugin_dir.is_dir()
    assert find_consent(workspace / ".harness" / "plugin-consents.json", "demo.pack", sha256(data)) is not None


def test_install_from_path_source(tmp_path: Path):
    data = tar_archive()
    archive_path = tmp_path / "demo-pack.tar.gz"
    archive_path.write_bytes(data)
    result = install_plugin_package(
        archive_path, expected_sha256=sha256(data), workspace=tmp_path, consent=("fs.write",),
    )
    assert (result.plugin_dir / "plugin.json").is_file()


# --- sha256 ---

def test_bad_sha256_is_rejected(tmp_path: Path):
    data = tar_archive()
    with pytest.raises(PluginPackageError) as exc:
        install_plugin_package(data, expected_sha256="0" * 64, workspace=tmp_path, consent=("fs.write",))
    assert exc.value.code == "plugin_sha256_mismatch"
    assert_no_traces(tmp_path)


@pytest.mark.parametrize("expected", [None, "", "xyz", "0" * 63, "0" * 65])
def test_missing_or_malformed_sha256_is_rejected(tmp_path: Path, expected):
    data = tar_archive()
    with pytest.raises(PluginPackageError) as exc:
        install_plugin_package(data, expected_sha256=expected, workspace=tmp_path, consent=("fs.write",))
    assert exc.value.code == "plugin_sha256_required"
    assert_no_traces(tmp_path)


# --- safe-path и типы членов ---

@pytest.mark.parametrize("name", ["../evil.txt", "/tmp/evil.txt", "a/../../evil.txt", "a//b.txt", "./a.txt"])
def test_tar_traversal_and_absolute_paths_rejected(tmp_path: Path, name: str):
    info = tarfile.TarInfo(name)
    payload = b"evil"
    info.size = len(payload)
    data = tar_archive(members=((info, payload),))
    with pytest.raises(PluginPackageError) as exc:
        install(data, tmp_path)
    assert exc.value.code == "plugin_path_invalid"
    assert_no_traces(tmp_path)
    assert not (tmp_path.parent / "evil.txt").exists()


@pytest.mark.parametrize("name", ["../evil.txt", "/tmp/evil.txt", "a/../../evil.txt", "evil\\path.txt"])
def test_zip_traversal_absolute_and_backslash_rejected(tmp_path: Path, name: str):
    data = zip_archive(entries=((name, b"evil", (stat.S_IFREG | 0o644) << 16),))
    with pytest.raises(PluginPackageError) as exc:
        install(data, tmp_path)
    assert exc.value.code == "plugin_path_invalid"
    assert_no_traces(tmp_path)


def test_tar_symlink_and_hardlink_rejected(tmp_path: Path):
    symlink = tarfile.TarInfo("skills/link")
    symlink.type = tarfile.SYMTYPE
    symlink.linkname = "../../etc/passwd"
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(members=((symlink, None),)), tmp_path)
    assert exc.value.code == "plugin_member_type"

    hardlink = tarfile.TarInfo("skills/hard")
    hardlink.type = tarfile.LNKTYPE
    hardlink.linkname = "commands/build.md"
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(members=((hardlink, None),)), tmp_path)
    assert exc.value.code == "plugin_member_type"
    assert_no_traces(tmp_path)


def test_zip_symlink_rejected(tmp_path: Path):
    data = zip_archive(entries=(("skills/link", "../../etc/passwd", (stat.S_IFLNK | 0o777) << 16),))
    with pytest.raises(PluginPackageError) as exc:
        install(data, tmp_path)
    assert exc.value.code == "plugin_member_type"
    assert_no_traces(tmp_path)


@pytest.mark.parametrize("path", ["skills/a/\x00SKILL.md", "C:/skills/a.md", "skills/a/", "/skills/a.md"])
def test_manifest_component_paths_are_safe(tmp_path: Path, path: str):
    manifest_obj = default_manifest(components={"skills": [path], "commands": []})
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_obj), tmp_path)
    assert exc.value.code == "plugin_component_invalid"
    assert_no_traces(tmp_path)


# --- лимиты ---

@pytest.mark.parametrize(
    "constant,value,code",
    [
        ("MAX_PACKAGE_BYTES", 16, "plugin_archive_size"),
        ("MAX_MEMBERS", 1, "plugin_too_many_members"),
        ("MAX_TOTAL_BYTES", 200, "plugin_total_size"),
    ],
)
def test_archive_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, constant: str, value: int, code: str):
    data = tar_archive()
    monkeypatch.setattr(plugin_package, constant, value)
    with pytest.raises(PluginPackageError) as exc:
        install(data, tmp_path)
    assert exc.value.code == code
    assert_no_traces(tmp_path)


def test_member_size_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    files = dict(DEFAULT_FILES)
    files["commands/build.md"] = b"x" * 1000
    data = tar_archive(files=files)
    monkeypatch.setattr(plugin_package, "MAX_MEMBER_BYTES", 400)
    with pytest.raises(PluginPackageError) as exc:
        install(data, tmp_path)
    assert exc.value.code == "plugin_member_size"


def test_manifest_size_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = tar_archive()
    monkeypatch.setattr(plugin_package, "MAX_MANIFEST_BYTES", 16)
    with pytest.raises(PluginPackageError) as exc:
        install(data, tmp_path)
    assert exc.value.code == "plugin_manifest_size"
    assert_no_traces(tmp_path)


# --- id, компоненты, манифест ---

def test_duplicate_id_with_foreign_directory_rejected(tmp_path: Path):
    target = project_root(tmp_path) / "demo.pack"
    target.mkdir(parents=True)
    marker = target / "keep.txt"
    marker.write_bytes(b"foreign")
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(), tmp_path)
    assert exc.value.code == "plugin_duplicate_id"
    assert marker.read_bytes() == b"foreign"
    assert not (project_root(tmp_path) / "plugins-index.json").exists()
    assert not (tmp_path / ".harness" / "plugin-consents.json").exists()


def test_managed_reinstall_replaces_directory(tmp_path: Path):
    first_files = dict(DEFAULT_FILES)
    first_files["old.txt"] = b"old\n"
    first = install(tar_archive(files=first_files), tmp_path)
    second_data = tar_archive(
        default_manifest(version="2.0.0"),
        files={**DEFAULT_FILES, "commands/build.md": b"# Build v2\n"},
    )
    second = install(second_data, tmp_path)
    assert second.version == "2.0.0"
    assert (first.plugin_dir / "commands/build.md").read_bytes() == b"# Build v2\n"
    assert not (first.plugin_dir / "old.txt").exists()
    records = json.loads((project_root(tmp_path) / "plugins-index.json").read_text(encoding="utf-8"))["plugins"]
    assert len(records) == 1
    assert records[0]["version"] == "2.0.0"
    assert records[0]["sha256"] == sha256(second_data)


@pytest.mark.parametrize("archive", [tar_archive, zip_archive])
@pytest.mark.parametrize("names", [("notes", "notes/day.md"), ("notes/day.md", "notes"), ("Notes", "notes/day.md")])
def test_archive_file_cannot_also_be_a_parent(archive, names):
    files = {**DEFAULT_FILES, **dict.fromkeys(names, b"Demo")}
    data = archive(files=files)
    with pytest.raises(PluginPackageError) as exc:
        parse_plugin_package(data, expected_sha256=sha256(data))
    assert exc.value.code == "plugin_duplicate_path"


def test_duplicate_component_path_rejected(tmp_path: Path):
    manifest_obj = default_manifest(components={
        "skills": ["skills/demo/SKILL.md", "skills/demo/SKILL.md"],
        "commands": [],
    })
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_obj), tmp_path)
    assert exc.value.code == "plugin_component_invalid"
    assert_no_traces(tmp_path)


def test_missing_component_rejected(tmp_path: Path):
    manifest_obj = default_manifest(components={"commands": ["commands/missing.md"]})
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_obj), tmp_path)
    assert exc.value.code == "plugin_component_invalid"


def test_component_directory_rejected(tmp_path: Path):
    info = tarfile.TarInfo("skills/demo")
    info.type = tarfile.DIRTYPE
    data = tar_archive(default_manifest(components={"skills": ["skills/demo"]}), members=((info, None),))
    with pytest.raises(PluginPackageError) as exc:
        install(data, tmp_path)
    assert exc.value.code == "plugin_component_invalid"


def test_unknown_component_kind_rejected(tmp_path: Path):
    manifest_obj = default_manifest(components={"recipes": ["commands/build.md"]})
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_obj), tmp_path)
    assert exc.value.code == "plugin_component_invalid"


@pytest.mark.parametrize("key", ["name", "version", "components"])
def test_missing_required_manifest_field(tmp_path: Path, key: str):
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_without(key)), tmp_path)
    assert exc.value.code == "plugin_manifest_invalid"
    assert_no_traces(tmp_path)


def test_unknown_manifest_key_rejected(tmp_path: Path):
    manifest_obj = default_manifest(extra=1)
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_obj), tmp_path)
    assert exc.value.code == "plugin_manifest_invalid"


def test_duplicate_json_key_rejected(tmp_path: Path):
    raw = json.dumps(default_manifest(), ensure_ascii=False).replace(
        '"name": "demo.pack"', '"name": "demo.pack", "name": "other.pack"', 1,
    ).encode("utf-8")
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(raw_manifest=raw), tmp_path)
    assert exc.value.code == "plugin_manifest_invalid"


def test_plugin_json_must_be_at_archive_root(tmp_path: Path):
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(include_manifest=False), tmp_path)
    assert exc.value.code == "plugin_manifest_missing"

    nested = tar_archive(
        include_manifest=False,
        files={"pkg/plugin.json": json.dumps(default_manifest()).encode("utf-8")},
    )
    with pytest.raises(PluginPackageError) as exc:
        install(nested, tmp_path)
    assert exc.value.code == "plugin_manifest_missing"
    assert_no_traces(tmp_path)


def test_unsupported_container_rejected(tmp_path: Path):
    with pytest.raises(PluginPackageError) as exc:
        install(b"not an archive", tmp_path)
    assert exc.value.code == "plugin_package_format"

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        _add_tar_file(tar, "plugin.json", json.dumps(default_manifest()).encode("utf-8"))
    with pytest.raises(PluginPackageError) as exc:
        install(buffer.getvalue(), tmp_path)
    assert exc.value.code == "plugin_package_format"
    assert_no_traces(tmp_path)


# --- capabilities, engines, consent ---

def test_unknown_capability_rejected(tmp_path: Path):
    manifest_obj = default_manifest(capabilities=["fs.write", "shell.exec"])
    with pytest.raises(CapabilityError) as exc:
        install(tar_archive(manifest_obj), tmp_path, consent=("fs.write", "shell.exec"))
    assert exc.value.code == "capability_unknown"
    assert_no_traces(tmp_path)


def test_missing_engines_rejected(tmp_path: Path):
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_without("engines")), tmp_path)
    assert exc.value.code == "plugin_engines_invalid"


@pytest.mark.parametrize(
    "engines",
    [">=0.1.0", {}, {"sqwidix": ""}, {"sqwidix": ">=0.1.0", "other": "*"}, {"sqwidix": 1}],
)
def test_bad_engines_shapes_rejected(tmp_path: Path, engines):
    manifest_obj = default_manifest(engines=engines)
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_obj), tmp_path)
    assert exc.value.code == "plugin_engines_invalid"


def test_incompatible_engines_rejected(tmp_path: Path):
    manifest_obj = default_manifest(engines={"sqwidix": ">=99.0.0"})
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(manifest_obj), tmp_path)
    assert exc.value.code == "plugin_engines_incompatible"
    assert harness_version() in str(exc.value)
    assert_no_traces(tmp_path)


def test_package_exact_engine_exemption_is_visible_and_preserved(tmp_path: Path):
    version = harness_version()
    data = tar_archive(default_manifest(engines={"sqwidix": ">=99.0.0"}, exempt=[version]))
    events = []
    result = install(data, tmp_path, emit=events.append)
    assert [event["event"] for event in events] == ["plugin_engines_exempt"]
    assert events[0]["current"] == version
    assert result.to_dict()["engines_event"] == "plugin_engines_exempt"
    assert json.loads((result.plugin_dir / "plugin.json").read_bytes())["exempt"] == [version]
    with pytest.raises(PluginPackageError) as exc:
        parse_plugin_package(data, expected_sha256=sha256(data), current_version="98.0.0")
    assert exc.value.code == "plugin_engines_incompatible"


def test_package_engine_exemption_requires_exact_version():
    data = tar_archive(default_manifest(exempt=[">=1.0.0"]))
    with pytest.raises(PluginManifestError):
        parse_plugin_package(data, expected_sha256=sha256(data))


def test_consent_missing_lists_all_capabilities(tmp_path: Path):
    manifest_obj = default_manifest(capabilities=["fs.write", "tools.override"])
    with pytest.raises(CapabilityError) as exc:
        install(tar_archive(manifest_obj), tmp_path, consent=())
    assert exc.value.code == "capability_consent_required"
    assert exc.value.missing == ("tools.override", "fs.write")
    assert_no_traces(tmp_path)


def test_consent_partial_lists_only_missing(tmp_path: Path):
    manifest_obj = default_manifest(capabilities=["fs.write", "tools.override"])
    with pytest.raises(CapabilityError) as exc:
        install(tar_archive(manifest_obj), tmp_path, consent=("fs.write",))
    assert exc.value.code == "capability_consent_required"
    assert exc.value.missing == ("tools.override",)
    assert_no_traces(tmp_path)


def test_consent_full_installs_and_is_recorded(tmp_path: Path):
    manifest_obj = default_manifest(capabilities=["fs.write", "tools.override"])
    data = tar_archive(manifest_obj)
    result = install(data, tmp_path, consent="tools.override,fs.write")
    assert result.capabilities == ("tools.override", "fs.write")
    assert result.consent.capabilities == ("tools.override", "fs.write")
    assert find_consent(tmp_path / ".harness" / "plugin-consents.json", "demo.pack", sha256(data)) is not None


def test_new_sha_requires_new_consent(tmp_path: Path):
    first_data = tar_archive()
    install(first_data, tmp_path)
    store = tmp_path / ".harness" / "plugin-consents.json"
    assert find_consent(store, "demo.pack", sha256(first_data)) is not None

    second_data = tar_archive(
        default_manifest(version="1.1.0"),
        files={**DEFAULT_FILES, "commands/build.md": b"# Build v2\n"},
    )
    with pytest.raises(CapabilityError) as exc:
        install(second_data, tmp_path, consent=())
    assert exc.value.code == "capability_consent_required"
    assert find_consent(store, "demo.pack", sha256(second_data)) is None
    assert find_consent(store, "demo.pack", sha256(first_data)) is not None

    install(second_data, tmp_path, consent=("fs.write",))
    assert find_consent(store, "demo.pack", sha256(second_data)) is not None
    assert find_consent(store, "demo.pack", sha256(first_data)) is None


# --- атомарность и секреты ---

@pytest.mark.parametrize("restore_fails", [False, True])
def test_managed_rollback_keeps_original_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_fails):
    first = install(tar_archive(files={**DEFAULT_FILES, "original.txt": b"original"}), tmp_path)
    root = first.plugin_dir.parent
    store = plugin_package.consent_store_path(tmp_path)
    before = first.index_file.read_bytes(), store.read_bytes()
    rename = plugin_package.os.rename
    write_index = plugin_package._write_index

    def fail_after_index_write(*args, **kwargs):
        write_index(*args, **kwargs)
        raise PluginPackageError("plugin_index_invalid", "fixture diagnostic")

    def rename_with_restore_check(src, dst, *args, **kwargs):
        if restore_fails and Path(src).name.startswith(".demo.pack.old-"):
            raise OSError("fixture diagnostic")
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(plugin_package, "_write_index", fail_after_index_write)
    monkeypatch.setattr(plugin_package.os, "rename", rename_with_restore_check)
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(default_manifest(version="2.0.0")), tmp_path)

    assert (first.index_file.read_bytes(), store.read_bytes()) == before
    assert not list(root.glob(".demo.pack.stage-*"))
    backups = list(root.glob(".demo.pack.old-*"))
    if restore_fails:
        assert exc.value.code == "plugin_recovery_required"
        assert not first.plugin_dir.exists()
        assert len(backups) == 1
        original = backups[0]
        assert original.name in str(exc.value)
        assert str(tmp_path) not in str(exc.value)
        assert "fixture diagnostic" not in str(exc.value)
    else:
        assert exc.value.code == "plugin_index_invalid"
        assert not backups
        original = first.plugin_dir
    assert (original / "original.txt").read_bytes() == b"original"


def test_rollback_preserves_existing_empty_consent_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = plugin_package.consent_store_path(tmp_path)
    store.parent.mkdir()
    before = b'{"version": 1, "consents": []}'
    store.write_bytes(before)

    def fail_index(*args, **kwargs):
        raise PluginPackageError("plugin_index_invalid")

    monkeypatch.setattr(plugin_package, "_write_index", fail_index)
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(), tmp_path)
    assert exc.value.code == "plugin_index_invalid"
    assert store.read_bytes() == before
    assert not project_root(tmp_path).exists()


def test_rollback_reports_metadata_restore_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    first = install(tar_archive(), tmp_path)
    write_bytes = plugin_package.atomic_write_bytes

    def fail_index(*args, **kwargs):
        raise PluginPackageError("plugin_index_invalid")

    def fail_index_restore(path, *args, **kwargs):
        if path == first.index_file:
            raise OSError("fixture diagnostic")
        return write_bytes(path, *args, **kwargs)

    monkeypatch.setattr(plugin_package, "_write_index", fail_index)
    monkeypatch.setattr(plugin_package, "atomic_write_bytes", fail_index_restore)
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(default_manifest(version="2.0.0")), tmp_path)
    assert exc.value.code == "plugin_recovery_required"
    assert "index" in exc.value.detail
    assert "fixture diagnostic" not in str(exc.value)
    assert str(tmp_path) not in str(exc.value)
    assert json.loads((first.plugin_dir / "plugin.json").read_bytes())["version"] == "1.0.0"


def test_rollback_leaves_no_partial_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def boom(*_args, **_kwargs):
        raise PluginPackageError("plugin_index_invalid", "boom")

    monkeypatch.setattr(plugin_package, "_write_index", boom)
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(), tmp_path)
    assert exc.value.code == "plugin_index_invalid"
    assert not (tmp_path / ".harness").exists()


def test_secrets_from_mcp_file_do_not_leak_into_errors_or_index(tmp_path: Path):
    secret = f"synthetic-mcp-fixture:{tmp_path.name}"
    mcp_payload = json.dumps({
        "mcpServers": {
            "demo": {
                "env": {"PLUGIN_TOKEN": secret},
                "headers": {"Authorization": f"Bearer {secret}"},
            }
        }
    }).encode("utf-8")
    manifest_obj = default_manifest(
        capabilities=["network.egress"],
        components={"mcp": "mcp.json"},
    )
    data = tar_archive(manifest_obj, files={"mcp.json": mcp_payload})
    result = install(data, tmp_path, consent=("network.egress",))
    index_text = (result.index_file).read_text(encoding="utf-8")
    assert secret not in index_text
    assert secret not in repr(result)
    assert secret not in (result.plugin_dir / "plugin.json").read_text(encoding="utf-8")

    other_workspace = tmp_path / "other"
    other_workspace.mkdir()
    with pytest.raises(CapabilityError) as exc:
        install(data, other_workspace, consent=())
    assert secret not in str(exc.value)
    assert_no_traces(other_workspace)


# --- параметры установки ---

def test_invalid_scope_rejected(tmp_path: Path):
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(), tmp_path, scope="user")
    assert exc.value.code == "plugin_scope_invalid"


def test_missing_workspace_rejected(tmp_path: Path):
    with pytest.raises(PluginPackageError) as exc:
        install(tar_archive(), tmp_path / "missing")
    assert exc.value.code == "plugin_install_failed"
