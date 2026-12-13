"""Sqwidix's public Python names preserve legacy runtime state."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqwidix import cli, rust_profile, skills_marketplace
from sqwidix.client_session import read_password
from sqwidix.config import Config, ConfigError
from sqwidix.safety import redact


@pytest.mark.parametrize("first", ["sqwidix", "harness"])
def test_namespace_alias_shares_identity_and_state_in_both_import_orders(first, tmp_path):
    source = Path(__file__).resolve().parents[1] / "src"
    result = subprocess.run(
        [sys.executable, "-S", "-B", "-Wdefault", "-c", """
import importlib
import sys

first = sys.argv[1]
second = 'sqwidix' if first == 'harness' else 'harness'
primary = importlib.import_module(first)
assert 'harness.cli' not in sys.modules
assert primary is importlib.import_module(second)
assert sys.modules['sqwidix'].__path__ is sys.modules['harness'].__path__
for suffix in ('.config', '.distributed', '.distributed.errors', '.tui.chat_repl'):
    original = importlib.import_module(first + suffix)
    original.state_probe = object()
    alternate = importlib.import_module(second + suffix)
    assert alternate is original
    assert alternate.state_probe is original.state_probe
    assert alternate.__spec__.name == 'harness' + suffix
    assert sys.modules[first + suffix] is sys.modules[second + suffix]

from sqwidix.config import Config as LegacyConfig
from sqwidix.config import Config
import sqwidix.tui.chat_repl as legacy_chat
import sqwidix.tui.chat_repl as chat
assert Config is LegacyConfig and chat is legacy_chat
""", first], cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(source)},
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
    if first == "harness":
        assert "The 'harness' import is deprecated; use 'sqwidix' instead" in result.stderr
    else:
        assert not result.stderr


def test_cli_help_is_identical_and_legacy_name_warns(monkeypatch, capsys):
    outputs = []
    for command in ("sqwidix", "harness"):
        monkeypatch.setattr(sys, "argv", [command, "--help"])
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with pytest.raises(SystemExit) as exc:
                cli.main()
        assert exc.value.code == 0
        outputs.append(capsys.readouterr().out)
        observed = [str(item.message) for item in caught if item.category is DeprecationWarning]
        if command == "harness":
            assert observed == ["The 'harness' command is deprecated; use 'sqwidix' instead"]
        else:
            assert observed == []
    assert outputs[0] == outputs[1]
    assert outputs[0].startswith("usage: sqwidix")


def test_owner_environment_precedence_and_deprecation():
    new_name, old_name = (f"{prefix}_OWNER_PASSWORD" for prefix in ("SQWIDIX", "HARNESS"))
    current, legacy = ("".join(parts) for parts in (("from", "-new"), ("from", "-old")))
    cfg = Config()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert read_password(cfg, {new_name: current, old_name: legacy}) == current
        with pytest.raises(ConfigError, match=new_name):
            read_password(cfg, {new_name: "", old_name: legacy})
    assert not caught
    with pytest.warns(DeprecationWarning, match=f"{old_name}.*{new_name}"):
        assert read_password(cfg, {old_name: legacy}) == legacy


def test_redaction_understands_both_owner_environment_names():
    for prefix in ("SQWIDIX", "HARNESS"):
        sample = f"{prefix.lower()}-marker"
        message = "=".join((f"{prefix}_OWNER_PASSWORD", sample))
        assert redact(message) == "[секрет вырезан]"


def test_ssh_paths_prefer_sqwidix_in_sync_and_self_install(tmp_path, monkeypatch):
    new_hosts, old_hosts = tmp_path / "new-hosts", tmp_path / "old-hosts"
    new_hosts.write_text("first\n", encoding="utf-8")
    old_hosts.write_text("second\n", encoding="utf-8")
    new_key, old_key = str(tmp_path / "new-id"), str(tmp_path / "old-id")
    environ = {
        "HARNESS_SSH_KEY_FILE": old_key, "SQWIDIX_SSH_KEY_FILE": new_key,
        "HARNESS_KNOWN_HOSTS": str(old_hosts), "SQWIDIX_KNOWN_HOSTS": str(new_hosts),
    }
    args = argparse.Namespace()
    key, hosts = cli._resolve_ssh_inputs(args, key_resolver=None, known_hosts_lines=None, environ=environ)
    assert key(None) == new_key and hosts == ["first"]
    from harness_remote import cli_plugins as remote_plugins

    monkeypatch.setattr(remote_plugins, "InstallTarget", lambda **options: options)
    monkeypatch.setattr(remote_plugins, "SelfInstaller", lambda target, **options: options)
    args = argparse.Namespace(host="unused", user="unused", workspace="/unused", fingerprint="unused", port=22)
    env = SimpleNamespace(args=args, runner=None, environ=environ)
    install = remote_plugins._installer_from_env(env)
    assert install["key_file"] == new_key and install["known_hosts_file"] == str(new_hosts)
    args.key_file, args.known_hosts = old_key, str(old_hosts)
    key, hosts = cli._resolve_ssh_inputs(args, key_resolver=None, known_hosts_lines=None, environ=environ)
    assert key(None) == old_key and hosts == ["second"]


def test_registry_and_rust_environment_precedence(tmp_path, monkeypatch):
    for suffix in ("SKILLS_REGISTRY_URL", "BACKEND_ROOT", "RUST_SUPERVISOR_BIN"):
        for prefix in ("SQWIDIX", "HARNESS"):
            monkeypatch.delenv(f"{prefix}_{suffix}", raising=False)
    monkeypatch.setenv("HARNESS_SKILLS_REGISTRY_URL", "https://old.invalid")
    with pytest.warns(DeprecationWarning, match="HARNESS_SKILLS_REGISTRY_URL"):
        assert skills_marketplace.default_registry_url() == "https://old.invalid"
    monkeypatch.setenv("SQWIDIX_SKILLS_REGISTRY_URL", "https://new.invalid")
    assert skills_marketplace.default_registry_url() == "https://new.invalid"
    monkeypatch.setenv("SQWIDIX_SKILLS_REGISTRY_URL", "")
    assert skills_marketplace.default_registry_url() == skills_marketplace.DEFAULT_REGISTRY_URL
    monkeypatch.setenv("HARNESS_BACKEND_ROOT", str(tmp_path / "old"))
    monkeypatch.setenv("SQWIDIX_BACKEND_ROOT", str(tmp_path / "new"))
    assert rust_profile.backend_root() == tmp_path / "new"

    current, legacy = tmp_path / "current-bin", tmp_path / "legacy-bin"
    current.touch()
    legacy.touch()
    monkeypatch.setenv("H_RUST_SUPERVISOR_BIN", str(legacy))
    assert rust_profile.rust_binary_path() == legacy
    monkeypatch.setenv("HARNESS_RUST_SUPERVISOR_BIN", str(current))
    with pytest.warns(DeprecationWarning, match="HARNESS_RUST_SUPERVISOR_BIN"):
        assert rust_profile.rust_binary_path() == current
    monkeypatch.setenv("SQWIDIX_RUST_SUPERVISOR_BIN", str(legacy))
    assert rust_profile.rust_binary_path() == legacy
