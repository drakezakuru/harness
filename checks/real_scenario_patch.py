"""L8-PATCH: сквозной прогон настоящего пути JSON → parse_action → _execute → ServicePort → файл.

Каждый шаг — реальный вызов; отказ фиксируется сообщением цикла, а не подставным результатом.
Артефакт: evidence/l8-patch-scenario.json.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import uuid
from pathlib import Path

from swarmdeck.agents.actions import parse_action
from swarmdeck.agents.journaling import JournalingPort
from swarmdeck.agents.loop import _execute
from swarmdeck.agents.service_port import ServicePort

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = ROOT / "evidence" / "l8-patch-scenario.json"
_TMP_ROOT = Path(tempfile.mkdtemp(prefix="l8-patch-scenario-"))
BASE = _TMP_ROOT / "ws"


async def chat(_messages):
    return "ответ"


def make_port() -> JournalingPort:
    inner = ServicePort(
        None,
        task_id=uuid.UUID(int=311), run_id=uuid.UUID(int=312), run_token="scenario",
        owner_id=uuid.UUID(int=313), capabilities=("files.read", "files.write"),
        chat_fn=chat, storage=None, producer_id=uuid.UUID(int=314),
    )
    wrapper = JournalingPort(inner, None, task_id=uuid.UUID(int=311), run_id=uuid.UUID(int=312))

    async def no_journal(*_args, **_kwargs):
        return None

    wrapper._write = no_journal
    wrapper._event = no_journal
    return wrapper


def state_for(workspace: Path):
    return type("_S", (), {
        "messages": [], "workspace": str(workspace), "search_counts": {}, "screen": None,
        "steps": 0, "capabilities": ("files.read", "files.write"), "pages": {},
        "fetch_hosts": None, "browser_url": "", "spawned": [], "verify_asked": False,
    })()


async def act(payload: dict, workspace: Path) -> str | None:
    action = parse_action(json.dumps(payload, ensure_ascii=False))
    state = state_for(workspace)
    await _execute(action, state, make_port())
    texts = [message["content"] for message in state.messages]
    return texts[-1] if texts else None


async def main() -> int:
    if BASE.exists():
        shutil.rmtree(BASE)
    BASE.mkdir(parents=True)
    steps: list[dict] = []

    exact = BASE / "exact.txt"
    exact.write_text("alpha = 1\nbeta = 1\n", encoding="utf-8")
    last = await act({"action": "patch", "path": "exact.txt", "hunks": [
        {"old": "alpha = 1", "new": "alpha = 2"},
    ]}, BASE)
    assert exact.read_text(encoding="utf-8") == "alpha = 2\nbeta = 1\n", last
    assert "замен 1" in last, last
    steps.append({"name": "exact", "file": "exact.txt", "result": "alpha = 2\nbeta = 1\n"})

    indented = BASE / "indented.py"
    indented.write_text("def f():\n        return 1\n", encoding="utf-8")
    last = await act({"action": "patch", "path": "indented.py", "strategy": "ignore_indent", "hunks": [
        {"old": "return 1", "new": "return 2"},
    ]}, BASE)
    assert indented.read_text(encoding="utf-8") == "def f():\n        return 2\n", last
    steps.append({"name": "ignore_indent", "file": "indented.py", "result": indented.read_text(encoding="utf-8")})

    crlf = BASE / "windows.txt"
    crlf.write_bytes(b"first = 1\r\nsecond = 1\r\nthird = 1\r\n")
    last = await act({"action": "patch", "path": "windows.txt", "strategy": "normalized_ws", "hunks": [
        {"old": "first = 1\nsecond = 1", "new": "first = 2\nsecond = 2"},
    ]}, BASE)
    assert crlf.read_bytes() == b"first = 2\r\nsecond = 2\r\nthird = 1\r\n", last
    assert crlf.read_bytes().count(b"\n") == 3
    steps.append({"name": "normalized_ws_crlf", "file": "windows.txt", "crlf_preserved": True})

    many = BASE / "many.txt"
    many.write_text("x\nx\nx\n", encoding="utf-8")
    last = await act({"action": "patch", "path": "many.txt", "replace_all": True, "hunks": [
        {"old": "x", "new": "y"},
    ]}, BASE)
    assert many.read_text(encoding="utf-8") == "y\ny\ny\n", last
    assert "совпадения [3]" in last, last
    steps.append({"name": "replace_all", "file": "many.txt", "matches": 3})

    dup = BASE / "dup.txt"
    dup.write_text("needle\nneedle\n", encoding="utf-8")
    last = await act({"action": "patch", "path": "dup.txt", "hunks": [
        {"old": "needle", "new": "other"},
    ]}, BASE)
    assert "ambiguous_match" in last and "совпадений 2" in last, last
    assert dup.read_text(encoding="utf-8") == "needle\nneedle\n"
    steps.append({"name": "ambiguous_refused", "file": "dup.txt", "message": last})

    idem = BASE / "idem.txt"
    idem.write_text("value = 1\n", encoding="utf-8")
    payload = {"action": "patch", "path": "idem.txt", "hunks": [{"old": "value = 1", "new": "value = 2"}]}
    await act(payload, BASE)
    written = idem.read_bytes()
    last = await act(payload, BASE)
    assert "уже применено 1" in last, last
    assert idem.read_bytes() == written == b"value = 2\n"
    steps.append({"name": "already_applied", "file": "idem.txt", "message": last})

    outside = _TMP_ROOT / "l8-patch-scenario-outside.txt"
    outside.write_text("private\n", encoding="utf-8")
    last = await act({"action": "patch", "path": "../l8-patch-scenario-outside.txt", "hunks": [
        {"old": "private", "new": "stolen"},
    ]}, BASE)
    assert "path_traversal" in last, last
    assert outside.read_text(encoding="utf-8") == "private\n"
    last = await act({"action": "patch", "path": str(outside), "hunks": [
        {"old": "private", "new": "stolen"},
    ]}, BASE)
    assert "path_outside_workspace" in last, last
    steps.append({"name": "v4a_traversal_and_absolute_refused", "outside_untouched": True})

    tail = BASE / "tail.txt"
    tail.write_bytes(b"x = 1")
    await act({"action": "patch", "path": "tail.txt", "hunks": [{"old": "x = 1", "new": "x = 2"}]}, BASE)
    assert tail.read_bytes() == b"x = 2"
    steps.append({"name": "no_trailing_newline", "file": "tail.txt", "bytes": tail.read_bytes().decode()})

    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps({
        "package": "L8-PATCH", "verdict": "PASS", "steps": steps, "base": str(BASE),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"SCENARIO PASS steps={len(steps)} evidence={EVIDENCE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
