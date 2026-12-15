"""0.1.4.6 Z2 (W046-10, contract 2): child_spawned / child_step / child_finished in the cycle stream.

The root spawns two children on a scripted FakeModel. Every event the loop hands to
``Deps.child_observer`` is wrapped in the sidecar envelope and validated with
``cycle_protocol.validate_event``; the recorded stream is the fixture Z3 replays
(``tests/fixtures/child-events.ndjson``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.children import (
    CHILD_DETAIL_MAX,
    child_finished_state,
    child_step_detail,
    child_step_kind,
)
from sqwidix.cycle_protocol import (
    EVENT_SPECIFIC_FIELDS,
    ProtocolValidationError,
    reduce_cycle_state,
    validate_event,
)
from sqwidix.loop import resume_task, run_task
from sqwidix.subagent_registry import SUBAGENT_COLORS, color_for_role, save_template

FIXTURE = Path(__file__).parent / "fixtures" / "child-events.ndjson"
REGEN_ENV = "SQWIDIX_REGEN_CHILD_FIXTURE"
# Built at runtime so the test source holds no literal secret-shaped string.
FAKE_SECRET = "pass" + "word=" + "hunter2" * 3
CYCLE = "cyc-fixture"
SESSION = "s-fixture"


class Stream:
    """Mirror of `Sidecar._emit_event`: envelope + seq + validate_event, one NDJSON frame each."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, name: str, payload: dict[str, Any]) -> None:
        ev = {"v": 1, "event": name, "event_id": f"ev-{len(self.events) + 1:04d}", "seq": len(self.events) + 1,
              "cycle": CYCLE, "session": SESSION, "ts": f"2026-12-15T00:00:{len(self.events):02d}Z",
              "agent": "root", **payload}
        self.events.append(validate_event(ev))

    def child_events(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e["event"] in ("child_spawned", "child_step", "child_finished")]


def _assistant_turns(messages: list[dict[str, str]]) -> int:
    return sum(1 for m in messages if m.get("role") == "assistant")


def _script(messages: list[dict[str, str]]) -> str:
    system = messages[0]["content"]
    turns = _assistant_turns(messages)
    if "ролью docs-writer" in system:  # child B — a user template
        return [act("read", path="README.md"),
                act("finish", summary="B: README прочитан",
                    report={"findings": ["README прочитан"]})][min(turns, 1)]
    if "ролью researcher" in system:  # child A — a built-in role
        return [act("read", path="notes.txt"),
                act("grep", pattern=FAKE_SECRET),
                act("finish", summary=f"A: найдено ({FAKE_SECRET})")][min(turns, 2)]
    return [act("spawn", role="researcher", goal="найти заметки"),
            act("wait_children"),
            act("spawn", role="docs-writer", goal="прочитать README"),
            act("wait_children"),
            act("finish", summary="итог: оба ребёнка готовы")][min(turns, 4)]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    user_dir = home / ".sqwidix" / "subagents"
    monkeypatch.setenv("SQWIDIX_SUBAGENTS_DIR", str(user_dir))
    cfg = make_config(tmp_path)
    work = Path(cfg.workspace.root)
    work.mkdir(parents=True, exist_ok=True)
    (work / "notes.txt").write_text("заметка\n", encoding="utf-8")
    (work / "README.md").write_text("readme\n", encoding="utf-8")
    (work / "AGENTS.md").write_text("ПРАВИЛО-ПРОЕКТА-Z2: отвечай кратко.\n", encoding="utf-8")
    save_template({"slug": "docs-writer", "name": "Docs writer", "prompt": "Читай документацию.",
                   "color": "violet", "model": "inherit", "tools": ["read", "grep"],
                   "inject_agents_md": True}, user_dir=user_dir)
    return {"cfg": cfg, "tmp": tmp_path, "work": work}


def _run(env: dict[str, Any], **sections: dict[str, Any]) -> tuple[Any, Stream, FakeModel]:
    stream = Stream()
    model = FakeModel(_script)
    deps, _ = make_deps(model, FakeBridge(), child_observer=stream.emit)
    cfg = make_config(env["tmp"], **sections)
    stream.emit("cycle.started", {"goal": "делегировать два поиска", "permission": "full",
                                  "engine_approval": "ultra"})
    report = run_task(cfg, deps, "делегировать два поиска", "s1")
    stream.emit("finished", {"summary": report.summary, "partial": report.partial,
                             "stop_reason": report.stop_reason if report.stop_reason == "finish" else "stopped"})
    return report, stream, model


def _normalize(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**e, "ms": 0} if e["event"] == "child_step" else e for e in events]


def test_two_children_emit_spawned_steps_finished_in_order(env: dict[str, Any]) -> None:
    report, stream, _ = _run(env)
    assert report.stop_reason == "finish"
    child = stream.child_events()
    by_child: dict[str, list[dict[str, Any]]] = {}
    for ev in child:
        by_child.setdefault(ev["child_id"], []).append(ev)
    assert len(by_child) == 2
    for events in by_child.values():
        assert events[0]["event"] == "child_spawned"
        assert events[-1]["event"] == "child_finished"
        assert all(e["event"] == "child_step" for e in events[1:-1]) and len(events) >= 3
        assert set(events[0]) - {"v", "event", "event_id", "seq", "cycle", "session", "ts", "agent"} \
            == EVENT_SPECIFIC_FIELDS["child_spawned"]
    a, b = sorted(by_child.values(), key=lambda evs: evs[0]["seq"])
    # Child A: built-in role, no template colour -> stable colour from the name.
    assert a[0]["role"] == "researcher" and a[0]["parent"] == "root" and a[0]["goal"] == "найти заметки"
    assert a[0]["color"] == color_for_role("researcher") and a[0]["model"] == "inherit"
    assert [(e["kind"], e["label"], e["detail"]) for e in a[1:-1]] == [
        ("read", "read", "notes.txt"), ("search", "grep", "[секрет вырезан]"), ("text", "finish", a[1:-1][2]["detail"]),
    ]
    assert a[-1]["state"] == "completed" and a[-1]["summary"].startswith("A: найдено")
    # Child B: user template colour and model.
    assert b[0]["role"] == "docs-writer" and b[0]["color"] == "violet" and b[0]["model"] == "inherit"
    assert [(e["kind"], e["detail"]) for e in b[1:-1]] == [("read", "README.md"), ("text", "B: README прочитан")]
    assert b[-1] == {**b[-1], "state": "completed", "summary": "B: README прочитан"}
    # A's whole life precedes B's spawn (wait_children between them).
    assert a[-1]["seq"] < b[0]["seq"]
    for ev in child:
        if ev["event"] == "child_step":
            assert type(ev["ms"]) is int and ev["ms"] >= 0 and len(ev["detail"]) <= CHILD_DETAIL_MAX
    # The legacy child.started/child.finished events are still emitted, unchanged.
    names = [e["event"] for e in stream.events]
    assert names.count("child.started") == 2 and names.count("child.finished") == 2


def test_stream_never_carries_the_secret_or_absolute_paths(env: dict[str, Any]) -> None:
    _, stream, _ = _run(env)
    text = "\n".join(json.dumps(e, ensure_ascii=False) for e in stream.events)
    assert "hunter2" not in text
    assert str(env["tmp"]) not in text and str(Path.home()) not in text


def test_template_inject_agents_md_reaches_only_that_child(env: dict[str, Any]) -> None:
    # With the general instruction layer off, only the template that opts in gets AGENTS.md.
    _, _, model = _run(env, instructions={"enabled": False})
    docs_calls = [c for c in model.calls if "ролью docs-writer" in c[0]["content"]]
    researcher_calls = [c for c in model.calls if "ролью researcher" in c[0]["content"]]
    assert docs_calls and researcher_calls
    joined = lambda calls: "\n".join(m["content"] for m in calls[0])  # noqa: E731
    assert "ПРАВИЛО-ПРОЕКТА-Z2" in joined(docs_calls)
    assert "ПРАВИЛО-ПРОЕКТА-Z2" not in joined(researcher_calls)


def test_recorded_fixture_matches_a_real_run(env: dict[str, Any]) -> None:
    _, stream, _ = _run(env)
    lines = [json.dumps(e, ensure_ascii=False, separators=(",", ":")) for e in stream.events]
    if os.environ.get(REGEN_ENV) == "1" or not FIXTURE.exists():
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    recorded = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines() if line.strip()]
    for ev in recorded:
        validate_event(ev)
    assert _normalize(recorded) == _normalize(stream.events)
    text = FIXTURE.read_text(encoding="utf-8")
    assert "hunter2" not in text and "/home/" not in text and "/tmp" not in text


def test_old_stream_without_child_events_is_still_valid() -> None:
    old = [
        {"event": "cycle.started", "goal": "g", "permission": "full", "engine_approval": "ultra"},
        {"event": "child.started", "child_id": "root.1", "parent": "root", "role": "researcher", "goal": "x",
         "background": False},
        {"event": "waiting_children"},
        {"event": "child.finished", "child_id": "root.1", "status": "completed", "summary": "ok",
         "stop_reason": "finish", "partial": False},
        {"event": "finished", "summary": "ok", "partial": False, "stop_reason": "finish"},
    ]
    state = "idle"
    for seq, payload in enumerate(old, start=1):
        ev = validate_event({"v": 1, "event_id": f"e{seq}", "seq": seq, "cycle": "c", "ts": "t", "agent": "root",
                             **payload})
        state, _ = reduce_cycle_state(state, ev)
    assert state == "completed"


def test_child_events_do_not_change_cycle_state() -> None:
    for payload in (
        {"event": "child_spawned", "child_id": "root.1", "parent": "root", "role": "r", "goal": "g",
         "color": "teal", "model": "inherit"},
        {"event": "child_step", "child_id": "root.1", "kind": "cmd", "label": "run_background", "detail": "", "ms": 3},
        {"event": "child_finished", "child_id": "root.1", "state": "failed", "summary": "x"},
    ):
        ev = validate_event({"v": 1, "event_id": "e", "seq": 1, "cycle": "c", "ts": "t", "agent": "root", **payload})
        assert reduce_cycle_state("waiting_children", ev) == ("waiting_children", False)


@pytest.mark.parametrize("payload", [
    {"event": "child_spawned", "child_id": "c", "parent": "root", "role": "r", "goal": "g", "color": "black",
     "model": "inherit"},
    {"event": "child_spawned", "child_id": "c", "parent": "root", "role": "r", "goal": "g", "color": "teal"},
    {"event": "child_step", "child_id": "c", "kind": "shell", "label": "x", "detail": "", "ms": 0},
    {"event": "child_step", "child_id": "c", "kind": "cmd", "label": "x", "detail": "y" * 161, "ms": 0},
    {"event": "child_step", "child_id": "c", "kind": "cmd", "label": "x", "detail": "", "ms": -1},
    {"event": "child_finished", "child_id": "c", "state": "done", "summary": ""},
    {"event": "child_finished", "child_id": "c", "state": "completed", "summary": "", "partial": True},
    {"event": "child_finished", "child_id": "c", "state": "completed", "summary": "", "extra": 1},
])
def test_child_event_schema_is_fail_closed(payload: dict[str, Any]) -> None:
    with pytest.raises(ProtocolValidationError):
        validate_event({"v": 1, "event_id": "e", "seq": 1, "cycle": "c", "ts": "t", "agent": "root", **payload})


def test_step_kind_mapping_and_detail_redaction() -> None:
    assert [child_step_kind(t) for t in ("read", "grep", "search_files", "code_map", "edit", "write",
                                         "todo_write", "finish", "run_background", "mcp_call")] == [
        "read", "search", "search", "search", "edit", "edit", "thought", "text", "cmd", "cmd"]
    detail = child_step_detail({"path": "a.py\n" + "x" * 400})
    assert len(detail) == CHILD_DETAIL_MAX and "\n" not in detail and detail.endswith("…")
    assert child_step_detail({"pattern": FAKE_SECRET}) == "[секрет вырезан]"
    assert child_step_detail({"content": "ignored"}) == ""
    assert child_finished_state("finish", False) == "completed"
    assert child_finished_state("finish", True) == "partial"
    assert child_finished_state("stopped", True) == "stopped"
    assert child_finished_state("crash", False) == "failed"
    assert {color_for_role(r) for r in ("a", "b", "researcher", "coder")} <= set(SUBAGENT_COLORS)
    assert color_for_role("researcher") == color_for_role("researcher")


def test_checkpoint_and_resume_with_children(env: dict[str, Any]) -> None:
    # Root stops on the step limit right after both children; resume finishes from the checkpoint.
    report, stream, _ = _run(env, limits={"steps": 4})
    assert report.stop_reason != "finish"
    cp_path = Path(env["cfg"].session.dir) / "s1" / "checkpoint.json"
    cp = json.loads(cp_path.read_text(encoding="utf-8"))
    assert cp["finished"] is False
    assert not any(k.startswith("_child_step") for k in cp)
    assert [e["event"] for e in stream.child_events()].count("child_finished") == 2
    stream2 = Stream()
    deps2, _ = make_deps(FakeModel([act("finish", summary="готово после resume")]), FakeBridge(),
                         child_observer=stream2.emit)
    cfg2 = make_config(env["tmp"], limits={"steps": 10})
    r2 = resume_task(cfg2, deps2, "s1")
    assert r2.stop_reason == "finish" and r2.summary == "готово после resume"
    assert stream2.child_events() == []
