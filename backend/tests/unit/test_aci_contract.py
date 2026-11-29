"""L8-ACI-TOOLS: контракт инструментов in-process агента — пределы, пробы, поиск, фон.

Тесты не требуют БД: ServicePort собирается без сессии, файлы и процессы — настоящие.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import uuid
from pathlib import Path

import pytest

from swarmdeck.agents import service_port as sp
from swarmdeck.agents.actions import ActionError, Fetch, ReadFile, parse_action
from swarmdeck.agents.loop import Observation, ToolRefused, _execute, _observation_message
from swarmdeck.agents.loop import SearchFiles as _LoopSearchFiles
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.services import aci_contract as aci

RUN, TASK = uuid.UUID(int=11), uuid.UUID(int=12)


def make_port() -> ServicePort:
    async def chat(_messages):
        return "ответ"

    return ServicePort(
        None, task_id=TASK, run_id=RUN, run_token="tok", owner_id=uuid.UUID(int=13), capabilities=("files.read", "shell.exec"),
        chat_fn=chat, storage=None, producer_id=uuid.UUID(int=14),
    )


def observation_json(observation: Observation) -> dict:
    return json.loads(observation.text)


def test_contract_covers_every_action_with_both_limits():
    assert len(aci.ACTION_LIMITS) >= 25
    assert aci.ACTION_LIMITS, "таблица контракта пуста"
    for kind, limits in aci.ACTION_LIMITS.items():
        assert limits.max_result_size_chars >= aci.ACI_MIN_RESULT_CHARS, kind
        assert aci.ACI_MIN_TIMEOUT_SEC <= limits.execution_timeout <= aci.ACI_MAX_TIMEOUT_SEC, kind
    for kind in aci._CLASS_KIND.values():
        assert kind in aci.ACTION_LIMITS, kind


def test_overrides_are_bounded_by_the_contract():
    base = aci.limits_for("read_file")
    assert aci.effective_limits("read_file").max_result_size_chars == base.max_result_size_chars
    huge = aci.effective_limits(
        "read_file", max_result_size_chars=10_000_000, execution_timeout=99_999
    )
    assert huge.max_result_size_chars == aci.ACI_MAX_RESULT_CHARS
    assert huge.execution_timeout == aci.ACI_MAX_TIMEOUT_SEC
    tiny = aci.effective_limits("read_file", max_result_size_chars=1, execution_timeout=0)
    assert tiny.max_result_size_chars == aci.ACI_MIN_RESULT_CHARS
    assert tiny.execution_timeout == base.execution_timeout


def test_clip_keeps_head_marker_and_tail_within_the_limit():
    original = "A" * 5000 + "ХВОСТ" + "B" * 5000
    clipped = aci.clip_result(original, 1000)
    assert len(clipped) <= 1000
    assert "обрезано" in clipped and "из 10005 символов" in clipped
    assert clipped.startswith("A") and clipped.endswith("[текст усечён]")
    assert "ХВОСТ" not in clipped


def test_probe_detects_binary_magic_and_recodes_utf16():
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
    probe = aci.probe_bytes(png)
    assert probe["binary"] is True and probe["magic"] == "png"
    assert base64.b64decode(probe["sample_base64"]) == png[: aci.READ_SAMPLE_BYTES]
    utf16 = "Привет UTF-16\n".encode("utf-16")
    probe16 = aci.probe_bytes(utf16)
    assert probe16["binary"] is False and probe16["encoding"] == "utf-16"
    assert aci.decode_bytes(utf16, probe16["encoding"]) == "Привет UTF-16\n"


@pytest.mark.parametrize(
    ("count", "expected"), [(1, "ok"), (2, "ok"), (3, "warning"), (4, "block"), (9, "block")]
)
def test_repeat_verdict(count, expected):
    assert aci.search_repeat_verdict(count) == expected


def test_parse_action_accepts_aci_fields_and_rejects_out_of_range():
    action = parse_action(json.dumps({
        "action": "read_file", "path": "a.txt", "max_chars": 1000, "offset": 4096,
        "max_result_size_chars": 8000, "execution_timeout": 2.5,
    }))
    assert isinstance(action, ReadFile)
    assert (action.offset, action.max_result_size_chars, action.execution_timeout) == (4096, 8000, 2.5)
    with pytest.raises(ActionError):
        parse_action(json.dumps({"action": "read_file", "path": "a.txt", "max_result_size_chars": 10_000_000}))


async def test_10mb_file_never_enters_the_context(tmp_path):
    path = tmp_path / "huge.txt"
    path.write_bytes(b"START" + b"x" * (10 * 1024 * 1024) + b"END")
    obs = await make_port().read_file(
        "huge.txt", 4000, root=str(tmp_path), max_result_size_chars=8000, execution_timeout=5
    )
    data = observation_json(obs)
    assert len(obs.text) < 9000
    assert data["size"] == 10 * 1024 * 1024 + 8
    assert data["page_chars"] == 4000
    assert data["next_offset"] is not None
    assert data["text"].startswith("START")


async def test_binary_file_is_probed_but_not_inlined(tmp_path):
    payload = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
    (tmp_path / "picture.png").write_bytes(payload)
    obs = await make_port().read_file("picture.png", 20_000, root=str(tmp_path))
    data = observation_json(obs)
    assert data["binary"] is True and data["magic"] == "png"
    assert data["text"] is None and data["note"]
    assert base64.b64decode(data["sample_base64"]) == payload[: aci.READ_SAMPLE_BYTES]
    assert len(obs.text) < 2000


async def test_utf16_file_is_decoded(tmp_path):
    (tmp_path / "wide.txt").write_bytes("Привет UTF-16\nВторая строка\n".encode("utf-16"))
    obs = await make_port().read_file("wide.txt", 2000, root=str(tmp_path))
    data = observation_json(obs)
    assert data["encoding"] == "utf-16"
    assert "Привет UTF-16" in data["text"] and "Вторая строка" in data["text"]


async def test_large_file_is_read_in_pages(tmp_path):
    (tmp_path / "lines.txt").write_text("".join(f"line-{i:04d}\n" for i in range(5000)), encoding="utf-8")
    port = make_port()
    first = observation_json(await port.read_file(
        "lines.txt", 400, root=str(tmp_path), offset=0, max_result_size_chars=1500
    ))
    second = observation_json(await port.read_file(
        "lines.txt", 400, root=str(tmp_path), offset=first["next_offset"], max_result_size_chars=1500
    ))
    assert first["next_offset"] > 0 and second["offset"] == first["next_offset"]
    assert first["text"] != second["text"] and second["text"].startswith("line-")


async def test_bash_finishes_in_foreground_with_bounded_output(tmp_path):
    port = make_port()
    obs = await port.bash(
        "printf 'hello-acci\\n'; printf 'tail-marker\\n'", 5, root=str(tmp_path),
        max_result_size_chars=4000, execution_timeout=3,
    )
    data = observation_json(obs)
    assert data["status"] == "done" and data["exit"] == 0
    assert "hello-acci" in data["log"] and "tail-marker" in data["log"]
    assert await asyncio.to_thread(os.path.isfile, tmp_path / ".aci-bash" / Path(data["files"]["exit"]).name)


async def test_bash_foreground_timeout_escalates_and_hard_timeout_kills(tmp_path, monkeypatch):
    monkeypatch.setattr(aci, "BASH_FOREGROUND_SEC", 0.2)
    port = make_port()
    obs = await port.bash(
        "printf 'started\\n'; sleep 1.5; printf 'finished\\n'", 1, root=str(tmp_path),
        max_result_size_chars=4000, execution_timeout=2,
    )
    data = observation_json(obs)
    assert data["status"] == "background" and data["exit"] == aci.TIMEOUT_EXIT_CODE
    job = Path(data["files"]["exit"]).name[: -len(".exit")]
    for name in (f"{job}.log", f"{job}.pid"):
        assert (tmp_path / ".aci-bash" / name).exists(), name
    assert not (tmp_path / ".aci-bash" / f"{job}.exit").exists()
    await asyncio.sleep(1.8)
    polled = observation_json(await port.bash_poll(job, root=str(tmp_path)))
    assert polled["status"] == "done" and polled["exit"] == aci.TIMEOUT_EXIT_CODE and polled["timeout"] is True
    assert "started" in polled["log"] and "finished" not in polled["log"]


async def test_search_files_reports_line_and_column_and_repeat_guard(tmp_path):
    (tmp_path / "a.txt").write_text("alpha needle here\nsecond line\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("other\nxxNEEDLEtail\n", encoding="utf-8")
    port = make_port()
    outputs = []
    for _ in range(3):
        outputs.append(observation_json(await port.search_files(
            "needle", ".", 10, root=str(tmp_path), max_result_size_chars=8000
        )))
    assert outputs[0]["count"] == 2 and outputs[0]["hits"][0].startswith(("a.txt:", "b.txt:"))
    assert all(re.match(r"^[^:]+:\d+:\d+: ", hit) for out in outputs for hit in out["hits"])
    assert outputs[2]["warning"] and "3-й" in outputs[2]["warning"]
    with pytest.raises(ToolRefused, match="заблокирован"):
        await port.search_files("needle", ".", 10, root=str(tmp_path))


async def test_ripgrep_is_called_first_when_it_exists(tmp_path, monkeypatch):
    (tmp_path / "hit.txt").write_text("needle\n", encoding="utf-8")
    trace = tmp_path / "rg-argv.txt"
    fake_rg = tmp_path / "rg"
    fake_rg.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" > " + str(trace) + "\nprintf 'hit.txt:1:1: needle\\n'\n",
        encoding="utf-8",
    )
    fake_rg.chmod(0o755)
    monkeypatch.setattr(sp.shutil, "which", lambda _name: str(fake_rg))
    obs = await make_port().search_files("needle", ".", 5, root=str(tmp_path))
    data = observation_json(obs)
    argv = trace.read_text(encoding="utf-8").splitlines()
    assert data["engine"] == "ripgrep" and data["hits"][0] == "hit.txt:1:1: needle"
    assert {"--line-number", "--column", "--fixed-strings", "--max-columns", "--no-heading"} <= set(argv)


async def test_loop_blocks_the_fourth_identical_search_even_with_a_naive_port(tmp_path):
    calls = []

    class NaivePort:
        async def search_files(self, pattern, path, max_results, *, root, **aci_fields):
            calls.append(pattern)
            return Observation(f"результат {len(calls)}")

        async def heartbeat(self):
            return None

    state = type("_S", (), {
        "messages": [], "workspace": str(tmp_path), "search_counts": {}, "screen": None,
    })()
    for _ in range(3):
        assert await _execute(_LoopSearchFiles("needle", ".", 5), state, NaivePort()) is None
    assert calls == ["needle"] * 3
    assert any("⚠ ACI" in m["content"] for m in state.messages)
    assert await _execute(_LoopSearchFiles("needle", ".", 5), state, NaivePort()) is None
    assert calls == ["needle"] * 3
    assert "заблокирован" in state.messages[-1]["content"]


async def test_every_action_timeout_is_enforced_by_the_loop(tmp_path, monkeypatch):
    monkeypatch.setitem(aci.ACTION_LIMITS, "fetch", aci.ToolLimits(2000, 0.1))

    class SlowPort:
        called = False

        async def fetch(self, url, max_chars):
            SlowPort.called = True
            await asyncio.sleep(2)
            return Observation("поздно")

        async def record_event(self, *_args):
            return None

    state = type("_S", (), {
        "messages": [], "workspace": str(tmp_path), "pages": {}, "fetch_hosts": None, "screen": None,
    })()
    assert await _execute(Fetch("https://example.test", 100), state, SlowPort()) is None
    assert SlowPort.called is True
    assert "execution_timeout" in state.messages[-1]["content"]
    assert "код 124" in state.messages[-1]["content"]


def test_observation_message_clips_to_the_action_contract():
    message = _observation_message("browser_screenshot", Observation("С" * 20_000))
    assert len(message["content"]) < aci.limits_for("browser_screenshot").max_result_size_chars + 500
    assert "[ACI browser_screenshot:" in message["content"]
    assert message["content"].endswith("[текст усечён]")
