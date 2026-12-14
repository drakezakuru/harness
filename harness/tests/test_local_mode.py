"""Local-first mode: standalone profile, idempotency, cloud-key guard, offline CLI run."""

from __future__ import annotations

import json
from dataclasses import replace as dc_replace
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, FakeWeb, act, make_deps

from sqwidix.cli import main
from sqwidix.config import load
from sqwidix.local_mode import (
    MODE_LOCAL,
    LocalModeError,
    init_local,
    local_config_text,
    local_doctor,
    mode_of,
)
from sqwidix.profile import ServerProfile


def _init(tmp_path: Path, **overrides: object) -> Path:
    values = {
        "config_path": tmp_path / "harness-local.toml",
        "workspace": str(tmp_path / "work"),
        "sessions": str(tmp_path / "sessions"),
    }
    values.update(overrides)
    return Path(init_local(**values).config_path)


def test_local_config_has_no_server_owner_or_key_sections():
    text = local_config_text(workspace="/w", sessions="/s")
    assert "[server]" not in text and "[owner]" not in text
    assert "key_file" not in text and "api_key" not in text and "password" not in text
    assert "[workspace]" in text and "[model]" in text and "[jev]" in text


def test_init_local_creates_standalone_profile_and_dirs(tmp_path: Path):
    config = _init(tmp_path)
    assert config.is_file()
    assert (tmp_path / "work").is_dir() and (tmp_path / "sessions").is_dir()
    cfg = load(config)
    assert cfg.server is None and cfg.owner is None
    assert cfg.model.base_url == "http://127.0.0.1:12040/v1"
    assert cfg.jev.url == "http://127.0.0.1:12043"
    assert mode_of(cfg) == MODE_LOCAL
    assert "server/owner не настроены" in local_doctor(cfg, cloud_env={}).format()


def test_init_local_is_idempotent(tmp_path: Path):
    first = _init(tmp_path)
    before = first.read_bytes()
    res = init_local(config_path=first, workspace=str(tmp_path / "work"), sessions=str(tmp_path / "sessions"))
    assert res.status == "unchanged"
    assert first.read_bytes() == before


def test_init_local_conflict_then_force(tmp_path: Path):
    config = tmp_path / "profile.toml"
    config.write_text("config = 'user edits'\n", encoding="utf-8")
    res = init_local(config_path=config, workspace=str(tmp_path / "w"), sessions=str(tmp_path / "s"))
    assert res.status == "conflict"
    assert config.read_text(encoding="utf-8") == "config = 'user edits'\n"
    res = init_local(config_path=config, workspace=str(tmp_path / "w"), sessions=str(tmp_path / "s"), force=True)
    assert res.status == "replaced"
    assert "[workspace]" in config.read_text(encoding="utf-8")


def test_init_local_refuses_cloud_credentials(tmp_path: Path):
    with pytest.raises(LocalModeError, match="cloud credential"):
        init_local(config_path=tmp_path / "bad.toml", workspace="/w", sessions="/s",
                   model="sk-proj-abcdefghijklmnopqrstuvwx")


def test_local_doctor_fails_for_server_mode_and_cloud_env(tmp_path: Path):
    config = _init(tmp_path)
    cfg = load(config)
    server = ServerProfile(owner_id="o", server_id="s", host="127.0.0.1", user="root",
                           workspace="/srv/project", fingerprint="SHA256:" + "A" * 43, key_ref="k")
    report = local_doctor(dc_replace(cfg, server=server), cloud_env={})
    assert not report.ok
    by_name = {c.name: c for c in report.checks}
    assert by_name["local.mode"].state == "fail"
    assert by_name["local.no_cloud_keys"].state == "ok"

    report = local_doctor(cfg, cloud_env={"OPENAI_API_KEY": "sk-test"})
    assert report.checks[0].name == "local.no_cloud_keys"
    assert report.checks[0].state == "fail"
    assert not report.ok


def test_local_cli_init_doctor_run_and_mode(tmp_path: Path, capsys, monkeypatch):
    config = tmp_path / "harness-local.toml"
    assert main(["init", "--offline", "--config", str(config), "--workspace", str(tmp_path / "work"),
                 "--sessions", str(tmp_path / "sessions"), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "created" and payload["mode"] == MODE_LOCAL

    deps, _ = make_deps(FakeModel([act("finish", summary="локально готово")]), FakeBridge(), web=FakeWeb())
    from sqwidix import diagnostics, keymap_conflicts

    def probe_endpoints(urls, *, timeout, probe_models):
        assert urls["model"].startswith("http://127.0.0.1:")
        assert timeout == 1.0 and not probe_models
        return {"ok": False, "zero_cost": True,
                "endpoints": {"model": {"ok": False, "detail": "no TCP listener for stub"}}}

    monkeypatch.setattr(diagnostics, "build_doctor_endpoints_section", probe_endpoints)
    monkeypatch.setattr(keymap_conflicts, "diagnose_keymap_conflicts",
                        lambda: {"ok": False, "status": "warn", "summary": "synthetic conflict"})
    assert main(["doctor", "--offline", "--config", str(config), "--json"], deps) == 0
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    # JEV по умолчанию выключен (решение владельца 2026-12-11): предупреждение, не ошибка
    assert doc["ok"] and all(v["status"] == "ok" for name, v in doc["checks"].items() if name != "jev")
    assert doc["checks"]["jev"]["status"] == "warn"
    assert doc["keymap_conflicts"]["status"] == "warn"
    assert not doc["endpoints"]["ok"] and doc["endpoints"]["zero_cost"]

    assert main(["run", "--offline", "--mode", "ultra", "сделай локально", "--config", str(config)], deps) == 0
    assert "локально готово" in capsys.readouterr().out
