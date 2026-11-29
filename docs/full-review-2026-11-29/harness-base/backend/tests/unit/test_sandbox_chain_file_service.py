import pytest

from swarmdeck.services.sandbox_chain_settings import read_chain, write_chain
from swarmdeck.wire.errors import SwarmError


def test_write_chain_atomically_saves_validated_config_and_backup(tmp_path):
    target = tmp_path / "sandbox-chain.json"
    original = b'{"omp":{"argv":["omp"]}}\n'
    target.write_bytes(original)
    replacement = {"opencode": {"argv": ["opencode", "run", "{prompt}"], "timeout_s": 90}}

    assert write_chain(target, replacement) == replacement
    assert read_chain(target) == replacement
    assert (tmp_path / "sandbox-chain.json.bak").read_bytes() == original


def test_write_chain_rejects_unknown_cli_and_read_only_target(tmp_path):
    target = tmp_path / "sandbox-chain.json"
    target.write_text('{"pi":{"argv":["pi"]}}', encoding="utf-8")
    with pytest.raises(SwarmError):
        write_chain(target, {"unknown": {"argv": ["x"]}})

    target.chmod(0o444)
    with pytest.raises(SwarmError, match="недоступны для записи"):
        write_chain(target, {"pi": {"argv": ["pi", "--prompt", "{prompt}"]}})
    assert target.read_text(encoding="utf-8") == '{"pi":{"argv":["pi"]}}'


def test_read_chain_rejects_invalid_json(tmp_path):
    target = tmp_path / "sandbox-chain.json"
    target.write_text("[]", encoding="utf-8")
    with pytest.raises(SwarmError):
        read_chain(target)


def test_configured_path_requires_the_environment_variable(monkeypatch):
    from swarmdeck.services.sandbox_chain_settings import configured_path

    monkeypatch.delenv("SWARMDECK_SANDBOX_CHAIN_FILE", raising=False)
    with pytest.raises(SwarmError, match="не задан"):
        configured_path()
    monkeypatch.setenv("SWARMDECK_SANDBOX_CHAIN_FILE", "  /etc/chain.json ")
    assert str(configured_path()) == "/etc/chain.json"


def test_read_chain_reports_missing_file_and_broken_json(tmp_path):
    with pytest.raises(SwarmError, match="недоступен"):
        read_chain(tmp_path / "absent.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{не json", encoding="utf-8")
    with pytest.raises(SwarmError, match="некорректный JSON"):
        read_chain(broken)


def test_write_chain_keeps_the_file_mode_and_leaves_no_temp_files(tmp_path):
    target = tmp_path / "chain.json"
    target.write_text('{"pi":{"argv":["pi"]}}', encoding="utf-8")
    target.chmod(0o640)
    write_chain(target, {"pi": {"argv": ["pi", "{prompt}"]}})
    assert target.stat().st_mode & 0o777 == 0o640
    assert (tmp_path / "chain.json.bak").stat().st_mode & 0o777 == 0o640
    assert sorted(p.name for p in tmp_path.iterdir()) == ["chain.json", "chain.json.bak"]


def test_write_chain_refuses_a_missing_target_and_a_symlink(tmp_path):
    with pytest.raises(SwarmError, match="недоступны для записи|Не удалось"):
        write_chain(tmp_path / "absent.json", {"pi": {"argv": ["pi"]}})
    real = tmp_path / "real.json"
    real.write_text('{"pi":{"argv":["pi"]}}', encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(SwarmError, match="недоступны для записи"):
        write_chain(link, {"pi": {"argv": ["pi", "{prompt}"]}})
    assert real.read_text(encoding="utf-8") == '{"pi":{"argv":["pi"]}}'


def test_write_chain_cleans_up_and_reports_when_the_replace_fails(tmp_path, monkeypatch):
    import os

    target = tmp_path / "chain.json"
    target.write_text('{"pi":{"argv":["pi"]}}', encoding="utf-8")

    def broken(*_args):
        raise OSError("диск")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(SwarmError, match="Не удалось безопасно обновить"):
        write_chain(target, {"pi": {"argv": ["pi", "{prompt}"]}})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["chain.json"]
    assert target.read_text(encoding="utf-8") == '{"pi":{"argv":["pi"]}}'
