"""S136-01: минимальный исполнимый профиль — эталон достаточности.

Тест запускает профиль на фейковой модели и доказывает завершение задачи без
sidecar/distributed/desktop/TUI/skills/spawn: одно JSON-действие за ход,
линейная история, бюджеты только steps/seconds (A20).
"""

from __future__ import annotations

import json

import pytest

from _m_imports import HARNESS_ROOT, harness_import_closure, internal_target, is_product, module_level_imports
from conftest import FakeModel, act
from sqwidix.actions import ProtocolError
from sqwidix.minimal import (
    MINIMAL_ACTIONS,
    MinimalAgent,
    MinimalLimits,
    MinimalResult,
    parse_minimal_action,
)


def test_minimal_profile_completes_task_on_fake_model(tmp_path):
    """S136-01: эталон достаточности — задача реально завершается на фейковой модели."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "input.txt").write_text("seed\n", encoding="utf-8")
    model = FakeModel([
        act("read", path="input.txt"),
        act("write", path="out/result.txt", content="done: seed\n"),
        act("finish", summary="файл записан"),
    ])

    result = MinimalAgent(model, workspace, limits=MinimalLimits(steps=10, seconds=60)).run("скопируй вход в результат")

    assert isinstance(result, MinimalResult) and result.status == "finished" and result.exit_code == 0
    assert result.summary == "файл записан" and result.steps == 3
    assert (workspace / "out" / "result.txt").read_text(encoding="utf-8") == "done: seed\n"
    # Линейная история: system, user, assistant, user, assistant, user, assistant (finish без наблюдения).
    assert [message["role"] for message in model.calls[0]] == ["system", "user"]
    assert len(model.calls) == 3
    assert model.calls[1][-2]["role"] == "assistant" and model.calls[1][-1]["role"] == "user"
    assert '"action": "read"' in model.calls[1][-2]["content"]
    assert "seed" in model.calls[1][-1]["content"]


def test_minimal_profile_one_action_per_turn_rejects_two_objects(tmp_path):
    model = FakeModel([
        '{"action":"finish","summary":"a"} {"action":"finish","summary":"b"}',
    ])
    result = MinimalAgent(model, tmp_path).run("закончи")
    assert result.status == "protocol_error" and "одним JSON-объектом" in result.summary


def test_minimal_profile_rejects_actions_outside_the_profile(tmp_path):
    """Spawn/browser/mcp недоступны: профиль не тянет продуктовые плоскости."""
    model = FakeModel([act("spawn", role="coder", goal="x")])
    result = MinimalAgent(model, tmp_path).run("делегируй")
    assert result.status == "protocol_error" and "недоступно" in result.summary
    assert "spawn" not in MINIMAL_ACTIONS


def test_minimal_profile_steps_limit_is_the_only_step_budget(tmp_path):
    model = FakeModel([act("read", path="missing.txt")] * 5)
    result = MinimalAgent(model, tmp_path, limits=MinimalLimits(steps=2, seconds=60)).run("читай")
    assert result.status == "steps_exhausted" and result.steps == 2 and len(model.calls) == 2


def test_minimal_profile_seconds_limit_uses_injected_clock(tmp_path):
    ticks = iter([0.0, 0.0, 10.0] + [10.0] * 10)
    model = FakeModel([act("read", path="missing.txt")] * 5)
    result = MinimalAgent(model, tmp_path, limits=MinimalLimits(steps=100, seconds=5),
                          clock=lambda: next(ticks)).run("читай")
    assert result.status == "seconds_exhausted" and len(model.calls) == 1


def test_minimal_profile_path_escape_is_a_protocol_error(tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    for text in ('{"action":"read","params":{"path":"../secret.txt"}}',
                 '{"action":"write","params":{"path":"/tmp/x","content":"x"}}'):
        result = MinimalAgent(FakeModel([text]), workspace).run("достань")
        assert result.status == "protocol_error" and "путь" in result.summary
    assert not (tmp_path / "x").exists()


def test_minimal_parser_accepts_fence_and_rejects_extra_fields():
    action = parse_minimal_action('```json\n{"action":"finish","params":{"summary":"ok"}}\n```')
    assert action.type == "finish"
    with pytest.raises(ProtocolError):
        parse_minimal_action(json.dumps({"action": "finish", "summary": "x", "params": {}}))


def test_minimal_profile_direct_imports_are_only_core():
    """S136-01/S136-02: минимальный профиль импортирует только ядро, без продуктовых плоскостей."""
    direct = {internal_target(raw) for raw, _ in module_level_imports(HARNESS_ROOT / "minimal.py")}
    direct.discard(None)
    assert direct == {"actions", "atomic_write", "limits"}
    closure = harness_import_closure({"minimal"})
    assert {name for name in closure if is_product(name)} == set()
    for forbidden in ("distributed", "sidecar", "tui", "desktop_resources", "skills", "server_runtime"):
        assert forbidden not in closure
