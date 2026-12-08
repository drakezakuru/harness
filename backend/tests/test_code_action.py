"""Code-as-action: разбор действия, исполнение с лимитами и интеграция в цикл/порт."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from swarmdeck.agents.actions import ActionError, Code, RepoMapView, parse_action
from swarmdeck.agents.loop import Action, _execute, _State
from swarmdeck.agents.repo_map import RepoMapCache
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.runtime.code_action import CodeLimits, execute_code


def test_code_and_repo_map_actions_are_parsed_with_bounded_fields():
    code = parse_action('{"action":"code","code":"print(1)","execution_timeout":1.5,"memory_mb":256}')
    assert isinstance(code, Code) and code.code == "print(1)"
    assert code.execution_timeout == 1.5 and code.memory_mb == 256
    mapped = parse_action('{"action":"repo_map","query":"Target","max_chars":2048}')
    assert isinstance(mapped, RepoMapView) and mapped.query == "Target" and mapped.max_chars == 2048
    with pytest.raises(ActionError):
        parse_action('{"action":"code","code":"x","memory_mb":99999}')
    with pytest.raises(ActionError):
        parse_action('{"action":"repo_map","max_chars":3}')


def test_new_actions_respect_capabilities_and_prompt():
    from swarmdeck.agents.loop import _allowed, _tools_note

    code = parse_action('{"action":"code","code":"print(1)"}')
    mapped = parse_action('{"action":"repo_map"}')
    assert _allowed(code, {"files.write"}) is True and _allowed(code, set()) is False
    assert _allowed(mapped, {"files.read"}) is True and _allowed(mapped, set()) is False
    note = _tools_note(["files.read", "files.write", "shell.exec"])
    assert '"action":"code"' in note and '"action":"repo_map"' in note


def test_execute_code_really_writes_file_and_returns_observation(tmp_path: Path):
    result = execute_code(
        "from pathlib import Path\nPath('made.txt').write_text('done', encoding='utf-8')\nprint('hello')",
        root=tmp_path,
    )
    assert result.exit_code == 0 and result.stdout.strip() == "hello"
    assert (tmp_path / "made.txt").read_text(encoding="utf-8") == "done"
    report = result.to_dict()
    assert report["status"] == "ok" and report["network_disabled"] == report["network_namespace"]
    assert report["limits"]["memory_mb"] == CodeLimits().memory_mb
    assert "stdout" in json.loads(result.observation())


def test_execute_code_denies_network(tmp_path: Path):
    result = execute_code("import socket; socket.socket()", root=tmp_path, use_namespace=False)
    assert result.exit_code != 0 and "network disabled" in result.stderr
    assert result.network_disabled is False and result.network_namespace is False


def test_unshare_denial_precedes_single_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from swarmdeck.runtime import code_action

    probes = []

    def failed_probe(argv, **kwargs):
        probes.append(argv)
        assert kwargs["stderr"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(code_action.shutil, "which", lambda command, *, path: "/usr/bin/unshare")
    monkeypatch.setattr(code_action.subprocess, "run", failed_probe)
    result = execute_code(
        "with open('history.txt', 'a') as f: f.write('once')", root=tmp_path,
    )

    assert probes == [["/usr/bin/unshare", "--net", "--", "true"]]
    assert result.exit_code == 0
    assert result.network_disabled is False
    assert (tmp_path / "history.txt").read_text() == "once"


def test_execute_code_enforces_timeout(tmp_path: Path):
    result = execute_code("import time; time.sleep(10)", root=tmp_path, limits=CodeLimits(timeout_sec=0.4))
    assert result.timed_out is True and result.exit_code == 124
    assert "timeout" in " ".join(result.limitations)


def test_execute_code_enforces_memory_limit(tmp_path: Path):
    result = execute_code(
        "data = b'x' * (200 * 1024 * 1024); print(len(data))",
        root=tmp_path,
        limits=CodeLimits(memory_mb=128),
    )
    assert result.exit_code != 0 and result.memory_limited is True and "MemoryError" in result.stderr


def test_execute_code_rejects_oversized_payload(tmp_path: Path):
    with pytest.raises(ValueError):
        execute_code("x = 1\n" * 10_000, root=tmp_path)


async def test_service_port_code_and_repo_map_use_workspace(tmp_path: Path):
    (tmp_path / "mod.py").write_text("class Example:\n    pass\n", encoding="utf-8")
    port = object.__new__(ServicePort)
    port._repo_maps = RepoMapCache()
    observation = await port.code("print('from-code')", root=str(tmp_path))
    assert "from-code" in observation.text
    mapped = await port.repo_map("Example", "", 4000, root=str(tmp_path))
    assert "mod.py" in mapped.text and "Example" in mapped.text


async def test_loop_dispatches_code_and_repo_map_as_observations(tmp_path: Path):
    (tmp_path / "mod.py").write_text("class Needle:\n    pass\n", encoding="utf-8")
    port = object.__new__(ServicePort)
    port._repo_maps = RepoMapCache()
    state = _State(messages=[])
    for raw in (
        '{"action":"code","code":"print(7)"}',
        '{"action":"repo_map","query":"Needle"}',
    ):
        action: Action = parse_action(raw)
        assert await _execute(action, state, port) is None
        message = state.messages[-1]
        assert message["role"] == "user"
        assert message["content"].startswith("РЕЗУЛЬТАТ ")
    assert "7" in state.messages[-2]["content"]
    assert "Needle" in state.messages[-1]["content"]


def test_code_action_runs_in_working_directory(tmp_path: Path):
    result = execute_code("import os; print(os.getcwd())", root=tmp_path)
    assert result.stdout.strip() == str(tmp_path)
