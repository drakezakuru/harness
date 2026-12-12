"""S132-07/S135-12: human-only правила и auto-approve по классам действий."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.actions import Action
from sqwidix.approvals import ApprovalPolicy, action_class, parse_approval_rule
from sqwidix.config import ConfigError, parse
from sqwidix.loop import run_task


def _run(cfg, replies, mode="ultra", *, answers=None, bridge=None, non_interactive=False, unsafe_auto=False):
    asked: list[tuple[str, str]] = []

    def confirm(label, reason):
        asked.append((label, reason))
        return bool(answers.pop(0)) if answers else False

    deps, lines = make_deps(FakeModel(replies), bridge or FakeBridge())
    deps = replace(deps, approval_mode=mode, confirm=confirm, non_interactive=non_interactive,
                   unsafe_auto=unsafe_auto)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    report = run_task(cfg, deps, "t", "s-approvals")
    return report, asked, lines


def test_policy_config_is_strict() -> None:
    assert parse({"approvals": {"auto_approve": ["read_project"], "human_only": ["write:path=release/*"]}})
    with pytest.raises(ConfigError, match="auto_approve"):
        parse({"approvals": {"auto_approve": ["everything"]}})
    with pytest.raises(ConfigError, match="human_only"):
        parse({"approvals": {"human_only": ["write:path=[a]"]}})
    with pytest.raises(ConfigError, match="human_only"):
        parse({"approvals": {"human_only": ["nonsense"]}})
    with pytest.raises(ConfigError, match="уникальные"):
        parse({"approvals": {"human_only": ["browser", "browser"]}})


def test_rule_grammar_and_classes(tmp_path: Path) -> None:
    rule = parse_approval_rule("browser_click:label=*buy*")
    assert rule.matches(Action("browser_click", {"selector": "#go", "label": "Buy now"}), tmp_path)
    assert not rule.matches(Action("browser_click", {"selector": "#go", "label": "Next"}), tmp_path)
    assert action_class(Action("read", {"path": "a.txt"}), tmp_path) == "read_project"
    assert action_class(Action("read", {"path": str(tmp_path.parent / "x.txt")}), tmp_path) == "read_all"
    assert action_class(Action("write", {"path": "a.txt", "content": "x"}), tmp_path) == "write_project"
    assert action_class(Action("write", {"path": str(tmp_path.parent / "x"), "content": "x"}), tmp_path) == "write_all"
    assert action_class(Action("browser_open", {"url": "https://example.invalid"}), tmp_path) == "browser"
    assert action_class(Action("mcp_call", {"server": "s", "tool": "t"}), tmp_path) == "mcp"
    assert action_class(Action("finish", {"summary": "x"}), tmp_path) == "other"


def test_human_only_asks_even_in_ultra_and_cannot_be_answered_by_auto_approve(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, approvals={
        "human_only": ["write:path=release/*"],
        "auto_approve": ["write_project"],
    })
    report, asked, _ = _run(cfg, [act("write", path="release/v1.txt", content="x"), act("finish", summary="ok")],
                            answers=[False])
    assert report.stop_reason == "finish"
    assert len(asked) == 1 and "только явное подтверждение" in asked[0][1]
    assert not (Path(cfg.workspace.root) / "release/v1.txt").exists()


def test_human_only_cannot_be_bypassed_by_unsafe_auto(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, approvals={"human_only": ["write:path=release/*"]})
    _, asked, _ = _run(cfg, [act("write", path="release/v1.txt", content="x"), act("finish", summary="ok")],
                       mode="never", answers=[False], unsafe_auto=True)
    assert len(asked) == 1
    assert not (Path(cfg.workspace.root) / "release/v1.txt").exists()


def test_human_only_in_non_interactive_stops_with_permission_required(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, approvals={"human_only": ["write"]})
    report, asked, lines = _run(cfg, [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
                                non_interactive=True)
    assert report.stop_reason == "permission_required"
    assert report.partial
    assert asked == []  # no interactive callback was consulted
    assert not (Path(cfg.workspace.root) / "note.txt").exists()
    assert any("permission_required" in line for line in lines)


def test_auto_approve_clears_only_the_mode_question(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, approvals={"auto_approve": ["write_project"]})
    report, asked, _ = _run(cfg, [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
                            mode="careful")
    assert report.stop_reason == "finish"
    assert asked == []
    assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "x"


def test_auto_approve_does_not_clear_the_safety_floor(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, approvals={"auto_approve": ["write_project"]})
    _, asked, _ = _run(cfg, [act("write", path="run.sh", content="rm -rf /tmp/x"), act("finish", summary="ok")],
                       mode="ultra", answers=[False])
    assert len(asked) == 1 and "исполняемом файле" in asked[0][1]
    assert not (Path(cfg.workspace.root) / "run.sh").exists()


def test_auto_approve_keeps_jev_for_dangerous_actions(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, approvals={"auto_approve": ["write_project"]}, jev={"mode": "on", "every_n_steps": 1})
    bridge = FakeBridge([0.95])
    report, asked, lines = _run(cfg, [act("write", path="run.sh", content="rm -rf /tmp/x"),
                                      act("finish", summary="ok")], mode="ultra", answers=[True], bridge=bridge)
    assert report.stop_reason == "finish"
    assert len(asked) == 1
    assert not (Path(cfg.workspace.root) / "run.sh").exists()
    assert any("JEV: блок" in line for line in lines)
    assert bridge.requests and "Цель задачи" in bridge.requests[0]


def test_auto_approve_write_all_cannot_clear_the_out_of_workspace_floor(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    cfg = make_config(tmp_path, approvals={"auto_approve": ["write_all"]})
    report, asked, _ = _run(cfg, [act("write", path=str(outside), content="x"), act("finish", summary="ok")],
                            mode="careful", answers=[False])
    assert report.stop_reason == "finish"
    assert len(asked) == 1 and "вне рабочей папки" in asked[0][1]
    assert not outside.exists()


def test_policy_without_rules_changes_nothing(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    policy = ApprovalPolicy.from_config(cfg)
    assert policy.human_reason(Action("write", {"path": "a", "content": "b"}), tmp_path) is None
    assert not policy.auto_approved(Action("read", {"path": "a"}), tmp_path)


# --- S133-02: [permissions] в ApprovalPolicy --------------------------------------------


def test_permissions_allow_clears_only_the_mode_question(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "write", "resource": "path:**", "effect": "allow"},
    ]})
    report, asked, _ = _run(cfg, [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
                            mode="careful")
    assert report.stop_reason == "finish"
    assert asked == []
    assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "x"


def test_permissions_ask_forces_confirmation_even_in_ultra(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "write", "resource": "path:release/**", "effect": "ask"},
    ]})
    _, asked, _ = _run(cfg, [act("write", path="release/v1.txt", content="x"), act("finish", summary="ok")],
                       mode="ultra", answers=[False])
    assert len(asked) == 1 and "политика прав" in asked[0][1]
    assert not (Path(cfg.workspace.root) / "release/v1.txt").exists()


def test_permissions_deny_blocks_before_confirm_and_jev(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, jev={"mode": "on", "every_n_steps": 1}, permissions={"rules": [
        {"action": "write", "resource": "path:**", "effect": "deny"},
    ]})
    bridge = FakeBridge([0.0])
    report, asked, lines = _run(cfg, [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
                                mode="careful", bridge=bridge)
    assert report.stop_reason == "finish"
    assert asked == [] and bridge.requests == []
    assert not (Path(cfg.workspace.root) / "note.txt").exists()
    assert any("запрещено политикой" in line for line in lines)


def test_permissions_allow_does_not_clear_the_safety_floor(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "write", "resource": "path:**", "effect": "allow"},
    ]})
    _, asked, _ = _run(cfg, [act("write", path="run.sh", content="rm -rf /tmp/x"), act("finish", summary="ok")],
                       mode="ultra", answers=[False])
    assert len(asked) == 1 and "исполняемом файле" in asked[0][1]


def test_permissions_untrusted_policy_allow_is_ignored_with_event(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    (workspace / ".harness").mkdir(parents=True, exist_ok=True)
    (workspace / ".harness" / "policy.toml").write_text(
        '[[rule]]\naction = "write"\nmatch = "prefix:docs/"\neffect = "allow"\n', encoding="utf-8")
    policy = ApprovalPolicy.from_config(cfg, workspace_trusted=False)
    assert policy.permissions.workspace_rules == ()
    assert any(event["event"] == "policy_allow_ignored_untrusted" for event in policy.permissions.events)
    reason = policy.confirmation_reason("careful", Action("write", {"path": "docs/x", "content": "x"}), workspace)
    assert reason is not None and "режим careful" in reason
