"""S134-05: path-triggered rules inject into the tool result, once per conversation."""

from __future__ import annotations

import json
import os
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.actions import Action
from sqwidix.loop import Deps, resume_task, run_task
from sqwidix.path_rules import PathRuleEngine
from sqwidix.session import Session


def _config(tmp_path: Path):
    return make_config(tmp_path, instructions={"enabled": False})


def _ws(cfg) -> Path:
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _rule(ws: Path, name: str, paths: str, body: str = "API RULE") -> None:
    directory = ws / ".harness" / "rules"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.md").write_text(f"---\npaths: {paths}\n---\n{body}\n", encoding="utf-8")


def _journal(cfg, sid: str = "s1") -> list[dict]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _rows(cfg, kind: str, sid: str = "s1") -> list[dict]:
    return [row for row in _journal(cfg, sid) if row.get("kind") == kind]


def _engine(cfg, ws: Path) -> PathRuleEngine:
    session = Session(Path(cfg.session.dir), "s1").create()
    return PathRuleEngine(ws, session)


def test_rule_fires_on_read_and_rides_in_the_tool_result(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / "src" / "api").mkdir(parents=True)
    (ws / "src" / "api" / "v1.py").write_text("print(1)\n", encoding="utf-8")
    _rule(ws, "api", '["src/api/**/*.py"]')
    model = FakeModel([act("read", path="src/api/v1.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    after_read = model.calls[1][-1]["content"]
    assert "print(1)" in after_read and "<path_rule" in after_read and "API RULE" in after_read
    events = _rows(cfg, "path_rule.injected")
    assert len(events) == 1
    assert events[0]["rule"] == "api" and events[0]["path"] == "src/api/v1.py"
    assert events[0]["file"] == ".harness/rules/api.md"


def test_rule_is_not_injected_twice(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / "a.py").write_text("a = 1\n", encoding="utf-8")
    _rule(ws, "py", '["*.py"]')
    model = FakeModel([act("read", path="a.py"), act("read", path="a.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    assert "API RULE" in model.calls[1][-1]["content"]
    assert "API RULE" not in model.calls[2][-1]["content"]
    assert len(_rows(cfg, "path_rule.injected")) == 1
    deduped = _rows(cfg, "path_rule.deduped")
    assert deduped and deduped[-1]["rule"] == "py" and deduped[-1]["path"] == "a.py"


def test_invalid_frontmatter_is_fail_closed(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / "a.py").write_text("a = 1\n", encoding="utf-8")
    _rule(ws, "broken", "12", body="ПЛОХОЕ ПРАВИЛО")
    model = FakeModel([act("read", path="a.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    visible = "\n".join(message["content"] for call in model.calls for message in call)
    assert "ПЛОХОЕ ПРАВИЛО" not in visible
    assert not _rows(cfg, "path_rule.injected")
    errors = _rows(cfg, "path_rule.error")
    assert len(errors) == 1
    assert errors[0]["rule"] == "broken" and errors[0]["file"] == ".harness/rules/broken.md"
    assert "paths" in errors[0]["error"]


def test_injection_is_one_tool_result_not_a_separate_user_message(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / "a.py").write_text("print(1)\n", encoding="utf-8")
    _rule(ws, "py", '["*.py"]')
    model = FakeModel([act("read", path="a.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    before, after = model.calls[0], model.calls[1]
    new = after[len(before):]
    observations = [message for message in new if message["role"] == "user"]
    assert len(observations) == 1  # the read result is the only new observation
    assert "<path_rule" in observations[0]["content"] and "print(1)" in observations[0]["content"]
    task_message = next(message for message in after if message["content"].startswith("Задача: "))
    assert "<path_rule" not in task_message["content"]
    assert sum("<path_rule" in message["content"] for message in after) == 1


def test_secret_path_does_not_trigger(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / ".env").write_text("X=1\n", encoding="utf-8")
    _rule(ws, "all", '["**/*"]')

    block = _engine(cfg, ws).extended_content(Action("read", {"path": ".env"}), step=1)

    assert block == ""
    assert not [row for row in _journal(cfg) if str(row.get("kind", "")).startswith("path_rule.")]


def test_symlink_does_not_trigger(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / "real").mkdir()
    (ws / "real" / "x.py").write_text("x = 1\n", encoding="utf-8")
    os.symlink("real", ws / "linkdir")
    os.symlink("real/x.py", ws / "link.py")
    _rule(ws, "py", '["**/*.py"]')
    engine = _engine(cfg, ws)

    assert engine.extended_content(Action("read", {"path": "link.py"}), step=1) == ""
    assert engine.extended_content(Action("read", {"path": "linkdir/x.py"}), step=1) == ""
    assert not _rows(cfg, "path_rule.injected")


def test_directory_path_expands_to_the_files_inside(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / "src" / "api").mkdir(parents=True)
    (ws / "src" / "api" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (ws / "src" / "api" / "b.txt").write_text("b\n", encoding="utf-8")
    _rule(ws, "api", '["src/**/*.py"]')

    block = _engine(cfg, ws).extended_content(Action("grep", {"pattern": "x", "path": "src"}), step=2)

    assert "<path_rule" in block and "API RULE" in block
    injected = _rows(cfg, "path_rule.injected")
    assert len(injected) == 1 and injected[0]["path"] == "src/api/a.py"


def test_rule_body_is_redacted_and_kept_out_of_the_journal(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / "a.py").write_text("a = 1\n", encoding="utf-8")
    token = "sk-" + "a" * 40  # built at runtime: no secret literal in this source file
    _rule(ws, "py", '["*.py"]', body=f"API RULE. Ключ: {token}")
    model = FakeModel([act("read", path="a.py"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())

    run_task(cfg, deps, "задача", "s1")

    visible = "\n".join(message["content"] for call in model.calls for message in call)
    assert token not in visible
    assert "redacted" in visible or "[секрет вырезан]" in visible
    session_dir = Path(cfg.session.dir) / "s1"
    for name in ("session.jsonl", "transcript.jsonl"):
        text = (session_dir / name).read_text(encoding="utf-8")
        assert token not in text and "API RULE" not in text


def test_dedupe_survives_resume(tmp_path):
    cfg = _config(tmp_path)
    ws = _ws(cfg)
    (ws / "a.py").write_text("a = 1\n", encoding="utf-8")
    _rule(ws, "py", '["*.py"]')
    stop = {"now": False}

    def out(text: str) -> None:
        if "read " in text:  # stop after the read step, before the next model call
            stop["now"] = True

    first_model = FakeModel([act("read", path="a.py")])
    deps = Deps(model=first_model, bridge=FakeBridge(), approval_mode="ultra", out=out,
                should_stop=lambda: stop["now"])
    first = run_task(cfg, deps, "задача", "s1")
    assert first.stop_reason == "stopped"
    assert len(_rows(cfg, "path_rule.injected")) == 1

    resumed_model = FakeModel([act("read", path="a.py"), act("finish", summary="ok")])
    resumed_deps, _ = make_deps(resumed_model, FakeBridge())
    report = resume_task(cfg, resumed_deps, "s1")

    assert report.stop_reason == "finish"
    messages = Session(Path(cfg.session.dir), "s1").read_checkpoint()["messages"]
    text = "\n".join(message["content"] for message in messages)
    assert text.count("API RULE") == 1  # the resumed read did not inject the rule again
    assert len(_rows(cfg, "path_rule.injected")) == 1
    assert _rows(cfg, "path_rule.deduped")
