"""Offline fixtures only; no real server, key, rsync or secret reads."""

from dataclasses import asdict, replace
from pathlib import Path
import base64
import builtins
import os
import socket
import subprocess

import pytest

from sqwidix.config import Config, ConfigError, ModelConfig, SessionConfig, WorkspaceConfig, load, parse
from sqwidix.profile import ProfileError, ServerProfile
from sqwidix.sync_preview import PreviewError, offline_upload_preview


FP = "SHA256:" + base64.b64encode(bytes(32)).decode().rstrip("=")


def profile(**changes):
    values = dict(owner_id="owner-test", server_id="server-test", host="Example.invalid",
                  user="worker", workspace="/srv/project", fingerprint=FP, key_ref="test-key-reference")
    values.update(changes)
    return ServerProfile(**values)


def config(tmp_path, **changes):
    root = tmp_path / "project folder"
    root.mkdir(exist_ok=True)
    cfg = Config(server=profile(), workspace=WorkspaceConfig(str(root)),
                 session=SessionConfig(str(tmp_path / "history")))
    return replace(cfg, **changes)


def preview(cfg, **changes):
    args = dict(owner_id="owner-test", staging_id="snapshot-1")
    args.update(changes)
    return offline_upload_preview(cfg, **args)


@pytest.mark.parametrize("host,normalized", [
    ("Example.invalid", "example.invalid"), ("192.0.2.1", "192.0.2.1"),
    ("2001:db8::1", "2001:db8::1"), ("localhost", "localhost"),
])
def test_hosts_without_dns(host, normalized):
    assert profile(host=host).host == normalized


@pytest.mark.parametrize("field,value", [
    ("host", "-oProxyCommand=evil"), ("host", "host;touch x"), ("host", "host\n-oX"),
    ("host", "ssh://host"), ("host", "user@host"), ("host", "host..invalid"),
    ("host", "999.0.0.1"), ("host", "[::1]"), ("host", "fe80::1%eth0"),
    ("host", "host."), ("host", " host"), ("port", True), ("port", 0),
    ("port", 65536), ("port", "22"), ("port", 22.5), ("user", "-evil"),
    ("user", "user;id"), ("user", "u@h"), ("user", "x\n"),
    ("workspace", "/"), ("workspace", "/srv"), ("workspace", "~/project"),
    ("workspace", "/srv/../etc"), ("workspace", "/srv//project"),
    ("workspace", "/srv/project/"), ("workspace", "/srv/project;id"),
    ("workspace", "/srv/$(id)"), ("workspace", "/etc/project"),
    ("workspace", "/srv/-options"), ("fingerprint", "MD5:00:00"),
    ("fingerprint", "SHA256:" + "A" * 42), ("fingerprint", "SHA256:" + "A" * 42 + "B"),
    ("fingerprint", FP + "="), ("key_ref", "-----BEGIN PRIVATE KEY-----\nFAKE"),
    ("key_ref", "/home/test/key"), ("key_ref", "key;id"), ("owner_id", "../owner"),
])
def test_profile_rejects_unsafe_values(field, value):
    with pytest.raises(ProfileError) as err:
        profile(**{field: value})
    assert repr(value) not in str(err.value)


def test_profile_toml_reuses_strict_config(tmp_path):
    data = asdict(profile())
    assert parse({"server": data}).server == profile()
    assert Config().server is None
    p = tmp_path / "preview.toml"
    p.write_text("[server]\n" + "\n".join(f'{k} = "{v}"' if isinstance(v, str) else f"{k} = {v}" for k, v in data.items()))
    assert load(p).server == profile()
    for raw in ({}, {**data, "private_key": "FAKE"}, {**data, "direction": "download"}, {**data, "delete": True}, []):
        with pytest.raises(ConfigError):
            parse({"server": raw})
    assert "test-key-reference" not in repr(profile())


def test_upload_manifest_templates_and_ipv6(tmp_path):
    cfg = config(tmp_path, server=profile(host="2001:db8::1", port=2222))
    root = Path(cfg.workspace.root)
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("print('fixture')")
    (root / "README file.md").write_text("fixture")
    result = preview(cfg)
    assert result.files == ("README file.md", "src/main.py")
    assert result.files_from_bytes == b"README file.md\0src/main.py\0"
    assert result.destination == "worker@[2001:db8::1]:/srv/project/staging/snapshot-1/"
    assert result.direction == "upload" and result.mode == "offline preview" and not result.executable
    argv = result.rsync_argv_template
    assert argv[-3:] == ("--", str(root) + "/", result.destination)
    assert {"--dry-run", "--itemize-changes", "--checksum", "--perms", "--from0", "--files-from=-"} <= set(argv)
    assert "--ignore-existing" not in argv  # leftovers of an earlier attempt must never pass for delivered files
    assert not any(arg.startswith(("--delete", "--remove-source", "--inplace", "--append", "--copy-links")) for arg in argv)
    assert result.ssh_argv_template[-2:] == ("-p", "2222")
    assert "StrictHostKeyChecking=yes" in result.ssh_argv_template
    assert profile().key_ref not in repr(result)
    assert "no rsync dry-run" in result.limitations[0]


def test_exclusions_at_every_depth_and_custom_secret_session_paths(tmp_path):
    cfg = config(tmp_path)
    root = Path(cfg.workspace.root)
    paths = [".env", ".env.local", ".git/config", ".ssh/id_ed25519", "src/id_ed25519", "src/API_KEY.txt",
             "src/client.pem", "src/login.cookies", "src/user.session", "src/credentials.csv",
             "src/node_modules/a.js", "src/venv/a.py", "runtime/a", "artifacts/a",
             "sessions/a", "logs/a", "postman/a", "src/passwords.txt", "src/access.token"]
    for name in paths:
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("SYNTHETIC-SECRET")
    (root / "ordinary.txt").write_text("synthetic configured key file")
    (root / "history-custom").mkdir()
    (root / "history-custom" / "data").write_text("synthetic log")
    cfg = replace(cfg, model=ModelConfig(key_file=str(root / "ordinary.txt")),
                  session=SessionConfig(str(root / "history-custom")))
    result = preview(cfg)
    assert result.files == () and result.excluded_count > 0
    assert "SYNTHETIC-SECRET" not in repr(result)
    assert "ordinary.txt" not in repr(result)


@pytest.mark.parametrize("kind", ["outside", "inside", "dangling", "directory", "hardlink", "fifo"])
def test_links_and_special_files_fail_closed(tmp_path, kind):
    cfg = config(tmp_path)
    root = Path(cfg.workspace.root)
    target = tmp_path / "outside.txt"
    target.write_text("fixture")
    if kind == "inside":
        target = root / "inside.txt"
        target.write_text("fixture")
    if kind == "directory":
        target = tmp_path / "outside-dir"
        target.mkdir()
    if kind == "dangling":
        target = tmp_path / "missing"
    if kind == "hardlink":
        os.link(target, root / "linked")
    elif kind == "fifo":
        os.mkfifo(root / "pipe")
    else:
        (root / "linked").symlink_to(target)
    with pytest.raises(PreviewError):
        preview(cfg)


@pytest.mark.parametrize("name", ["-option", "a;id", "$(id)", "a\nb", "a\0b", "a:b", "a*b", "a\\b"])
def test_unsafe_names(tmp_path, name):
    cfg = config(tmp_path)
    if "\0" in name:
        cfg = replace(cfg, workspace=WorkspaceConfig(str(tmp_path) + name))
    else:
        (Path(cfg.workspace.root) / name).write_text("fixture")
    with pytest.raises(PreviewError):
        preview(cfg)


def test_boundaries_owner_and_staging(tmp_path):
    cfg = config(tmp_path)
    root = Path(cfg.workspace.root)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    for path in ("/", str(root / ".." / root.name), str(alias), str(tmp_path / "missing"), str(root / "file")):
        with pytest.raises(PreviewError):
            preview(replace(cfg, workspace=WorkspaceConfig(path)))
    for staging in ("../escape", "-evil", "a/b", "a;id", "", "x\n"):
        with pytest.raises(PreviewError):
            preview(cfg, staging_id=staging)
    with pytest.raises(PreviewError):
        preview(cfg, owner_id="other-owner")
    with pytest.raises(PreviewError):
        preview(replace(cfg, server=None))
    with pytest.raises(PreviewError):
        preview(replace(cfg, session=SessionConfig(str(root))))


def test_no_io_contents_network_subprocess_or_key_resolution(tmp_path, monkeypatch):
    cfg = config(tmp_path, model=ModelConfig(key_file="/nonexistent/test-fixture-key"))
    (Path(cfg.workspace.root) / "code.txt").write_text("fixture")
    def forbidden(*args, **kwargs):
        raise AssertionError("offline preview attempted external effect or content read")
    for obj, names in ((socket, ("getaddrinfo", "gethostbyname", "socket", "create_connection")),
                       (subprocess, ("run", "Popen", "call", "check_output")),
                       (os, ("system", "popen")), (Path, ("open", "read_text", "read_bytes")),
                       (builtins, ("open",))):
        for name in names:
            monkeypatch.setattr(obj, name, forbidden)
    assert preview(cfg).files == ("code.txt",)


def test_cli_profile_never_falls_back_to_local_model(tmp_path, monkeypatch, capsys):
    from sqwidix import cli
    monkeypatch.setattr(cli, "load", lambda path: config(tmp_path))
    monkeypatch.setattr(cli, "HttpModel", lambda *a: pytest.fail("model must not be constructed"))
    assert cli.main(["run", "--task", "fixture"]) == 2
    assert "no local fallback" in capsys.readouterr().err
