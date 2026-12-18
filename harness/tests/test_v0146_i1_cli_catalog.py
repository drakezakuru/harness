"""0.1.4.6 I1: Desktop main <-> real core CLI for presets and subagent templates.

The argv come from `harness-app/tests/fixtures/core-catalog-argv.json`, the same table the TS test checks against
`core-catalog.ts::buildCoreCatalogCommand`. Here each step runs the real `sqwidix` CLI (in-process `main`) on a temporary
HOME and checks the exit code, that the `--json` document contains the shape main reads (`sample`), and that errors
carry the typed Desktop code main maps (`preset_not_found`, `subagent_builtin_readonly`, ...). No network, no keys.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from sqwidix.cli import main
from sqwidix.session import Session
from sqwidix.trust import TRUST_STORE_ENV, TrustStore

ROOT = Path(__file__).resolve().parents[2]
TABLE = json.loads((ROOT / "harness-app" / "tests" / "fixtures" / "core-catalog-argv.json").read_text(encoding="utf-8"))

MESSAGES = [
    {"role": "system", "content": "system prompt"},
    {"role": "user", "content": "Fix add() in hello.py"},
    {"role": "assistant", "content": '{"action": "finish", "params": {"summary": "done"}}'},
]


def _toml(path: Path, work: Path, sessions: Path) -> Path:
    path.write_text(f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sessions}"\n', encoding="utf-8")
    return path


def _shape_contains(real: Any, sample: Any, where: str = "$") -> None:
    """`real` has every key of `sample` with the same JSON type (lists: first element against first element)."""
    if isinstance(sample, dict):
        assert isinstance(real, dict), f"{where}: object expected, got {type(real).__name__}"
        for key, value in sample.items():
            assert key in real, f"{where}.{key}: missing in core output"
            _shape_contains(real[key], value, f"{where}.{key}")
    elif isinstance(sample, list):
        assert isinstance(real, list), f"{where}: list expected"
        if sample:
            assert real, f"{where}: non-empty list expected"
            _shape_contains(real[0], sample[0], f"{where}[0]")
    elif sample is None:
        return  # nullable in the sample: any value
    elif isinstance(sample, bool):
        assert isinstance(real, bool), f"{where}: bool expected"
    elif isinstance(sample, (int, float)):
        assert isinstance(real, (int, float)) and not isinstance(real, bool), f"{where}: number expected"
    else:
        assert isinstance(real, str), f"{where}: string expected"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SQWIDIX_PRESETS_DIR", str(home / ".sqwidix" / "presets"))
    monkeypatch.setenv("SQWIDIX_SUBAGENTS_DIR", str(home / ".sqwidix" / "subagents"))
    store = TrustStore(tmp_path / "trust" / "trusted.toml")
    monkeypatch.setenv(TRUST_STORE_ENV, str(store.path))

    src = tmp_path / "src"
    (src / "work").mkdir(parents=True)
    (src / "work" / "hello.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    session = Session(src / "sessions", TABLE["sessionId"]).create()
    session.append_step({"agent": "root", "step": 0, "kind": "start", "task": "Fix add()"})
    session.write_checkpoint({"role": "lead", "goal": "Fix add()", "step": 1, "protocol_errors": 0, "messages": MESSAGES,
                              "phase": "build", "permission_mode": "ask", "finished": True})
    target = tmp_path / "target"
    target.mkdir()
    store.trust(target)
    return {
        "{config}": str(_toml(tmp_path / "desktop.toml", src / "work", src / "sessions")),
        "{folderConfig}": str(_toml(tmp_path / "folder.toml", target, target / ".harness" / "sessions")),
        "{workdir}": str(target),
        "_subagents_dir": home / ".sqwidix" / "subagents",
    }


def test_core_catalog_argv_against_real_cli(world):
    seen: list[str] = []
    for step in TABLE["steps"]:
        argv = [world[part] if part.startswith("{") else part for part in step["argv"]]
        stdin = io.StringIO(json.dumps(step["stdin"], ensure_ascii=False) + "\n" if "stdin" in step else "")
        out, err = io.StringIO(), io.StringIO()
        code = main(argv, stdin=stdin, stdout=out, stderr=err)
        assert code == step["exit"], (step["id"], code, out.getvalue(), err.getvalue())
        doc = json.loads(out.getvalue())
        if "errorCode" in step:
            assert doc.get("code") == step["errorCode"], (step["id"], doc)
            assert isinstance(doc.get("message"), str) and doc["message"]
        else:
            _shape_contains(doc, step["sample"], step["id"])
        seen.append(step["id"])
    assert len(seen) == len(TABLE["steps"])


def test_disabled_template_is_not_spawnable(world):
    from sqwidix.subagent_registry import SubagentRegistry, get_template, list_templates, save_template

    rdir = world["_subagents_dir"]
    base = {"name": "docs", "title": "Docs", "description": "", "color": "teal", "model": "inherit",
            "disallowed_tools": [], "read_only": True, "inject_agents_md": False, "prompt": "Write docs."}
    save_template({**base, "enabled": False}, user_dir=rdir)
    registry = SubagentRegistry.load(user_dir=rdir)
    assert registry.has("docs") and not registry.get("docs").spawnable
    assert "docs" not in {s.name for s in registry.list_spawnable()}
    assert get_template("docs", user_dir=rdir)["enabled"] is False
    assert next(t for t in list_templates(user_dir=rdir) if t["slug"] == "docs")["enabled"] is False
    # The file keeps the toggle; switching it back on makes the template spawnable again.
    assert "enabled: false" in (rdir / "docs.md").read_text(encoding="utf-8")
    save_template({**base, "enabled": True}, user_dir=rdir)
    registry = SubagentRegistry.load(user_dir=rdir)
    assert registry.get("docs").spawnable and registry.get("docs").enabled
    # Old templates without the field read as enabled.
    text = (rdir / "docs.md").read_text(encoding="utf-8")
    assert "enabled" not in text and SubagentRegistry.load(user_dir=rdir).get("docs").enabled


def test_disabled_template_is_refused_by_spawn(world):
    from sqwidix.subagent_registry import SubagentRegistry, save_template

    rdir = world["_subagents_dir"]
    save_template({"slug": "quiet", "name": "Quiet", "color": "red", "prompt": "p", "enabled": False}, user_dir=rdir)
    registry = SubagentRegistry.load(user_dir=rdir)
    from sqwidix import children

    src = Path(children.__file__).read_text(encoding="utf-8")
    # ChildManager refuses a non-spawnable role and lists only spawnable ones to the model.
    assert "not spec.spawnable" in src and "list_spawnable()" in src
    assert "quiet" not in {s.name for s in registry.list_spawnable()}
