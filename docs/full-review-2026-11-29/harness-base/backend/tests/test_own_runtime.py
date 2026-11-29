"""L8-OWN-HARNESS: свой in-process рантайм — флаг, ACI-инструменты, jev.ask, метрики."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from swarmdeck.agents.loop import Observation, ToolRefused
from swarmdeck.runtime import own_runtime as own
from swarmdeck.runtime.own_runtime import (
    InProcessPort,
    LaunchLog,
    ModelTurn,
    OwnRuntime,
    RuntimeNotAllowed,
)


def _scripted_chat(actions: list[str]) -> tuple[object, dict[str, int]]:
    """Детерминированный ответ модели: валидные JSON-действия по очереди."""
    counter = {"calls": 0}

    async def chat(_messages: list[dict[str, str]]) -> ModelTurn:
        index = counter["calls"]
        counter["calls"] += 1
        return ModelTurn(
            actions[min(index, len(actions) - 1)],
            tokens_in=50,
            tokens_out=25,
            cost_usd=Decimal("0.0001"),
        )

    return chat, counter


def test_resolve_runtime_default_is_opencode():
    assert own.resolve_runtime({}) == "opencode"
    assert own.resolve_runtime({"ROY_RUNTIME": ""}) == "opencode"
    assert own.resolve_runtime({"ROY_RUNTIME": "process"}) == "opencode"
    assert own.DEFAULT_RUNTIME == "opencode"


def test_resolve_runtime_flag_enables_in_process():
    assert own.resolve_runtime({"ROY_RUNTIME": "in-process"}) == "in-process"
    assert own.resolve_runtime({"ROY_RUNTIME": "IN-PROCESS"}) == "in-process"


def test_is_small_task():
    assert own.is_small_task({"light_kind": "docstring"})
    assert own.is_small_task({"prompt": "Исправь докстринг в calc.py"})
    assert own.is_small_task({"goal": "напиши тест для calc"})
    assert not own.is_small_task({"light_kind": "", "prompt": "Сделай.full reseach отчёт"})


def test_bootstrap_is_valid_and_uses_loop_adapter():
    bootstrap = own.make_bootstrap("Правка докстринга")
    assert bootstrap.schema_version == "0.2"
    assert bootstrap.adapter_ref.name == "loop"
    assert bootstrap.goal == "Правка докстринга"
    assert "files.write" in bootstrap.capabilities


def test_launch_log_counts_jev_ask():
    log = LaunchLog("run", "in-process", "m")
    log.record("chat")
    log.record("jev.ask", "вопрос 1")
    log.record("jev.ask_result", "answered")
    log.record("jev.ask", "вопрос 2")
    assert log.jev_ask_calls == 2
    assert log.model_calls == 1
    assert log.to_dict()["jev_ask_calls"] == 2
    assert [event.seq for event in log.events] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_port_file_tools_are_real_and_bounded(tmp_path):
    log = LaunchLog("r", "in-process", "m")
    chat, _ = _scripted_chat(["{}"])
    port = InProcessPort(tmp_path, chat, log)

    written = await port.write_file("calc.py", "def calc(x):\n    return x + 1\n")
    assert "записано" in written.text
    read = await port.read_file("calc.py")
    assert "return x + 1" in read.text

    edited = await port.edit_file("calc.py", "return x + 1", "return x + 2")
    assert "изменено" in edited.text
    assert "return x + 2" in (tmp_path / "calc.py").read_text(encoding="utf-8")

    listed = await port.list_dir(".")
    assert "calc.py" in listed.text
    found = await port.search_files("return x", ".")
    assert "calc.py" in found.text

    patched = await port.patch("calc.py", [{"old": "return x + 2", "new": "return x + 3"}])
    assert "патч применён" in patched.text
    assert "return x + 3" in (tmp_path / "calc.py").read_text(encoding="utf-8")

    shell = await port.bash("printf shell_ok", 5)
    assert "shell_ok" in shell.text
    assert any(event.tool == "bash" for event in log.events)


@pytest.mark.asyncio
async def test_port_rejects_path_outside_workspace(tmp_path):
    log = LaunchLog("r", "in-process", "m")
    chat, _ = _scripted_chat(["{}"])
    port = InProcessPort(tmp_path, chat, log)
    with pytest.raises(ToolRefused) as caught:
        port._path("../outside.txt")
    assert caught.value.code == "path_outside_workspace"


@pytest.mark.asyncio
async def test_unavailable_tool_is_honest_not_silent(tmp_path):
    log = LaunchLog("r", "in-process", "m")
    chat, _ = _scripted_chat(["{}"])
    port = InProcessPort(tmp_path, chat, log)
    obs: Observation = await port.fetch("https://example.invalid")
    assert "недоступен" in obs.text
    assert obs.limitations == ("tool_unavailable:fetch",)
    assert log.events[-1].ok is False


@pytest.mark.asyncio
async def test_real_loop_executes_aci_and_jev_ask(tmp_path):
    """Настоящий прогон run_agent: read_file → jev.ask → write_file → read_file → finish."""
    actions = [
        json.dumps({"action": "read_file", "path": "calc.py"}),
        json.dumps({"action": "jev.ask", "instructions": "Проверь правку файла"}),
        json.dumps({"action": "write_file", "path": "calc.py", "content": "docstring added\n"}),
        json.dumps({"action": "read_file", "path": "calc.py"}),
        json.dumps(
            {
                "action": "finish",
                "outcome": "completed",
                "summary": "докстринг добавлен",
                "limitations": [],
                "artifact_ids": [],
                "self_check": {
                    "criteria": ["файл содержит докстринг"],
                    "done": ["файл переписан"],
                    "verified_by": ["read_file после записи"],
                    "failed": [],
                    "next_step": "",
                    "met": True,
                },
            }
        ),
    ]
    chat, counter = _scripted_chat(actions)

    async def jev(instructions: str, criteria: dict[str, str] | None) -> dict[str, object]:
        return {"noul": 0.91}

    runtime = OwnRuntime()
    report = await runtime.execute(
        "Добавь докстринг в calc.py",
        chat=chat,
        jev_ask=jev,
        workspace=tmp_path,
        decision=type("D", (), {"allowed": True, "reason": "ok"})(),
    )
    assert report.status == "finished"
    assert report.jev_ask_calls == 1
    assert report.log.tool_calls >= 4
    assert report.log.model_calls == counter["calls"] == 5
    assert report.log.tokens_in == 250
    assert report.log.tokens_out == 125
    assert report.log.cost_usd == Decimal("0.0005")
    assert report.peak_mem_bytes > 0
    assert report.wall_sec >= 0
    assert "докстринг добавлен" in report.summary
    assert (tmp_path / "calc.py").read_text(encoding="utf-8") == "docstring added\n"
    assert any(e.tool == "jev.ask" for e in report.log.events)
    assert report.to_dict()["launch_log"]["jev_ask_calls"] == 1


@pytest.mark.asyncio
async def test_jev_failure_is_honest_and_does_not_break_loop(tmp_path):
    actions = [
        json.dumps({"action": "jev.ask", "instructions": "вопрос"}),
        json.dumps(
            {
                "action": "finish",
                "outcome": "partial",
                "summary": "решатель молчал",
                "limitations": ["jev_unavailable"],
                "artifact_ids": [],
            }
        ),
    ]
    chat, _ = _scripted_chat(actions)

    async def broken(_instructions: str, _criteria: dict[str, str] | None) -> dict[str, object]:
        raise RuntimeError("мост недоступен")

    report = await OwnRuntime().execute("задача", chat=chat, jev_ask=broken, workspace=tmp_path)
    assert report.status == "finished"
    assert report.jev_ask_calls == 1
    assert any(e.tool == "jev.ask_error" and not e.ok for e in report.log.events)


@pytest.mark.asyncio
async def test_disallowed_runtime_is_refused():
    chat, _ = _scripted_chat(["{}"])
    decision = type("D", (), {"allowed": False, "reason": "approval_required:coder_without_sandbox"})()
    with pytest.raises(RuntimeNotAllowed, match="approval_required"):
        await OwnRuntime().execute("задача", chat=chat, decision=decision)
