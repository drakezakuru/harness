"""Лаунчер `deploy/roy`: режим «мышления» уходит в `opencode run --variant`.

Проверка без запуска opencode: подменяем его заглушкой, которая печатает свои аргументы.
Так видно ровно то, что реально получит opencode, — включая значение по умолчанию и отказ
на неизвестный режим.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

ROY_SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "roy"
REGISTRY = {
    "version": 1,
    "default": "zb/sonnet-5.5",
    "providers": {
        "zb": {"npm": "@ai-sdk/openai-compatible", "name": "zbrain", "baseURL": "http://127.0.0.1:12057/v1",
               "apiKey": "zbrain2api", "models": {"sonnet-5.5": {"name": "claude-sonnet-5.5", "id": "openrouter/anthropic/claude-sonnet-5.5"}}},
        "ds": {"npm": "@ai-sdk/openai-compatible", "name": "dashscope", "baseURL": "http://127.0.0.1:12044/v1",
               "apiKey": "dashscope", "models": {"kimi-k3": {"name": "kimi-k3", "price": [0.6, 2.5]}}},
    },
}


def _stub_opencode(directory: Path) -> Path:
    """Заглушка opencode: пишет argv в файл и завершается успешно."""
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / "opencode"
    stub.write_text(
        '#!/bin/bash\nprintf "%s\\n" "$@" > "$OPENCODE_ARGV_FILE"\n',
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    scratch = directory / "swarm-scratch-stub"
    scratch.write_text(
        '#!/bin/bash\nset -eu\n'
        'if [ "$1" = copy-base ]; then cp -a "$3" "$5"; exit; fi\n'
        'if [ "$1" = terminate ]; then exit; fi\nreceipt=""\n'
        'while [ "$1" != -- ]; do\n'
        '  if [ "$1" = --pid-file ]; then receipt="$2"; shift; fi\n'
        '  shift\ndone\nshift\n'
        'printf "%s\\n" "$$" > "$receipt"\nexec "$@"\n',
        encoding="utf-8",
    )
    scratch.chmod(scratch.stat().st_mode | stat.S_IEXEC)
    return stub


@pytest.fixture
def launch_env(tmp_path: Path) -> dict[str, str]:
    """Минимальное окружение запуска: своя база, свой префикс папок, свой PATH."""
    base = tmp_path / "base"
    base.mkdir()
    (base / "README.md").write_text("база", encoding="utf-8")
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("задание", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    _stub_opencode(bin_dir)
    registry = tmp_path / "models.json"
    registry.write_text(json.dumps(REGISTRY), encoding="utf-8")
    return {
        "ROY_MODELS_FILE": str(registry),
        "ROY_SCRATCH_BIN": str(bin_dir / "swarm-scratch-stub"),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path / "home"),
        "ROY_BASE": str(base),
        "ROY_DIRPREFIX": str(tmp_path / "roy-"),
        "ROY_PREAMBLE": str(tmp_path / "нет-preamble.txt"),
        "ROY_SOCKET": str(tmp_path / "нет-сокета.sock"),
        "ROY_PID_FILE": str(tmp_path / "pid"),
        "OPENCODE_ARGV_FILE": str(tmp_path / "argv.txt"),
        "ROY_BEAT_SEC": "30",
    }


def _launch(env: dict[str, str], prompt: Path, extra: dict[str, str] | None = None) -> list[str]:
    merged = {**env, **(extra or {})}
    completed = subprocess.run(
        ["bash", str(ROY_SCRIPT), "launch", "roy-variant", str(prompt)],
        env=merged,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    argv_file = Path(merged["OPENCODE_ARGV_FILE"])
    for _ in range(100):  # opencode в фоне: даём заглушке записать аргументы
        if argv_file.exists() and argv_file.read_text(encoding="utf-8").strip():
            break
        subprocess.run(["sleep", "0.05"], check=False)
    return argv_file.read_text(encoding="utf-8").splitlines()


def _variant_of(argv: list[str]) -> str:
    assert "--variant" in argv, argv
    return argv[argv.index("--variant") + 1]


def test_variant_defaults_to_high(launch_env, tmp_path):
    argv = _launch(launch_env, tmp_path / "prompt.txt")
    assert _variant_of(argv) == "high"
    assert "--model" in argv and argv[argv.index("--model") + 1]


@pytest.mark.parametrize("effort", ["minimal", "medium", "max"])
def test_variant_comes_from_environment(launch_env, tmp_path, effort):
    argv = _launch(launch_env, tmp_path / "prompt.txt", {"ROY_REASONING_EFFORT": effort})
    assert _variant_of(argv) == effort


def test_unknown_variant_fails_before_launch(launch_env, tmp_path):
    """Опечатка не должна молча включать дефолт провайдера — падаем сразу."""
    completed = subprocess.run(
        ["bash", str(ROY_SCRIPT), "launch", "roy-variant", str(tmp_path / "prompt.txt")],
        env={**launch_env, "ROY_REASONING_EFFORT": "турбо"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 2
    assert "ROY_REASONING_EFFORT" in completed.stderr
    assert not Path(launch_env["OPENCODE_ARGV_FILE"]).exists()
