"""Конфигурация (раздел 10) и CLI: коды выхода 0/1/2."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, RecordingNotifier, act, make_deps
from harness.cli import main
from harness.config import Config, ConfigError, load, parse


def write_cfg(tmp_path: Path, extra: str = "") -> str:
    p = tmp_path / "config.toml"
    p.write_text(f'[workspace]\nroot = "{tmp_path}/work"\n[session]\ndir = "{tmp_path}/sessions"\n{extra}', encoding="utf-8")
    return str(p)


def test_defaults_match_the_contract():
    c = Config()
    assert c.model.model == "deepseek-v4.1-flash-1017" and c.jev.timeout == 8.0 and c.jev.every_n_steps == 15
    assert c.session.checkpoint_every == 10 and c.artifacts.ttl_days == 7 and c.notify is None


def test_contract_example_config_parses(tmp_path):
    text = """
[model]
base_url = "http://127.0.0.1:12040/v1"
model = "deepseek-v4.1-flash-1017"
key_file = "/etc/swarmdeck/secrets/harness.env"
[jev]
url = "http://127.0.0.1:12043"
timeout = 8.0
every_n_steps = 15
[limits]
steps = "off"
minutes = "off"
usd = "off"
hard_usd = "off"
max_children = "off"
max_depth = 3
[workspace]
root = "./work"
[session]
dir = "./sessions"
checkpoint_every = 10
[artifacts]
ttl_days = 7
[notify]
key_file = "/etc/swarmdeck/secrets/harness-notify.env"
"""
    p = tmp_path / "c.toml"; p.write_text(text)
    c = load(p)
    assert c.limits.steps is None and c.limits.max_depth == 3 and c.notify.key_file.endswith("harness-notify.env")


def test_contract_has_no_shell_and_no_threshold_in_config():
    contract = (Path(__file__).resolve().parents[2] / "docs" / "harness" / "КОНТРАКТ-ПОВЕДЕНИЯ.md").read_text(encoding="utf-8")
    table = contract.split("## 3. Действия")[1].split("## 4.")[0]
    assert "| `shell`" not in table
    cfg_block = contract.split("## 10. Конфигурация")[1].split("## 11.")[0]
    assert "shell =" not in cfg_block and "[shell" not in cfg_block
    with pytest.raises(ConfigError):
        parse({"jev": {"threshold": 0.6}})   # порог зашит в код, не настраивается


@pytest.mark.parametrize("data", [{"nope": {}}, {"limits": {"x": 1}}, {"model": {"y": 1}}, {"notify": {}}, {"session": {"checkpoint_every": 0}}])
def test_strict_config(data):
    with pytest.raises(ConfigError):
        parse(data)


def test_exit_codes(tmp_path):
    cfg = write_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="готово")]), FakeBridge())
    assert main(["run", "--mode", "ultra", "--task", "t", "--config", cfg], deps) == 0
    deps, _ = make_deps(FakeModel([act("finish", summary="частично", partial=True)]), FakeBridge())
    assert main(["run", "--mode", "ultra", "--task", "t", "--config", cfg], deps) == 1
    deps, _ = make_deps(FakeModel(["мусор"] * 5), FakeBridge(), RecordingNotifier())
    assert main(["run", "--mode", "ultra", "--task", "t", "--config", cfg], deps) == 1


def test_unavailable_model_exits_2_and_task_not_started(tmp_path, capsys):
    model = FakeModel([], available=False)
    deps, _ = make_deps(model, FakeBridge())
    assert main(["run", "--mode", "ultra", "--task", "t", "--config", write_cfg(tmp_path)], deps) == 2
    assert model.calls == [] and "недоступна" in capsys.readouterr().err
    assert not (tmp_path / "sessions").exists()


def test_bad_config_and_missing_session_exit_2(tmp_path):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    assert main(["run", "--mode", "ultra", "--task", "t", "--config", str(tmp_path / "нет.toml")], deps) == 2
    assert main(["run", "--mode", "ultra", "--task", "t", "--config", write_cfg(tmp_path, "[limits]\nshell = 1\n")], deps) == 2
    assert main(["run", "--mode", "ultra", "--resume", "no-such", "--config", write_cfg(tmp_path)], deps) == 2


def test_resume_via_cli(tmp_path, capsys):
    cfg = write_cfg(tmp_path)
    from harness.model import ModelError
    deps, _ = make_deps(FakeModel([act("wait_children"), ModelError("обрыв")]), FakeBridge(), RecordingNotifier())
    assert main(["run", "--mode", "ultra", "--task", "t", "--config", cfg], deps) == 1
    sid = next((tmp_path / "sessions").iterdir()).name
    deps2, _ = make_deps(FakeModel([act("finish", summary="дошли")]), FakeBridge())
    assert main(["run", "--mode", "ultra", "--resume", sid, "--config", cfg], deps2) == 0
    assert "дошли" in capsys.readouterr().out
    assert main(["run", "--mode", "ultra", "--resume", sid, "--config", cfg], deps2) == 2     # завершена штатно


def test_task_and_resume_are_mutually_exclusive(tmp_path):
    with pytest.raises(SystemExit):
        main(["run", "--task", "t", "--resume", "x"])
    with pytest.raises(SystemExit):
        main(["run"])
