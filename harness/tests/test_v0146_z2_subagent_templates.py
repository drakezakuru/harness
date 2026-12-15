"""0.1.4.6 Z2 (W046-14, contract 3): subagent templates in `subagent_registry` and `sqwidix subagents`."""

from __future__ import annotations

import io
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from sqwidix.cli import main as cli_main
from sqwidix.subagent_registry import (
    SUBAGENT_COLORS,
    SubagentRegistry,
    TemplateError,
    color_for_role,
    default_registry,
    delete_template,
    get_template,
    list_templates,
    parse_role_markdown,
    save_template,
    user_subagents_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_ROLES_DIR = REPO_ROOT / "roles" / "local"
BASE = {"slug": "docs-writer", "name": "Docs writer", "description": "пишет доки", "prompt": "Читай доки.",
        "color": "violet", "model": "inherit", "tools": ["read", "grep"], "inject_agents_md": True}


@pytest.fixture
def user_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SQWIDIX_SUBAGENTS_DIR", raising=False)
    return home / ".sqwidix" / "subagents"


def test_user_dir_comes_from_home_or_override(tmp_path: Path) -> None:
    assert user_subagents_dir({"HOME": str(tmp_path)}) == tmp_path / ".sqwidix" / "subagents"
    assert user_subagents_dir({"HOME": str(tmp_path), "SQWIDIX_SUBAGENTS_DIR": str(tmp_path / "x")}) == tmp_path / "x"


def test_save_writes_private_file_and_round_trips(user_dir: Path) -> None:
    saved = save_template(dict(BASE))
    assert saved["slug"] == "docs-writer" and saved["source"] == "user" and saved["editable"] is True
    assert saved["color"] == "violet" and saved["model"] == "inherit" and saved["inject_agents_md"] is True
    assert [t["name"] for t in saved["tools"]] == ["grep", "read"]
    path = user_dir / "docs-writer.md"
    assert stat.S_IMODE(os.stat(user_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    meta, body = parse_role_markdown(path.read_text(encoding="utf-8"))
    assert meta["color"] == "violet" and meta["model"] == "inherit" and meta["inject_agents_md"] is True
    assert body == "Читай доки."
    shown = get_template("docs-writer")
    assert shown["prompt"] == "Читай доки." and shown["description"] == "пишет доки"
    # Overwrite keeps one file; profile id is accepted as the model.
    save_template({**BASE, "model": "fast-profile", "color": "teal"})
    assert get_template("docs-writer")["model"] == "fast-profile"
    assert sorted(p.name for p in user_dir.iterdir()) == ["docs-writer.md"]


def test_list_puts_user_templates_first_and_marks_source(user_dir: Path) -> None:
    save_template(dict(BASE))
    items = list_templates()
    assert items[0]["slug"] == "docs-writer" and items[0]["source"] == "user"
    builtin = {i["slug"]: i for i in items[1:]}
    assert all(i["source"] == "builtin" and i["editable"] is False for i in builtin.values())
    assert {"researcher", "reviewer", "coder"} <= set(builtin)
    assert "lead" not in builtin and "arbiter" not in builtin
    assert builtin["researcher"]["color"] == color_for_role("researcher")
    assert all(i["color"] in SUBAGENT_COLORS for i in items)
    risky = {t["name"]: t["risk"] for t in builtin["coder"]["tools"]}
    assert risky["write"] == "write" and risky["web_fetch"] == "network" and risky["read"] is None


@pytest.mark.parametrize("patch, needle", [
    ({"slug": "Bad Slug"}, "slug"),
    ({"slug": "../x"}, "slug"),
    ({"color": "black"}, "color"),
    ({"model": "bad model id"}, "model"),
    ({"tools": ["read", "rm_rf"]}, "rm_rf"),
    ({"tools": "read"}, "tools"),
    ({"read_only": False, "tools": ["write", "made_up"]}, "made_up"),
    ({"prompt": "   "}, "prompt"),
    ({"inject_agents_md": "yes"}, "inject_agents_md"),
    ({"unknown": 1}, "unknown"),
    ({"slug": "lead"}, "protected"),
    ({"slug": "arbiter", "overrides_builtin": True}, "protected"),
    ({"slug": "researcher"}, "overrides_builtin"),
    ({"slug": "fresh-name", "overrides_builtin": True}, "no built-in"),
    ({"slug": "reviewer", "overrides_builtin": True, "read_only": False, "tools": ["read", "write"]}, "read-only"),
])
def test_save_is_fail_closed(user_dir: Path, patch: dict[str, Any], needle: str) -> None:
    with pytest.raises(TemplateError, match=needle):
        save_template({**BASE, **patch})
    assert not user_dir.exists() or list(user_dir.iterdir()) == []


def test_save_rejects_non_object() -> None:
    with pytest.raises(TemplateError):
        save_template(["not", "an", "object"])


def test_explicit_override_of_builtin(user_dir: Path) -> None:
    save_template({**BASE, "slug": "researcher", "overrides_builtin": True, "color": "red"})
    registry = default_registry()
    spec = registry.get("researcher")
    assert spec.origin == "user" and spec.color == "red" and spec.read_only
    items = list_templates()
    assert [i["slug"] for i in items].count("researcher") == 1
    # A hand-written file without the flag does not replace the built-in role.
    (user_dir / "coder.md").write_text("---\nname: coder\nlicense: MIT\n---\nтихая подмена\n", encoding="utf-8")
    registry = SubagentRegistry.load(user_dir=user_dir)
    assert registry.get("coder").origin == "builtin"
    assert any("coder.md" in e for e in registry.errors)


def test_delete_only_user_templates(user_dir: Path) -> None:
    save_template(dict(BASE))
    assert delete_template("docs-writer") is True
    assert delete_template("docs-writer") is False
    with pytest.raises(TemplateError, match="built-in"):
        delete_template("researcher")
    with pytest.raises(TemplateError):
        delete_template("../etc")
    assert (LOCAL_ROLES_DIR / "reviewer.md").is_file()


def test_old_roles_without_new_fields_read_as_before(user_dir: Path) -> None:
    registry = SubagentRegistry.load()
    reviewer = registry.get("reviewer")
    assert reviewer.color is None and reviewer.model is None and reviewer.inject_agents_md is False
    assert reviewer.origin == "builtin" and reviewer.read_only
    assert registry.get("researcher").builtin is True
    # Workspace roles keep loading from .harness/roles and are tagged as workspace.
    ws = user_dir.parent / "ws"
    (ws / ".harness" / "roles").mkdir(parents=True)
    (ws / ".harness" / "roles" / "ws-role.md").write_text(
        "---\nname: ws-role\nlicense: MIT\nread_only: true\n---\nроль проекта\n", encoding="utf-8")
    spec = default_registry(ws).get("ws-role")
    assert spec.origin == "workspace" and spec.color is None


def test_broken_user_template_is_skipped_not_fatal(user_dir: Path) -> None:
    user_dir.mkdir(parents=True)
    (user_dir / "broken.md").write_text("no frontmatter", encoding="utf-8")
    (user_dir / "badcolor.md").write_text("---\nname: badcolor\nlicense: MIT\ncolor: black\n---\nx\n",
                                          encoding="utf-8")
    registry = default_registry()
    assert not registry.has("broken") and not registry.has("badcolor")
    assert len(registry.errors) == 2 and registry.has("researcher")


def test_symlinked_user_dir_is_ignored_and_refused(user_dir: Path, tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "evil.md").write_text("---\nname: evil\nlicense: MIT\n---\nx\n", encoding="utf-8")
    user_dir.parent.mkdir(parents=True)
    user_dir.symlink_to(real)
    assert not default_registry().has("evil")
    with pytest.raises(TemplateError, match="symlink"):
        save_template(dict(BASE))


def _cli(argv: list[str], stdin: str = "") -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli_main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_cli_subagents_list_show_save_delete(user_dir: Path) -> None:
    code, out, _ = _cli(["subagents", "save", "--json"], json.dumps(BASE, ensure_ascii=False))
    assert code == 0 and json.loads(out)["subagent"]["slug"] == "docs-writer"
    code, out, _ = _cli(["subagents", "list", "--json"])
    payload = json.loads(out)
    assert code == 0 and payload["subagents"][0]["slug"] == "docs-writer"
    assert payload["colors"] == list(SUBAGENT_COLORS)
    assert {"name": "write", "risk": "write"} in payload["tools"]
    assert str(user_dir.parent.parent) not in out  # no absolute user paths in the JSON
    code, out, _ = _cli(["subagents", "show", "docs-writer", "--json"])
    assert code == 0 and json.loads(out)["subagent"]["prompt"] == "Читай доки."
    code, out, _ = _cli(["subagents", "list"])
    assert code == 0 and out.splitlines()[0].startswith("docs-writer")
    code, out, _ = _cli(["subagents", "delete", "researcher", "--json"])
    assert code == 2 and json.loads(out)["error"] == "subagent_template"
    code, out, _ = _cli(["subagents", "save", "--json"], "{not json")
    assert code == 2
    code, out, _ = _cli(["subagents", "delete", "docs-writer", "--json"])
    assert code == 0 and json.loads(out)["result"] == "removed"
    assert not (user_dir / "docs-writer.md").exists()
