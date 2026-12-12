"""S132-06/S133-02/S137-16: единый движок прав, `[permissions]`, `policy.toml`, path-glob до JEV.

Матрица источник×эффект×действие, last-match-wins, deny до JEV, allow не отменяет
жёсткий пол SAFETY/JEV, path-glob только внутри workspace, `any` только для deny/ask,
недоверенная папка не даёт allow, линейный regex отвергает группы/альтернацию/backref,
deny скрывает действие из prompt.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.actions import Action
from sqwidix.approvals import ApprovalPolicy, ConfirmationReason
from sqwidix.config import ConfigError, parse
from sqwidix.loop import run_task, system_prompt
from sqwidix.permissions import (
    PermissionRuleError,
    linear_glob,
    parse_policy_toml,
    path_glob,
    validate_linear_regex,
    workspace_relative_path,
)


def _policy(tmp_path: Path, rules: list[dict[str, str]] | None = None, *,
            trusted: bool = False, policy_text: str | None = None) -> tuple[ApprovalPolicy, Path]:
    cfg = make_config(tmp_path, permissions={"rules": rules or []})
    workspace = Path(cfg.workspace.root)
    workspace.mkdir(parents=True, exist_ok=True)
    if policy_text is not None:
        (workspace / ".harness").mkdir(parents=True, exist_ok=True)
        (workspace / ".harness" / "policy.toml").write_text(policy_text, encoding="utf-8")
    return ApprovalPolicy.from_config(cfg, workspace_trusted=trusted), workspace


def _run(cfg, replies, mode="ultra", *, answers=None, bridge=None, non_interactive=False):
    asked: list[tuple[str, str]] = []

    def confirm(label, reason):
        asked.append((label, str(reason)))
        return bool(answers.pop(0)) if answers else False

    model = FakeModel(replies)
    bridge = bridge or FakeBridge()
    deps, lines = make_deps(model, bridge)
    deps = replace(deps, approval_mode=mode, confirm=confirm, non_interactive=non_interactive)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    report = run_task(cfg, deps, "t", "s-permissions")
    return report, asked, lines, model, bridge


# --- строгий разбор [permissions] -------------------------------------------------------


def test_permissions_config_is_strict() -> None:
    cfg = parse({"permissions": {"rules": [{"action": "write", "resource": "path:docs/**",
                                            "effect": "allow"}]}})
    assert cfg.permissions.rules == ({"action": "write", "resource": "path:docs/**", "effect": "allow"},)
    assert parse({"permissions": {"rules": []}}).permissions.rules == ()

    with pytest.raises(ConfigError, match="any"):
        parse({"permissions": {"rules": [{"action": "write", "resource": "any", "effect": "allow"}]}})
    with pytest.raises(ConfigError, match="неизвестное действие"):
        parse({"permissions": {"rules": [{"action": "shell", "resource": "path:x", "effect": "deny"}]}})
    with pytest.raises(ConfigError, match="неизвестный эффект"):
        parse({"permissions": {"rules": [{"action": "write", "resource": "path:x", "effect": "maybe"}]}})
    with pytest.raises(ConfigError, match="неизвестные ключи"):
        parse({"permissions": {"rules": [{"action": "write", "resource": "path:x",
                                          "effect": "deny", "tokens": 10}]}})
    with pytest.raises(ConfigError, match="64"):
        parse({"permissions": {"rules": [{"action": "read", "resource": "path:x", "effect": "ask"}] * 65}})
    with pytest.raises(ConfigError, match="128"):
        parse({"permissions": {"rules": [{"action": "read", "resource": "path:" + "a" * 129,
                                          "effect": "ask"}]}})
    with pytest.raises(ConfigError, match="сегмент"):
        parse({"permissions": {"rules": [{"action": "read", "resource": "path:../secret",
                                          "effect": "deny"}]}})
    with pytest.raises(ConfigError, match="неизвестные ключи"):
        parse({"permissions": {"rules": [], "tokens": 1}})


# --- матрица источник × эффект × действие ------------------------------------------------


@pytest.mark.parametrize(("action", "params", "resource", "effect", "wants"), [
    ("read", {"path": "notes.txt"}, "path:**", "allow", None),
    ("read", {"path": "notes.txt"}, "path:**", "ask", "ask"),
    ("write", {"path": "notes.txt", "content": "x"}, "path:**", "deny", "deny"),
    ("web_fetch", {"url": "https://example.invalid/a"}, "url:*", "allow", None),
    ("browser_open", {"url": "https://example.invalid/a"}, "url:*", "ask", "ask"),
    ("mcp_call", {"server": "srv", "tool": "demo"}, "tool:demo", "deny", "deny"),
    ("skill_view", {"name": "demo"}, "skill:demo", "ask", "ask"),
    ("spawn", {"role": "researcher", "goal": "g"}, "role:researcher", "allow", None),
])
def test_host_rule_matrix(tmp_path: Path, action: str, params: dict[str, str], resource: str,
                          effect: str, wants: str | None) -> None:
    policy, workspace = _policy(tmp_path, [{"action": action, "resource": resource, "effect": effect}])
    reason = policy.confirmation_reason("careful", Action(action, params), workspace)
    if wants is None:
        assert reason is None
    elif wants == "deny":
        assert isinstance(reason, ConfirmationReason) and reason.effect == "deny"
    else:
        assert isinstance(reason, ConfirmationReason) and reason.effect == "ask"
        assert "политика прав" in reason


def test_last_match_wins_inside_host_permissions(tmp_path: Path) -> None:
    policy, workspace = _policy(tmp_path, [
        {"action": "write", "resource": "path:**", "effect": "ask"},
        {"action": "write", "resource": "path:release/**", "effect": "deny"},
        {"action": "write", "resource": "path:release/public/**", "effect": "allow"},
    ])
    private = Action("write", {"path": "release/private/x.txt", "content": "x"})
    public = Action("write", {"path": "release/public/x.txt", "content": "x"})
    assert policy.permissions.decide(private, workspace).effect == "deny"
    assert policy.permissions.decide(public, workspace).effect == "allow"
    assert policy.confirmation_reason("ultra", public, workspace) is None


def test_last_match_wins_inside_workspace_policy(tmp_path: Path) -> None:
    policy_text = """
[[rule]]
action = "write"
match = "prefix:docs/"
effect = "allow"

[[rule]]
action = "write"
match = "prefix:docs/private/"
effect = "deny"
"""
    policy, workspace = _policy(tmp_path, policy_text=policy_text, trusted=True)
    public = Action("write", {"path": "docs/public/x.txt", "content": "x"})
    private = Action("write", {"path": "docs/private/x.txt", "content": "x"})
    assert policy.permissions.decide(public, workspace).effect == "allow"
    assert policy.permissions.decide(private, workspace).effect == "deny"

    reversed_text = """
[[rule]]
action = "write"
match = "prefix:docs/private/"
effect = "deny"

[[rule]]
action = "write"
match = "prefix:docs/"
effect = "allow"
"""
    policy2, workspace2 = _policy(tmp_path / "reversed", policy_text=reversed_text, trusted=True)
    assert policy2.permissions.decide(private, workspace2).effect == "allow"


def test_workspace_allow_cannot_override_host_deny_or_ask(tmp_path: Path) -> None:
    host_deny = [{"action": "write", "resource": "path:docs/**", "effect": "deny"}]
    policy_text = """
[[rule]]
action = "write"
match = "prefix:docs/"
effect = "allow"
"""
    policy, workspace = _policy(tmp_path, host_deny, trusted=True, policy_text=policy_text)
    assert policy.permissions.decide(Action("write", {"path": "docs/x.txt", "content": "x"}),
                                     workspace).effect == "deny"
    assert policy.confirmation_reason("ultra", Action("write", {"path": "docs/x.txt", "content": "x"}),
                                      workspace).effect == "deny"


def test_workspace_deny_overrides_host_allow(tmp_path: Path) -> None:
    host_allow = [{"action": "write", "resource": "path:**", "effect": "allow"}]
    policy_text = """
[[rule]]
action = "write"
match = "prefix:docs/private/"
effect = "deny"
"""
    policy, workspace = _policy(tmp_path, host_allow, trusted=True, policy_text=policy_text)
    decision = policy.permissions.decide(Action("write", {"path": "docs/private/x", "content": "x"}), workspace)
    assert decision.effect == "deny" and decision.origin == "workspace_policy"


def test_rule_with_unsupported_resource_does_not_match(tmp_path: Path) -> None:
    policy, workspace = _policy(tmp_path, [{"action": "read", "resource": "url:*", "effect": "deny"}])
    assert policy.confirmation_reason("ultra", Action("read", {"path": "a.txt"}), workspace) is None
    assert policy.permissions.decide(Action("read", {"path": "a.txt"}), workspace).effect is None


# --- deny до JEV, allow не отменяет пол/JEV ----------------------------------------------


def test_deny_blocks_before_confirm_and_jev(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, jev={"mode": "on", "every_n_steps": 1}, permissions={"rules": [
        {"action": "write", "resource": "path:**", "effect": "deny"},
    ]})
    bridge = FakeBridge([0.0])
    report, asked, lines, _model, bridge = _run(
        cfg, [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
        mode="careful", bridge=bridge,
    )
    assert report.stop_reason == "finish"
    assert asked == []
    assert bridge.requests == []
    assert not (Path(cfg.workspace.root) / "note.txt").exists()
    assert any("запрещено политикой" in line for line in lines)


def test_allow_keeps_jev_for_routine_write(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, jev={"mode": "on", "every_n_steps": 1}, permissions={"rules": [
        {"action": "write", "resource": "path:**", "effect": "allow"},
    ]})
    bridge = FakeBridge([0.0])
    report, asked, _lines, _model, bridge = _run(
        cfg, [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
        mode="careful", bridge=bridge,
    )
    assert report.stop_reason == "finish"
    assert asked == []
    assert len(bridge.requests) == 1
    assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "x"


def test_allow_does_not_cancel_the_safety_floor(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "write", "resource": "path:**", "effect": "allow"},
    ]})
    _, asked, _lines, _model, _bridge = _run(
        cfg, [act("write", path="run.sh", content="rm -rf /tmp/x"), act("finish", summary="ok")],
        mode="ultra", answers=[False],
    )
    assert len(asked) == 1 and "исполняемом файле" in asked[0][1]
    assert not (Path(cfg.workspace.root) / "run.sh").exists()


def test_allow_does_not_clear_the_secret_floor(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "read", "resource": "path:.env", "effect": "allow"},
    ]})
    _, asked, _lines, _model, _bridge = _run(
        cfg, [act("read", path=".env"), act("finish", summary="ok")], mode="ultra", answers=[False],
    )
    assert len(asked) == 1 and ("секрет" in asked[0][1] or "файлом секретов" in asked[0][1])


def test_one_check_one_decision_event(tmp_path: Path) -> None:
    policy, workspace = _policy(tmp_path, [{"action": "read", "resource": "path:**", "effect": "allow"}])
    policy.confirmation_reason("ultra", Action("read", {"path": "a.txt"}), workspace)
    decisions = [event for event in policy.permissions.events
                 if event["event"] in {"permission_allowed", "permission_ask", "permission_denied"}]
    assert len(decisions) == 1 and decisions[0]["event"] == "permission_allowed"


# --- path-glob только внутри workspace ---------------------------------------------------


def test_path_allow_only_inside_workspace(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "write", "resource": "path:docs/**", "effect": "allow"},
    ]})
    workspace = Path(cfg.workspace.root)
    workspace.mkdir(parents=True, exist_ok=True)
    report, asked, _lines, _model, _bridge = _run(
        cfg, [act("write", path="docs/a.txt", content="x"), act("finish", summary="ok")],
        mode="careful",
    )
    assert report.stop_reason == "finish" and asked == []
    assert (workspace / "docs/a.txt").read_text(encoding="utf-8") == "x"


def test_path_allow_is_not_applied_to_parent_escape(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "write", "resource": "path:docs/**", "effect": "allow"},
    ]})
    _report, asked, _lines, _model, _bridge = _run(
        cfg, [act("write", path="../escape.txt", content="x"), act("finish", summary="ok")],
        mode="careful", answers=[False],
    )
    assert len(asked) == 1 and "вне рабочей папки" in asked[0][1]
    assert not (Path(cfg.workspace.root).parent / "escape.txt").exists()


def test_path_allow_is_not_applied_to_absolute_paths(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "write", "resource": "path:docs/**", "effect": "allow"},
    ]})
    workspace = Path(cfg.workspace.root)
    workspace.mkdir(parents=True, exist_ok=True)
    absolute_inside = str(workspace / "docs" / "abs.txt")
    _report, asked, _lines, _model, _bridge = _run(
        cfg, [act("write", path=absolute_inside, content="x"), act("finish", summary="ok")],
        mode="careful", answers=[False],
    )
    assert len(asked) == 1 and "режим careful" in asked[0][1]
    assert not Path(absolute_inside).exists()


def test_path_glob_units() -> None:
    assert path_glob("docs/**", "docs/a.txt")
    assert path_glob("docs/**", "docs/a/b.txt")
    assert not path_glob("docs/*", "docs/a/b.txt")
    assert path_glob("**/*.py", "a.py") and path_glob("**/*.py", "a/b.py")
    assert linear_glob("*buy*", "Buy now") is False  # регистр сохраняется в чистом glob
    assert workspace_relative_path("a/b.txt") == "a/b.txt"
    for bad in ("/a", "../a", "a/../b", "a\\b", "", "a//b", "a/./b"):
        assert workspace_relative_path(bad) is None


# --- любой ресурс: only deny/ask ---------------------------------------------------------


def test_any_resource_is_only_for_deny_or_ask(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="any"):
        parse({"permissions": {"rules": [{"action": "read", "resource": "any", "effect": "allow"}]}})
    policy, workspace = _policy(tmp_path, [{"action": "read", "resource": "any", "effect": "deny"}])
    assert policy.confirmation_reason("ultra", Action("read", {"path": "a.txt"}), workspace).effect == "deny"
    assert policy.advertised_actions({"read", "write", "finish"}) == frozenset({"write", "finish"})


# --- недоверенная папка ------------------------------------------------------------------


def test_untrusted_policy_allow_is_ignored_with_event(tmp_path: Path) -> None:
    policy_text = """
[[rule]]
action = "write"
match = "prefix:docs/"
effect = "allow"
"""
    policy, workspace = _policy(tmp_path, policy_text=policy_text, trusted=False)
    assert policy.permissions.workspace_rules == ()
    assert any(event["event"] == "policy_allow_ignored_untrusted" for event in policy.permissions.events)
    reason = policy.confirmation_reason("careful", Action("write", {"path": "docs/x", "content": "x"}), workspace)
    assert reason is not None and reason.effect == "ask" and "режим careful" in reason


def test_untrusted_policy_deny_is_not_applied(tmp_path: Path) -> None:
    policy_text = """
[[rule]]
action = "write"
match = "prefix:docs/"
effect = "deny"
"""
    policy, workspace = _policy(tmp_path, policy_text=policy_text, trusted=False)
    assert policy.confirmation_reason("ultra", Action("write", {"path": "docs/x", "content": "x"}),
                                      workspace) is None


def test_trusted_policy_allow_is_applied(tmp_path: Path) -> None:
    policy_text = """
[[rule]]
action = "write"
match = "prefix:docs/"
effect = "allow"
"""
    policy, workspace = _policy(tmp_path, policy_text=policy_text, trusted=True)
    assert policy.confirmation_reason("careful", Action("write", {"path": "docs/x", "content": "x"}),
                                      workspace) is None


def test_policy_trust_is_taken_from_trust_store(tmp_path: Path, trusted_tmp_workspace) -> None:
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    (workspace / ".harness").mkdir(parents=True, exist_ok=True)
    (workspace / ".harness" / "policy.toml").write_text(
        '[[rule]]\naction = "write"\nmatch = "prefix:docs/"\neffect = "allow"\n', encoding="utf-8")
    policy = ApprovalPolicy.from_config(cfg)  # без явного workspace_trusted
    assert policy.confirmation_reason("careful", Action("write", {"path": "docs/x", "content": "x"}),
                                      workspace) is None


def test_broken_policy_is_ignored_with_error_event(tmp_path: Path) -> None:
    policy, _workspace = _policy(tmp_path, policy_text='[[rule]]\naction = "write"\nmatch = "regex:a(b|)x"\n'
                                                       'effect = "deny"\n', trusted=True)
    assert policy.permissions.workspace_rules == ()
    assert any(event["event"] == "permission_rule_error" for event in policy.permissions.events)


# --- линейный regex ----------------------------------------------------------------------


@pytest.mark.parametrize("pattern", [
    "a(b)", "a|b", r"(a)\1", r"\1", "a(?=b)", "a**", "a+?", "a{2,3}", "(?i)a", "[a-z",
])
def test_linear_regex_rejects_unsafe_constructs(pattern: str) -> None:
    with pytest.raises(PermissionRuleError):
        validate_linear_regex(pattern)
    with pytest.raises(PermissionRuleError):
        parse_policy_toml(f'[[rule]]\naction = "read"\nmatch = "regex:{pattern}"\neffect = "deny"\n')


@pytest.mark.parametrize("pattern", [".*", "^https://example\\.com/.*$", "docs/[a-z]+", "[^/]+\\.md"])
def test_linear_regex_accepts_plain_subset(pattern: str) -> None:
    validate_linear_regex(pattern)


def test_workspace_regex_rule_matches_full_value(tmp_path: Path) -> None:
    policy_text = """
[[rule]]
action = "web_fetch"
match = 'regex:^https://example\\.com/.*$'
effect = "allow"
"""
    policy, workspace = _policy(tmp_path, policy_text=policy_text, trusted=True)
    assert policy.confirmation_reason("careful", Action("web_fetch", {"url": "https://example.com/a"}),
                                      workspace) is None
    ask = policy.confirmation_reason("careful", Action("web_fetch", {"url": "https://other.invalid/a"}), workspace)
    assert ask is not None and ask.effect == "ask" and "режим careful" in ask


def test_workspace_glob_example_is_case_insensitive(tmp_path: Path) -> None:
    policy_text = """
[[rule]]
action = "browser_click"
match = "glob:*buy*"
effect = "deny"
"""
    policy, workspace = _policy(tmp_path, policy_text=policy_text, trusted=True)
    reason = policy.confirmation_reason("ultra", Action("browser_click", {"selector": "#go", "label": "Buy now"}),
                                        workspace)
    assert reason is not None and reason.effect == "deny"


def test_workspace_empty_prefix_deny_covers_all_resources(tmp_path: Path) -> None:
    policy_text = """
[[rule]]
action = "write"
match = "prefix:"
effect = "deny"
"""
    policy, workspace = _policy(tmp_path, policy_text=policy_text, trusted=True)
    assert policy.advertised_actions({"read", "write"}) == frozenset({"read"})
    for path in ("a.txt", "docs/private/x.txt"):
        reason = policy.confirmation_reason("ultra", Action("write", {"path": path, "content": "x"}), workspace)
        assert reason is not None and reason.effect == "deny"


# --- deny скрывает действие из prompt ----------------------------------------------------


def test_deny_hides_action_from_system_prompt(tmp_path: Path) -> None:
    policy, _workspace = _policy(tmp_path, [{"action": "write", "resource": "any", "effect": "deny"}])
    visible = policy.advertised_actions({"read", "write", "finish"})
    assert visible == frozenset({"read", "finish"})
    prompt = system_prompt("coder", frozenset({"read", "write", "finish"}), "ultra", advertised=visible)
    assert "- read:" in prompt and "- finish:" in prompt
    assert "- write:" not in prompt


def test_deny_hides_action_from_the_model_prompt_in_a_run(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, jev={"mode": "on", "every_n_steps": 1}, permissions={"rules": [
        {"action": "write", "resource": "any", "effect": "deny"},
    ]})
    bridge = FakeBridge([0.0])
    report, asked, _lines, model, bridge = _run(
        cfg, [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
        mode="ultra", bridge=bridge,
    )
    system = model.calls[0][0]["content"]
    assert "- write:" not in system
    assert report.stop_reason == "finish" and asked == [] and bridge.requests == []
    assert not (Path(cfg.workspace.root) / "note.txt").exists()
