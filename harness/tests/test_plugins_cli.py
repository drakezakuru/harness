"""S138-02 / S138-04: public CLI contracts with local fixtures only."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from sqwidix import cli
from sqwidix.trust import TRUST_STORE_ENV, TrustStore


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv(TRUST_STORE_ENV, str(tmp_path / "trusted/store.toml"))
    TrustStore().trust(root)

    def unexpected(*_args, **_kwargs):
        pytest.fail("unexpected provider, process, DNS or network access")

    monkeypatch.setattr(cli, "_default_deps", unexpected)
    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", unexpected)
    monkeypatch.setattr("sqwidix.network_gate.socket.getaddrinfo", unexpected)
    monkeypatch.setattr("sqwidix.mcp_stdio._read_server", unexpected)
    monkeypatch.setattr("sqwidix.recipes.run_bounded", unexpected)
    return root


def invoke(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(args), stdin=io.StringIO(), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def plugins(project: Path, *args: str, expected: int = 0) -> dict:
    code, out, err = invoke("plugins", *args, "--workdir", str(project), "--json")
    assert code == expected and err == "", (code, out, err)
    assert len(out.splitlines()) == 1
    return json.loads(out)


def test_list_inspect_and_patterns_are_config_free_and_inert(project: Path) -> None:
    marker = project / ".harness"
    marker.mkdir()
    (project / "harness.toml").write_text("invalid TOML")
    (marker / "mcp.json").write_text(json.dumps({"servers": {
        "docs": {"url": "https://example.invalid/internal", "headers": {"X-Test": "example value"},
                 "env": {"SAMPLE": "private marker"}},
    }}))
    (marker / "hooks.json").write_text(json.dumps({"hooks": [{"name": "preview", "command": "unused"}]}))
    result = plugins(project, "list")
    assert result == plugins(project, "list")
    assert [item["id"] for item in result["plugins"]] == ["builtin.policy", "builtin.redaction", "docs", "preview"]
    assert set(result["plugins"][0]) == {"id", "type", "enabled", "version", "engines", "sha256", "path", "source"}
    assert not (marker / "plugins.toml").exists()
    assert plugins(project, "disable", "do*") == {"ok": True, "pattern": "do*", "enabled": False}
    details = plugins(project, "inspect", "docs")
    assert details["header_names"] == ["X-Test"]
    assert details["reason"] == "pattern" and not details["enabled"]
    assert details["type"] == "mcp" and details["engines_status"]["ok"]
    assert plugins(project, "enable", "docs")["enabled"] is True
    assert plugins(project, "inspect", "docs")["enabled"] is True
    code, text, err = invoke("plugins", "inspect", "docs", "--workdir", str(project))
    assert code == 0 and err == "" and "X-Test" in text
    for marker_text in ("example value", "private marker", "SAMPLE", "/internal", "unused"):
        assert marker_text not in text + json.dumps(result) + json.dumps(details)


@pytest.mark.parametrize("name", ["builtin.policy", "builtin.redaction", "builtin.*"])
@pytest.mark.parametrize("action", ["enable", "disable"])
def test_builtin_toggles_refused_without_write(project: Path, action: str, name: str) -> None:
    assert plugins(project, action, name, expected=2)["error"] == "plugin_protected"
    assert not (project / ".harness").exists()


@pytest.mark.parametrize("args", [("list",), ("enable", "docs"), ("disable", "doc*"), ("inspect", "docs")])
def test_untrusted_workspace_refused_before_read_or_write(project: Path, args: tuple[str, ...]) -> None:
    TrustStore().untrust(project)
    assert plugins(project, *args, expected=2)["error"] == "permission_required"
    assert not (project / ".harness").exists()


def test_public_diagnostics_never_echo_bad_input(project: Path) -> None:
    assert plugins(project, "inspect", "missing", expected=2) == {"ok": False, "error": "plugin_unknown"}
    assert plugins(project, "enable", "../notes", expected=2)["error"] == "plugin_pattern_invalid"
    marker = project / ".harness"
    marker.mkdir()
    (marker / "mcp.json").write_text('{"servers": {"private value": 5}}')
    assert plugins(project, "list", expected=2) == {"ok": False, "error": "plugin_discovery_error"}
    code, out, err = invoke("plugins", "list", "--workdir", str(project))
    assert code == 2 and out == "" and "plugin_discovery_error" in err and "private value" not in err


def test_cli_explicit_mcp_profile_instead_of_workspace(project: Path) -> None:
    (project / ".harness").mkdir()
    (project / ".harness/mcp.json").write_text('{"servers": {"local": {}}}')
    profile = project.parent / "profile.json"
    profile.write_text('{"servers": {"external": {"headers": {"Authorization": "example"}}}}')
    profile.chmod(0o600)
    flag = ("--trusted-mcp-file", str(profile))
    data = plugins(project, "inspect", "external", *flag)
    assert data["source"] == "trusted" and data["header_names"] == ["Authorization"]
    assert "example" not in json.dumps(data)
    assert plugins(project, "inspect", "local", *flag, expected=2)["error"] == "plugin_unknown"
    profile.chmod(0o644)
    assert plugins(project, "list", *flag, expected=2)["error"] == "plugin_discovery_error"


def test_recipe_uses_project_patterns_and_only_the_existing_headless_path(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (project / "harness.toml").write_text('[workspace]\nroot = "."\n')
    skill = project / ".harness/skills/notes"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Not the task")
    recipe = project / "example.json"
    recipe.write_text(json.dumps({"version": 1, "title": "Notes", "extensions": ["skill:notes"], "prompt": "Read notes"}))
    calls = []

    def fake(env):
        assert env.args.offline and env.args.ephemeral and env.args.network == "denied"
        assert env.args.trusted_command == [] and not env.args.trusted_mcp_file
        calls.append(env.args.prompt)
        return 0

    monkeypatch.setattr(cli, "_cmd_run", fake)
    args = ("recipe", "run", recipe.name, "--workdir", str(project))
    assert invoke(*args)[0] == 0
    plugins(project, "disable", "not*")
    code, out, err = invoke(*args)
    assert code == 2 and out == "" and "recipe_extension_disabled" in err
    plugins(project, "enable", "notes")
    (skill / "plugin.json").write_text('{"id":"notes","version":"1.0.0","engines":">99.0.0"}')
    code, out, err = invoke(*args)
    assert code == 2 and out == "" and "recipe_extension_incompatible" in err
    (project / ".harness/plugins.toml").write_text("enabled = false")
    assert "plugin_store_invalid" in invoke(*args)[2]
    assert calls == ["Read notes"]


@pytest.mark.parametrize("extension", ["command:docs", "hook:preview", "mcp:local"])
def test_recipe_cannot_turn_inspector_metadata_into_execution_permission(
    project: Path, monkeypatch: pytest.MonkeyPatch, extension: str,
) -> None:
    marker = project / ".harness"
    (marker / "commands").mkdir(parents=True)
    (marker / "commands/docs.md").write_text("Text")
    (marker / "hooks.json").write_text('{"hooks":[{"name":"preview"}]}')
    (marker / "mcp.json").write_text('{"servers":{"local":{}}}')
    (project / "harness.toml").write_text('[workspace]\nroot = "."\n')
    (project / "task.json").write_text(json.dumps({"version": 1, "title": "Read", "extensions": [extension], "prompt": "Read"}))
    monkeypatch.setattr(cli, "_cmd_run", lambda *_: pytest.fail("metadata does not authorize a runner"))
    code, out, err = invoke("recipe", "run", "task.json", "--workdir", str(project))
    assert code == 2 and out == "" and "recipe_extension_missing" in err


REGISTRY = "https://extensions.example.test/index.json"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def archive(name: str = "notes") -> bytes:
    content = io.BytesIO()
    manifest = {
        "name": name, "version": "1.2.0", "engines": {"sqwidix": "*"},
        "capabilities": ["fs.write"], "components": {"commands": ["commands/notes.md"]},
    }
    with zipfile.ZipFile(content, "w") as package:
        package.writestr(zipfile.ZipInfo("plugin.json"), json.dumps(manifest))
        package.writestr(zipfile.ZipInfo("commands/notes.md"), b"# Inert sample")
    return content.getvalue()


def registry(monkeypatch: pytest.MonkeyPatch, entries: list[dict], **files: bytes) -> list[str]:
    from sqwidix import skills_marketplace as market

    calls: list[str] = []
    responses = {REGISTRY: json.dumps({"skills": entries}).encode()}
    responses.update({REGISTRY.removesuffix("index.json") + name: data for name, data in files.items()})

    def fetch(url: str, *, max_bytes: int, timeout: float) -> bytes:
        calls.append(url)
        if url not in responses:
            pytest.fail("unexpected transport request")
        return responses[url][:max_bytes]

    monkeypatch.setattr(market, "resolve_and_validate_public_ip", lambda *_: None)
    monkeypatch.setattr(market, "_fetch_bytes", fetch)
    return calls


def test_plugin_search_matches_tags_and_description_without_exposing_wire_fields(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = registry(monkeypatch, [
        {"name": "notes", "tags": ["paper"], "description": "internal message", "icon": "logo.svg"},
        {"name": "review", "kind": "command", "description": "paper sample", "version": "1.1.0",
         "url": "internal.md", "sha256": "f" * 64},
    ])
    results = plugins(project, "search", "paper", "--registry", REGISTRY)
    assert [item["name"] for item in results["plugins"]] == ["notes", "review"]
    assert "internal" not in json.dumps(results)
    result = plugins(project, "search", "paper", "--registry", REGISTRY, "--kind", "command")
    assert result["plugins"] == [results["plugins"][1]]
    assert calls == [REGISTRY, REGISTRY]
    assert not (project / ".harness").exists()


@pytest.mark.parametrize("action", ["search", "install"])
def test_unexpected_transport_errors_are_sanitized(
    project: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    registry(monkeypatch, [])

    class TransportFailure(Exception):
        pass

    def fail(*_args, **_kwargs):
        raise TransportFailure("https://example.invalid/private?field=demo; X-Example: private marker")

    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", fail)
    args = (action, "notes", "--registry", REGISTRY)
    assert plugins(project, *args, expected=2) == {"ok": False, "error": "extension_error"}
    code, out, err = invoke("plugins", *args, "--workdir", str(project))
    assert (code, out, err) == (2, "", "Ошибка расширений: extension_error\n")
    assert not (project / ".harness").exists()


@pytest.mark.parametrize("name", ["search", "install"])
def test_insecure_registry_rejected_without_fetch(project: Path, name: str) -> None:
    data = plugins(project, name, "notes", "--registry", "http://extensions.example.test/index.json", expected=2)
    assert data["error"] == "index_url_invalid"


def test_named_install_requires_index_digest_even_with_pin(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = registry(monkeypatch, [{"name": "notes"}])
    response = plugins(project, "install", "notes", "--registry", REGISTRY, "--sha256", "f" * 64, expected=2)
    assert response["error"] == "index_sha256_required"
    assert calls == [REGISTRY] and not (project / ".harness").exists()


@pytest.mark.parametrize(("reference", "code"), [
    ("https://other.example.test/notes.md", "index_origin_forbidden"),
    ("http://extensions.example.test/notes.md", "index_url_invalid"),
])
def test_named_install_delegates_origin_policy(
    project: Path, monkeypatch: pytest.MonkeyPatch, reference: str, code: str,
) -> None:
    calls = registry(monkeypatch, [{"name": "notes", "url": reference, "sha256": "f" * 64}])
    assert plugins(project, "install", "notes", "--registry", REGISTRY, expected=2)["error"] == code
    assert calls == [REGISTRY] and not (project / ".harness").exists()


@pytest.mark.parametrize(("kind", "resource", "data", "capability"), [
    ("skill", "SKILL.md", b"# Notes", None),
    ("plugin", "notes.zip", archive(), "fs.write"),
    ("mcp", "profile.json", b'{"servers":{"notes":{"headers":{"X-Test":"private marker"}}}}', "network.egress"),
    ("hook", "hook.json", b'{"hooks":[{"event":"Stop"}]}', "hooks.install"),
    ("command", "notes.md", b"# Note", "fs.write"),
])
def test_cli_installs_fixture_data_by_kind_without_activating_it(
    project: Path, monkeypatch: pytest.MonkeyPatch, kind: str, resource: str, data: bytes, capability: str | None,
) -> None:
    entry = {"name": "notes", "kind": kind, "sha256": _sha(data), "version": "1.2.0", "engines": "*",
             "archive" if kind == "plugin" else "url": resource}
    calls = registry(monkeypatch, [entry], **{resource: data})
    args = ["install", "notes", "--kind", kind, "--scope", "project", "--registry", REGISTRY]
    if capability:
        refused = plugins(project, *args, expected=2)
        assert refused == {"ok": False, "error": "capability_consent_required", "missing": [capability]}
        assert not (project / ".harness").exists()
        args.extend(["--consent", capability])
        calls.clear()
    result = plugins(project, *args)
    assert result["kind"] == kind and result["scope"] == "project" and result["sha256"] == _sha(data)
    assert Path(result["path"]).is_dir()
    assert calls == [REGISTRY, REGISTRY.removesuffix("index.json") + resource]
    detail = plugins(project, "inspect", "notes")
    assert detail["enabled"] and detail["source"] == "project"
    assert "private marker" not in json.dumps([result, detail])
    assert plugins(project, "disable", "notes")["enabled"] is False
    assert not plugins(project, "inspect", "notes")["enabled"]
    assert Path(result["path"]).is_dir()
    assert len(calls) == 2


@pytest.mark.parametrize("scope", ["project", "global"])
def test_local_install_requires_exact_digest_and_explicit_capabilities(project: Path, scope: str) -> None:
    data = archive()
    (project / "sample.zip").write_bytes(data)
    args = ("install", "sample.zip", "--scope", scope)
    assert plugins(project, *args, expected=2)["error"] == "plugin_sha256_required"
    assert plugins(project, *args, "--sha256", "0" * 64, expected=2)["error"] == "plugin_sha256_mismatch"
    assert plugins(project, *args, "--sha256", _sha(data), expected=2)["missing"] == ["fs.write"]
    assert not (project / ".harness").exists()
    data = plugins(project, *args, "--sha256", _sha(data), "--consent", "fs.write")
    root = project / ".harness" if scope == "project" else Path.home() / ".config/sqwidix"
    assert Path(data["path"]) == root / "plugins/notes"
    details = plugins(project, "inspect", "notes")
    assert details["source"] == scope and details["components"] == ["commands/notes.md"]
    assert details["enabled"] is True


def test_local_source_and_destination_must_be_real_and_workspace_trusted(project: Path) -> None:
    source = project / "source.zip"
    source.write_bytes(archive())
    link = project / "alias.zip"
    link.symlink_to(source)
    options = ("--sha256", _sha(source.read_bytes()), "--consent", "fs.write")
    assert plugins(project, "install", link.name, *options, expected=2)["error"] == "plugin_path_invalid"
    (project / ".harness").mkdir()
    target = project.parent / "unused"
    target.mkdir()
    (project / ".harness/plugins").symlink_to(target, target_is_directory=True)
    assert plugins(project, "install", source.name, *options, expected=2)["error"] == "plugin_path_invalid"
    TrustStore().untrust(project)
    assert plugins(project, "install", "notes", expected=2)["error"] == "permission_required"
    assert not list(target.iterdir())
