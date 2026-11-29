"""Единый реестр моделей роя (`deploy/roy-models`): смена модели одной командой, без правки трёх мест.

Проверяется на реальных скриптах `roy`, `roy-models`, `roy-watch` и коде воркера/учёта:
одна запись `default` в реестре определяет модель лаунчера, воркера и сторожа, а цены
из реестра попадают в расчёт расхода.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

from swarmdeck.services import roy_budget, roy_worker

DEPLOY = Path(__file__).resolve().parents[3] / "deploy"
MODELS = DEPLOY / "roy-models"
ROY = DEPLOY / "roy"


def provider(base: str, models: dict) -> dict:
    return {"npm": "@ai-sdk/openai-compatible", "name": "p", "baseURL": base, "apiKey": "k", "models": models}


@pytest.fixture
def registry(tmp_path: Path) -> Path:
    path = tmp_path / "models.json"
    path.write_text(json.dumps({
        "version": 1,
        "default": "zb/sonnet-5.5",
        "providers": {
            "zb": provider("http://127.0.0.1:12057/v1", {
                "sonnet-5.5": {"name": "claude-sonnet-5.5", "id": "openrouter/anthropic/claude-sonnet-5.5", "price": [2, 10]},
                "gpt-6.1-sol": {"name": "gpt-6.1-sol"},
            }),
            "ds": provider("http://127.0.0.1:12044/v1", {"kimi-k3": {"name": "kimi-k3", "price": [0.6, 2.5]}}),
        },
    }), encoding="utf-8")
    path.chmod(0o640)
    return path


def run(registry: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run([sys.executable, str(MODELS), *args], env={**os.environ, "ROY_MODELS_FILE": str(registry)},
                          capture_output=True, text=True, timeout=30)
    if check:
        assert done.returncode == 0, done.stderr
    return done


def test_use_changes_the_default_and_keeps_a_backup_and_permissions(registry):
    assert run(registry, "default").stdout.strip() == "zb/sonnet-5.5"
    out = run(registry, "use", "ds/kimi-k3").stdout
    assert "zb/sonnet-5.5 -> ds/kimi-k3" in out
    assert run(registry, "default").stdout.strip() == "ds/kimi-k3"
    assert stat.S_IMODE(registry.stat().st_mode) == 0o640
    backups = list(registry.parent.glob("models.json.bak-*"))
    assert len(backups) == 1 and json.loads(backups[0].read_text())["default"] == "zb/sonnet-5.5"


def test_use_refuses_an_unknown_model_and_lists_the_available_ones(registry):
    done = run(registry, "use", "zb/no-such", check=False)
    assert done.returncode == 1 and "zb/sonnet-5.5" in done.stderr and "ds/kimi-k3" in done.stderr
    assert run(registry, "default").stdout.strip() == "zb/sonnet-5.5"


def test_a_malformed_registry_is_never_written(registry):
    data = json.loads(registry.read_text())
    data["providers"]["zb"]["models"]["sonnet-5.5"]["price"] = [-1, 10]
    registry.write_text(json.dumps(data))
    done = run(registry, "validate", check=False)
    assert done.returncode == 1 and "price" in done.stderr
    registry.write_text("{не json")
    assert run(registry, "default", check=False).returncode == 1


def test_add_price_and_remove_a_model_and_a_provider(registry):
    run(registry, "add", "zb", "opus-5", "--id", "openrouter/anthropic/claude-opus-5", "--price", "15", "75")
    run(registry, "add", "--new-provider", "hm", "beam", "--base-url", "http://127.0.0.1:12051/v1")
    data = json.loads(registry.read_text())
    assert data["providers"]["zb"]["models"]["opus-5"] == {"name": "claude-opus-5", "id": "openrouter/anthropic/claude-opus-5", "price": [15.0, 75.0]}
    assert data["providers"]["hm"]["baseURL"] == "http://127.0.0.1:12051/v1"
    run(registry, "price", "hm/beam", "0.1", "0.4")
    assert json.loads(registry.read_text())["providers"]["hm"]["models"]["beam"]["price"] == [0.1, 0.4]
    assert run(registry, "rm", "zb/sonnet-5.5", check=False).returncode == 1  # нельзя удалить выбранную
    run(registry, "rm", "hm/beam")
    assert "hm" not in json.loads(registry.read_text())["providers"]
    assert "без цены" in run(registry, "list").stdout


def test_config_is_a_ready_opencode_config_with_upstream_ids(registry):
    config = json.loads(run(registry, "config").stdout)
    assert config["snapshot"] is False and "**/node_modules/**" in config["watcher"]["ignore"]
    assert config["skills"] == {"paths": ["/srv/work/skills/graphify"]}
    zb = config["provider"]["zb"]
    assert zb["options"] == {"baseURL": "http://127.0.0.1:12057/v1", "apiKey": "k"}
    assert zb["models"]["sonnet-5.5"] == {"name": "claude-sonnet-5.5", "id": "openrouter/anthropic/claude-sonnet-5.5"}
    assert "price" not in json.dumps(config)


def stub_launch(tmp_path: Path, registry: Path, *extra: str) -> subprocess.CompletedProcess:
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    (base / "f").write_text("x")
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("задание")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    opencode = bin_dir / "opencode"
    opencode.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$OPENCODE_ARGV_FILE"\n')
    opencode.chmod(0o755)
    scratch = bin_dir / "swarm-scratch-stub"
    scratch.write_text(
        '#!/bin/bash\nset -eu\n'
        'if [ "$1" = copy-base ]; then cp -a "$3" "$5"; exit; fi\n'
        'if [ "$1" = terminate ]; then exit; fi\nreceipt=""\n'
        'while [ "$1" != -- ]; do\n'
        '  if [ "$1" = --pid-file ]; then receipt="$2"; shift; fi\n'
        '  shift\ndone\nshift\n'
        'printf "%s\\n" "$$" > "$receipt"\nexec "$@"\n'
    )
    scratch.chmod(0o755)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path / "h"), "ROY_BASE": str(base),
           "ROY_DIRPREFIX": str(tmp_path / "roy-"), "ROY_PREAMBLE": str(tmp_path / "-"), "ROY_SOCKET": str(tmp_path / "-.sock"),
           "ROY_PID_FILE": str(tmp_path / "pid"), "OPENCODE_ARGV_FILE": str(tmp_path / "argv"), "ROY_BEAT_SEC": "30",
           "ROY_MODELS_FILE": str(registry), "ROY_MODELS_BIN": str(MODELS), "ROY_SCRATCH_BIN": str(scratch)}
    return subprocess.run(["bash", str(ROY), "launch", "agent", str(prompt), *extra], env=env, capture_output=True, text=True, timeout=30)


def launched_model(tmp_path: Path) -> str:
    argv_file = tmp_path / "argv"
    for _ in range(100):
        if argv_file.exists() and argv_file.read_text().strip():
            break
        time.sleep(0.05)
    argv = argv_file.read_text().splitlines()
    return argv[argv.index("--model") + 1]


def test_launcher_uses_the_registry_default_and_follows_a_switch_without_edits(tmp_path, registry):
    assert stub_launch(tmp_path, registry).returncode == 0
    assert launched_model(tmp_path) == "zb/sonnet-5.5"
    run(registry, "use", "ds/kimi-k3")
    (tmp_path / "argv").unlink()
    done = stub_launch(tmp_path, registry)
    assert done.returncode == 0, done.stderr
    assert launched_model(tmp_path) == "ds/kimi-k3"
    written = json.loads((tmp_path / "roy-agent" / "opencode.json").read_text())
    assert set(written["provider"]) == {"zb", "ds"}
    assert written["skills"] == {"paths": ["/srv/work/skills/graphify"]}


def test_launcher_rejects_a_model_missing_from_the_registry_before_starting(tmp_path, registry):
    done = stub_launch(tmp_path, registry, "zb/typo")
    assert done.returncode == 2 and "zb/sonnet-5.5" in done.stderr
    assert not (tmp_path / "argv").exists()


def test_worker_takes_the_registry_default_unless_the_environment_overrides_it(tmp_path, registry):
    env = {"ROY_MODELS_FILE": str(registry)}
    assert roy_worker.registry_default_model(env) == "zb/sonnet-5.5"
    run(registry, "use", "ds/kimi-k3")
    assert roy_worker.registry_default_model(env) == "ds/kimi-k3"
    assert roy_worker.registry_default_model({"ROY_MODELS_FILE": str(tmp_path / "нет.json")}) is None
    base = dict(SWARMDECK_ROY_API_BASE="http://127.0.0.1:8000", SWARMDECK_ROY_NODE_NAME="chi1", SWARMDECK_ROY_ZONES="swarmdeck")
    assert roy_worker.WorkerConfig.from_env(base, require_token=False).model_default == ""
    assert roy_worker.WorkerConfig.from_env({**base, "SWARMDECK_ROY_MODEL": "ds/kimi-k3"}, require_token=False).model_default == "ds/kimi-k3"


def test_prices_come_from_the_registry_under_every_name_the_ledger_may_see(registry, tmp_path):
    prices = roy_budget.load_registry_prices(registry)
    expected = roy_budget.ModelPrice(Decimal("2"), Decimal("10"))
    for name in ("sonnet-5.5", "zb/sonnet-5.5", "openrouter/anthropic/claude-sonnet-5.5", "anthropic/claude-sonnet-5.5"):
        assert roy_budget.resolve_price(name, prices) == expected, name
    assert roy_budget.resolve_price("zb/gpt-6.1-sol", prices) is None  # цены нет — не ноль
    assert roy_budget.load_registry_prices(tmp_path / "нет.json") == {}


def test_the_prices_file_still_overrides_the_registry(registry, tmp_path, monkeypatch):
    override = tmp_path / "prices.json"
    override.write_text(json.dumps({"sonnet-5.5": {"input": 3, "output": 15}}))
    monkeypatch.setenv("ROY_MODELS_FILE", str(registry))
    monkeypatch.setenv("SWARMDECK_ROY_PRICES_FILE", str(override))
    prices = roy_budget.load_price_overrides()
    assert prices["sonnet-5.5"] == roy_budget.ModelPrice(Decimal("3"), Decimal("15"))
    assert prices["kimi-k3"] == roy_budget.ModelPrice(Decimal("0.6"), Decimal("2.5"))
