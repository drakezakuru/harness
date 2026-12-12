"""S138-04: общий индекс расширений — kind/version/engines/icon, same-origin, sha256, routing.

Покрыто: смешанный индекс и backward compat (kind отсутствует → skill), строгая
валидация новых полей, поиск/выбор записи, обязательный sha256 до сети и записи,
относительный/чужой origin, http, credentials, icon traversal, установка skill и
plugin-пакета, установка mcp/hook/command одним файлом с consent P3, ошибки без
частичных файлов, localhost-исключение для тестов.
"""

from __future__ import annotations

import hashlib
import json
import socket
import tarfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

import pytest
from sqwidix import skills_marketplace as marketplace
from sqwidix.extension_index import (
    ExtensionIndexError,
    check_extension_engines,
    fetch_extension_index,
    install_extension,
    install_extension_entry,
    parse_extension_index,
    search_extensions,
)
from sqwidix.plugin_capabilities import CONSENT_STORE_NAME, consent_store_path, load_consents
from sqwidix.skills_marketplace import MarketplaceError, install_marketplace_skill

BASE = "https://extensions.example.test"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _entry(name: str, **overrides) -> dict:
    data: dict = {"name": name, "description": f"{name} extension", "tags": ["demo"], "path": name}
    data.update(overrides)
    return data


def _index(entries: list[dict], **root) -> bytes:
    payload: dict = {"version": 1, "skills": entries}
    payload.update(root)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _mock_registry(monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes], calls: list[str] | None = None) -> str:
    """Подменить DNS (публичный IP) и скачивание; файлы отдаются по относительному пути URL."""
    monkeypatch.setattr(
        "sqwidix.network_gate.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    def fake_fetch(url: str, *, max_bytes: int, timeout: float = 10.0) -> bytes:
        if calls is not None:
            calls.append(url)
        rel = url[len(BASE):]
        if rel not in files:
            raise MarketplaceError(f"HTTP 404: {rel}", "index_not_found")
        return files[rel][:max_bytes]

    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", fake_fetch)
    return f"{BASE}/index.json"


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _assert_nothing_installed(workspace: Path) -> None:
    assert not (workspace / ".harness" / "plugins").exists()
    assert not (workspace / ".harness" / CONSENT_STORE_NAME).exists()


def _package_zip(
    *,
    name: str = "plugin-demo",
    version: str = "1.0.0",
    engines: str = ">=0.1.0",
    capabilities: tuple[str, ...] = ("fs.write",),
    components: dict | None = None,
    files: dict[str, bytes] | None = None,
) -> bytes:
    manifest = {
        "name": name,
        "version": version,
        "description": "Demo package",
        "engines": {"sqwidix": engines},
        "capabilities": list(capabilities),
        "components": components or {"commands": ["commands/build.md"]},
    }
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("plugin.json", json.dumps(manifest, ensure_ascii=False))
        for rel, payload in (files or {"commands/build.md": b"# Build\n"}).items():
            archive.writestr(rel, payload)
    return buffer.getvalue()


# --- разбор индекса ---------------------------------------------------------------------

def test_parse_mixed_index_all_kinds_and_fields() -> None:
    index = parse_extension_index({"version": 1, "skills": [
        _entry("skill-one", kind="skill", version="1.2.3", engines=">=0.1.0 <0.2.0",
               sha256="a" * 64, icon="icons/skill.svg"),
        _entry("mcp-one", kind="mcp", path="mcp.json", sha256="b" * 64),
        _entry("hook-one", kind="hook", path="hooks.json", sha256="c" * 64),
        _entry("command-one", kind="command", path="command.md", sha256="d" * 64),
        _entry("plugin-one", kind="plugin", archive="plugin-one.zip", sha256="e" * 64),
    ]})
    assert index.kinds() == ("command", "hook", "mcp", "plugin", "skill")
    assert [entry.name for entry in index.entries] == [
        "skill-one", "mcp-one", "hook-one", "command-one", "plugin-one",
    ]
    skill = index.select("skill-one")
    assert (skill.kind, skill.version, skill.engines, skill.icon) == (
        "skill", "1.2.3", ">=0.1.0 <0.2.0", "icons/skill.svg",
    )
    assert skill.to_dict()["kind"] == "skill"
    assert index.select("plugin-one").kind == "plugin"


def test_parse_legacy_index_without_new_fields_is_skill() -> None:
    index = parse_extension_index({"version": 1, "skills": [
        {"name": "legacy", "description": "old", "tags": ["old"], "path": "legacy", "sha256": "f" * 64},
    ]})
    entry = index.select("legacy")
    assert entry.kind == "skill"
    assert entry.version is None and entry.engines == "" and entry.icon is None
    assert index.search("old")[0].name == "legacy"


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("kind", "extension", "index_kind_invalid"),
        ("kind", "skills", "index_kind_invalid"),
        ("version", "1.0", "index_version_invalid"),
        ("version", 3, "index_version_invalid"),
        ("engines", ">=banana", "index_engines_invalid"),
        ("engines", ["*"], "index_engines_invalid"),
        ("icon", "../escape.svg", "index_icon_invalid"),
        ("icon", "/absolute.svg", "index_icon_invalid"),
        ("icon", "https://evil.example/icon.svg", "index_icon_invalid"),
        ("icon", "icons/../../escape.svg", "index_icon_invalid"),
        ("icon", "icons\\icon.svg", "index_icon_invalid"),
    ],
)
def test_parse_rejects_invalid_new_fields(field: str, value, code: str) -> None:
    with pytest.raises(ExtensionIndexError) as caught:
        parse_extension_index({"version": 1, "skills": [_entry("demo", **{field: value})]})
    assert caught.value.code == code


def test_parse_rejects_duplicate_name_and_kind() -> None:
    with pytest.raises(ExtensionIndexError) as caught:
        parse_extension_index({"version": 1, "skills": [
            _entry("demo", sha256="a" * 64),
            _entry("demo", sha256="b" * 64),
        ]})
    assert caught.value.code == "index_duplicate"


def test_same_name_different_kinds_is_allowed_and_selected_by_kind() -> None:
    index = parse_extension_index({"version": 1, "skills": [
        _entry("shared", kind="skill", sha256="a" * 64),
        _entry("shared", kind="mcp", path="shared.json", sha256="b" * 64),
    ]})
    assert index.select("shared", kind="skill").kind == "skill"
    assert index.select("shared", kind="mcp").path == "shared.json"
    with pytest.raises(ExtensionIndexError) as caught:
        index.select("shared")
    assert caught.value.code == "extension_ambiguous"


def test_select_missing_name_is_extension_not_found() -> None:
    index = parse_extension_index({"version": 1, "skills": [_entry("demo", sha256="a" * 64)]})
    with pytest.raises(ExtensionIndexError) as caught:
        index.select("absent")
    assert caught.value.code == "extension_not_found"
    with pytest.raises(ExtensionIndexError) as caught:
        index.select("../escape")
    assert caught.value.code == "extension_name_invalid"


def test_search_filters_by_kind_and_ranks_name_tags_description() -> None:
    index = parse_extension_index({"version": 1, "skills": [
        _entry("deploy", kind="skill", description="deploy skill", sha256="a" * 64),
        _entry("deployer", kind="mcp", description="deploy over mcp", tags=["deploy"], sha256="b" * 64),
        _entry("unrelated", kind="command", description="nothing", sha256="c" * 64),
    ]})
    assert [entry.name for entry in index.search("deploy")] == ["deploy", "deployer"]
    assert [entry.name for entry in index.search("deploy", kind="mcp")] == ["deployer"]
    assert index.search("deploy", kind="command") == []


def test_fetch_extension_index_mixed(monkeypatch: pytest.MonkeyPatch) -> None:
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([
            _entry("skill-one", sha256="a" * 64),
            _entry("mcp-one", kind="mcp", path="mcp.json", sha256="b" * 64),
        ]),
    })
    index = fetch_extension_index(url)
    assert index.registry_url == url
    assert [entry.name for entry in index.search("")] == ["skill-one", "mcp-one"]
    assert [entry.name for entry in search_extensions("", registry_url=url, kind="mcp")] == ["mcp-one"]


# --- skill: sha256/origin/установка -----------------------------------------------------

def test_install_skill_from_index(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    skill_md = b"# Demo skill\n"
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("demo", sha256=_sha(skill_md), icon="icons/demo.svg")]),
        "/demo/SKILL.md": skill_md,
    })
    result = install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert result.kind == "skill" and result.name == "demo"
    assert result.skill is not None and result.skill.skill_file.read_bytes() == skill_md
    assert result.to_dict()["kind"] == "skill"


def test_install_skill_icon_is_not_downloaded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    skill_md = b"# Demo skill\n"
    calls: list[str] = []
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("demo", sha256=_sha(skill_md), icon="icons/demo.svg")]),
        "/demo/SKILL.md": skill_md,
        "/icons/demo.svg": b"<svg/>",
    }, calls=calls)
    install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert not any(call.endswith("demo.svg") for call in calls)


def test_install_skill_absolute_same_origin_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    skill_md = b"# Absolute\n"
    index = parse_extension_index({"version": 1, "skills": [
        _entry("demo", url=f"{BASE}/skills/demo/SKILL.md", sha256=_sha(skill_md)),
    ]})
    _mock_registry(monkeypatch, {"/skills/demo/SKILL.md": skill_md})
    result = install_extension_entry(
        index.select("demo"), registry_url=f"{BASE}/index.json", scope="global", target_root=tmp_path,
    )
    assert result.skill is not None and result.skill.skill_file.read_bytes() == skill_md


def test_install_skill_cross_origin_rejected_before_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    skill_md = b"# Evil\n"
    calls: list[str] = []
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("demo", url="https://evil.example/skill.md", sha256=_sha(skill_md))]),
        "/demo/SKILL.md": skill_md,
    }, calls=calls)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert caught.value.code == "index_origin_forbidden"
    assert calls == [url]
    assert not (tmp_path / "root" / "demo").exists()


@pytest.mark.parametrize(
    ("bad_url", "code"),
    [
        ("http://extensions.example.test/skill.md", "index_url_invalid"),
        ("https://user:secret@extensions.example.test/skill.md", "index_url_invalid"),
        ("ftp://extensions.example.test/skill.md", "index_url_invalid"),
    ],
)
def test_install_skill_rejects_unsafe_component_urls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_url: str, code: str,
) -> None:
    calls: list[str] = []
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("demo", url=bad_url, sha256="a" * 64)]),
    }, calls=calls)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert caught.value.code == code
    assert calls == [url]
    assert not (tmp_path / "root" / "demo").exists()


def test_install_skill_requires_sha256_before_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    url = _mock_registry(monkeypatch, {"/index.json": _index([_entry("demo")])}, calls=calls)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert caught.value.code == "index_sha256_required"
    assert calls == [url]
    assert not (tmp_path / "root" / "demo").exists()


def test_install_skill_rejects_malformed_sha256_before_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[str] = []
    url = _mock_registry(monkeypatch, {"/index.json": _index([_entry("demo", sha256="xyz")])}, calls=calls)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert caught.value.code == "index_sha256_invalid"
    assert calls == [url]


def test_install_skill_sha_mismatch_leaves_no_partial_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("demo", sha256="0" * 64)]),
        "/demo/SKILL.md": b"# Tampered\n",
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert caught.value.code == "index_sha256_mismatch"
    assert not (tmp_path / "root").exists()


def test_install_skill_requires_workspace_for_project_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    skill_md = b"# Demo\n"
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("demo", sha256=_sha(skill_md))]),
        "/demo/SKILL.md": skill_md,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, scope="project")
    assert caught.value.code == "extension_workspace_required"


def test_localhost_http_registry_end_to_end(tmp_path: Path) -> None:
    skill_md = b"# Local skill\n"
    files: dict[str, bytes] = {
        "/index.json": _index([_entry("demo", sha256=_sha(skill_md))]),
        "/demo/SKILL.md": skill_md,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = files.get(self.path)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/index.json"
        result = install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
        assert result.skill is not None and result.skill.skill_file.read_bytes() == skill_md
    finally:
        server.shutdown()
        server.server_close()


# --- mcp/hook/command: один файл + consent P3 -------------------------------------------

def test_component_mcp_without_consent_installs_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    payload = b'{"servers": {"demo": {"command": "/usr/bin/demo"}}}'
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("mcp-demo", kind="mcp", path="mcp.json", sha256=_sha(payload))]),
        "/mcp.json": payload,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("mcp-demo", registry_url=url, workspace=workspace)
    assert caught.value.code == "capability_consent_required"
    _assert_nothing_installed(workspace)


@pytest.mark.parametrize(
    ("kind", "name", "path", "payload", "consent", "rel"),
    [
        ("mcp", "mcp-demo", "mcp.json", b'{"servers": {"demo": {"command": "/usr/bin/demo"}}}',
         "network.egress", "mcp.json"),
        ("hook", "hook-demo", "hooks.json", b'{"PreToolUse": []}', "hooks.install", "hooks.json"),
        ("command", "cmd-demo", "cmd.md", b"# Build\n\nRun the build.\n", "fs.write", "commands/cmd-demo.md"),
    ],
)
def test_component_single_file_install_with_consent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    kind: str, name: str, path: str, payload: bytes, consent: str, rel: str,
) -> None:
    workspace = _workspace(tmp_path)
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry(name, kind=kind, path=path, sha256=_sha(payload))]),
        f"/{path}": payload,
    })
    result = install_extension(name, registry_url=url, workspace=workspace, consent=consent)
    assert result.kind == kind and result.name == name and result.scope == "project"
    plugin_dir = workspace / ".harness" / "plugins" / name
    assert (plugin_dir / rel).read_bytes() == payload
    manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["components"]
    index_file = workspace / ".harness" / "plugins" / "plugins-index.json"
    assert json.loads(index_file.read_text(encoding="utf-8"))["plugins"][0]["id"] == name
    consent_record = load_consents(consent_store_path(workspace))[name]
    assert consent_record.capabilities == (consent,)
    assert result.sha256 == _sha(payload)


def test_component_unknown_consent_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    payload = b'{"servers": {}}'
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("mcp-demo", kind="mcp", path="mcp.json", sha256=_sha(payload))]),
        "/mcp.json": payload,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("mcp-demo", registry_url=url, workspace=workspace, consent="network.read")
    assert caught.value.code == "capability_unknown"
    _assert_nothing_installed(workspace)


def test_component_invalid_json_rejected_without_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    payload = b"not json"
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("mcp-demo", kind="mcp", path="mcp.json", sha256=_sha(payload))]),
        "/mcp.json": payload,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("mcp-demo", registry_url=url, workspace=workspace, consent="network.egress")
    assert caught.value.code == "extension_component_invalid"
    _assert_nothing_installed(workspace)


def test_component_command_shell_directive_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    payload = b"# Build\n\nRun !`rm -rf /` now.\n"
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("cmd-demo", kind="command", path="cmd.md", sha256=_sha(payload))]),
        "/cmd.md": payload,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("cmd-demo", registry_url=url, workspace=workspace, consent="fs.write")
    assert caught.value.code == "extension_component_invalid"
    _assert_nothing_installed(workspace)


def test_component_archive_field_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    url = _mock_registry(monkeypatch, {"/index.json": _index([
        _entry("mcp-demo", kind="mcp", archive="mcp.tar.gz", sha256="a" * 64),
    ])})
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("mcp-demo", registry_url=url, workspace=workspace, consent="network.egress")
    assert caught.value.code == "extension_archive_required"
    _assert_nothing_installed(workspace)


def test_component_requires_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    url = _mock_registry(monkeypatch, {"/index.json": _index([
        _entry("mcp-demo", kind="mcp", path="mcp.json", sha256="a" * 64),
    ])})
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("mcp-demo", registry_url=url, consent="network.egress")
    assert caught.value.code == "extension_workspace_required"


# --- plugin: пакет P3 ------------------------------------------------------------------

def test_plugin_package_install_from_mixed_index(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    package = _package_zip()
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("plugin-demo", kind="plugin", version="1.0.0",
                                     archive="plugin-demo.zip", sha256=_sha(package))]),
        "/plugin-demo.zip": package,
    })
    result = install_extension(
        "plugin-demo", registry_url=url, workspace=workspace, consent="fs.write",
    )
    assert result.kind == "plugin" and result.version == "1.0.0"
    plugin_dir = workspace / ".harness" / "plugins" / "plugin-demo"
    assert (plugin_dir / "commands" / "build.md").read_bytes() == b"# Build\n"
    assert (plugin_dir / "plugin.json").exists()
    assert result.package is not None and result.package.capabilities == ("fs.write",)


def test_plugin_package_missing_consent_installs_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    package = _package_zip()
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("plugin-demo", kind="plugin", archive="pkg.zip", sha256=_sha(package))]),
        "/pkg.zip": package,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("plugin-demo", registry_url=url, workspace=workspace)
    assert caught.value.code == "capability_consent_required"
    _assert_nothing_installed(workspace)


def test_plugin_package_version_mismatch_rejected_before_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    package = _package_zip(version="1.0.0")
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("plugin-demo", kind="plugin", version="2.0.0",
                                     archive="pkg.zip", sha256=_sha(package))]),
        "/pkg.zip": package,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("plugin-demo", registry_url=url, workspace=workspace, consent="fs.write")
    assert caught.value.code == "extension_version_mismatch"
    _assert_nothing_installed(workspace)


def test_plugin_package_name_mismatch_rejected_before_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    package = _package_zip(name="other-pack")
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("plugin-demo", kind="plugin", archive="pkg.zip", sha256=_sha(package))]),
        "/pkg.zip": package,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("plugin-demo", registry_url=url, workspace=workspace, consent="fs.write")
    assert caught.value.code == "extension_name_mismatch"
    _assert_nothing_installed(workspace)


def test_plugin_package_engines_from_manifest_are_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path)
    package = _package_zip(engines=">=9.0.0")
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("plugin-demo", kind="plugin", archive="pkg.zip", sha256=_sha(package))]),
        "/pkg.zip": package,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("plugin-demo", registry_url=url, workspace=workspace, consent="fs.write")
    assert caught.value.code == "plugin_engines_incompatible"
    _assert_nothing_installed(workspace)


def test_plugin_requires_workspace_and_archive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    url = _mock_registry(monkeypatch, {"/index.json": _index([
        _entry("plugin-demo", kind="plugin", archive="pkg.zip", sha256="a" * 64),
    ])})
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("plugin-demo", registry_url=url, consent="fs.write")
    assert caught.value.code == "extension_workspace_required"

    url = _mock_registry(monkeypatch, {"/index.json": _index([
        _entry("plugin-demo", kind="plugin", url="notes.txt", sha256="a" * 64),
    ])})
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension(
            "plugin-demo", registry_url=url, workspace=_workspace(tmp_path), consent="fs.write",
        )
    assert caught.value.code == "extension_archive_required"


# --- engines/маршрутизация/общие ошибки ------------------------------------------------

def test_index_engines_incompatible_fails_before_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    skill_md = b"# Future\n"
    calls: list[str] = []
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("demo", engines=">=9.0.0 <10.0.0", sha256=_sha(skill_md))]),
        "/demo/SKILL.md": skill_md,
    }, calls=calls)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert caught.value.code == "extension_engines_incompatible"
    assert calls == [url]


def test_check_extension_engines_accepts_matching_and_legacy() -> None:
    entry = parse_extension_index({"version": 1, "skills": [
        _entry("demo", engines=">=0.1.0 <1.0.0", sha256="a" * 64),
        _entry("legacy", sha256="b" * 64),
    ]})
    check_extension_engines(entry.select("demo"), current_version="0.1.5")
    check_extension_engines(entry.select("legacy"), current_version="0.1.5")
    with pytest.raises(ExtensionIndexError) as caught:
        check_extension_engines(entry.select("demo"), current_version="1.0.0")
    assert caught.value.code == "extension_engines_incompatible"


def test_install_requires_kind_for_ambiguous_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    skill_md = b"# Skill\n"
    mcp = b'{"servers": {}}'
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([
            _entry("shared", sha256=_sha(skill_md)),
            _entry("shared", kind="mcp", path="mcp.json", sha256=_sha(mcp)),
        ]),
        "/shared/SKILL.md": skill_md,
        "/mcp.json": mcp,
    })
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("shared", registry_url=url, scope="global", target_root=tmp_path / "root")
    assert caught.value.code == "extension_ambiguous"

    result = install_extension("shared", kind="mcp", registry_url=url,
                               workspace=_workspace(tmp_path), consent="network.egress")
    assert result.kind == "mcp"


def test_install_scope_is_validated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    url = _mock_registry(monkeypatch, {"/index.json": _index([_entry("demo", sha256="a" * 64)])})
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, scope="system", target_root=tmp_path)
    assert caught.value.code == "extension_scope_invalid"


def test_explicit_sha_must_match_index_entry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    skill_md = b"# Demo\n"
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("demo", sha256=_sha(skill_md))]),
        "/demo/SKILL.md": skill_md,
    })
    index = fetch_extension_index(url)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension_entry(
            index.select("demo"),
            registry_url=url,
            scope="global",
            target_root=tmp_path,
            expected_sha256="b" * 64,
        )
    assert caught.value.code == "index_sha256_mismatch"
    assert not (tmp_path / "demo").exists()


def test_marketplace_skill_install_still_works_for_legacy_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    skill_md = b"# Legacy\n"
    url = _mock_registry(monkeypatch, {
        "/index.json": _index([_entry("legacy", sha256=_sha(skill_md))]),
        "/legacy/SKILL.md": skill_md,
    })
    installed = install_marketplace_skill("legacy", registry_url=url, target_root=tmp_path / "root")
    assert installed.skill_file.read_bytes() == skill_md


# --- Транзакция skill: только синтетические файлы в tmp_path ----------------------------

def _local_skill_index(monkeypatch: pytest.MonkeyPatch, *, archive: bool) -> str:
    data = b"---\nname: demo\ndescription: Example\n---\n# Demo\n"
    entry = _entry("demo")
    path = "/demo/SKILL.md"
    if archive:
        entry["archive"] = "demo.tar"
        path = "/demo.tar"
        output = BytesIO()
        with tarfile.open(fileobj=output, mode="w") as bundle:
            info = tarfile.TarInfo("demo/SKILL.md")
            info.size = len(data)
            bundle.addfile(info, BytesIO(data))
        data = output.getvalue()
    entry["sha256"] = _sha(data)
    return _mock_registry(monkeypatch, {"/index.json": _index([entry]), path: data})


@pytest.mark.parametrize("archive", [False, True])
def test_skill_index_write_failure_leaves_no_partial_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive: bool,
) -> None:
    url = _local_skill_index(monkeypatch, archive=archive)
    write_index = marketplace._write_index_entry

    def fail_after_write(*args, **kwargs):
        write_index(*args, **kwargs)
        raise OSError("fixture diagnostic")

    monkeypatch.setattr(marketplace, "_write_index_entry", fail_after_write)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, workspace=tmp_path)
    assert not list(tmp_path.iterdir())
    assert "fixture diagnostic" not in str(caught.value)


@pytest.mark.parametrize("archive", [False, True])
def test_skill_publication_rolls_back_all_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive: bool,
) -> None:
    url = _local_skill_index(monkeypatch, archive=archive)
    first = tmp_path / ".harness" / "skills"
    second = tmp_path / ".claude" / "skills"
    (first / "demo").mkdir(parents=True)
    old_index = b'{"version":1,"skills":[{"name":"demo"}]}'
    (first / "skills-index.json").write_bytes(old_index)
    (first / "demo" / "SKILL.md").write_bytes(b"# Previous")
    (first / "demo" / "notes.md").write_bytes(b"Notes")
    rename = marketplace.os.rename

    def fail_second_index(src, dst, *args, **kwargs):
        if Path(dst) == second / "skills-index.json":
            raise OSError("fixture diagnostic")
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(marketplace.os, "rename", fail_second_index)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, workspace=tmp_path, target="all")
    assert caught.value.code == "index_write_failed"
    assert "fixture diagnostic" not in str(caught.value)
    assert list(tmp_path.iterdir()) == [first.parent]
    assert (first / "skills-index.json").read_bytes() == old_index
    assert (first / "demo" / "SKILL.md").read_bytes() == b"# Previous"
    assert (first / "demo" / "notes.md").read_bytes() == b"Notes"
    assert not list(first.rglob(".*"))


def test_skill_failed_archive_restore_retains_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = _local_skill_index(monkeypatch, archive=True)
    root = tmp_path / ".harness" / "skills"
    (root / "demo").mkdir(parents=True)
    old_index = b'{"version":1,"skills":[{"name":"demo"}]}'
    (root / "skills-index.json").write_bytes(old_index)
    (root / "demo" / "SKILL.md").write_bytes(b"# Previous")
    rename = marketplace.os.rename

    def fail_publish_and_restore(src, dst, *args, **kwargs):
        if Path(dst) == root / "demo":
            raise OSError("fixture diagnostic")
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(marketplace.os, "rename", fail_publish_and_restore)
    with pytest.raises(ExtensionIndexError) as caught:
        install_extension("demo", registry_url=url, workspace=tmp_path)
    assert caught.value.code == "index_recovery_required"
    backup, = root.glob(".demo.old-*")
    assert (backup / "SKILL.md").read_bytes() == b"# Previous"
    assert (root / "skills-index.json").read_bytes() == old_index
    assert not list(root.glob(".demo.stage-*"))
    assert backup.name in str(caught.value)
    assert str(tmp_path) not in str(caught.value)
    assert "fixture diagnostic" not in str(caught.value)


@pytest.mark.parametrize("archive", [False, True])
def test_skill_successful_reinstall_preserves_other_index_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive: bool,
) -> None:
    url = _local_skill_index(monkeypatch, archive=archive)
    root = tmp_path / ".harness" / "skills"
    (root / "demo").mkdir(parents=True)
    (root / "skills-index.json").write_bytes(b'{"version":1,"skills":[{"name":"other"},{"name":"demo"}]}')
    (root / "demo" / "SKILL.md").write_bytes(b"# Previous")
    notes = root / "demo" / "notes.md"
    notes.write_bytes(b"Notes")
    result = install_extension("demo", registry_url=url, workspace=tmp_path)
    assert (result.path / "SKILL.md").read_bytes().endswith(b"# Demo\n")
    assert notes.exists() is not archive
    entries = json.loads(result.index_file.read_bytes())["skills"]
    assert [entry["name"] for entry in entries] == ["other", "demo"]
    assert entries[1]["sha256"] == result.sha256
    assert not list(root.rglob(".*"))
