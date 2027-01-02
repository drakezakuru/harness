"""P024: automatic light routing is optional, read-only and complexity-aware."""

import json
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.loop import run_task
from sqwidix.model import ModelUnavailable


def config(tmp_path):
    cfg = make_config(tmp_path, model={"model": "main-fixture", "mini": {
        "base_url": "http://127.0.0.1:1/v1", "model": "light-fixture"}})
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    (workspace / "input.txt").write_text("fixture proof\n")
    return cfg


def rows(cfg, session):
    return [json.loads(line) for line in (Path(cfg.session.dir) / session / "session.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("role,goal", [
    ("researcher", "Review the concurrent algorithm and architecture"),
    ("coder", "Fix a typo in a comment"),
])
def test_complex_or_writable_children_do_not_automatically_use_the_light_model(tmp_path, role, goal):
    cfg = config(tmp_path)
    main = FakeModel([act("spawn", role=role, goal=goal), act("wait_children"),
                      act("finish", summary="Main-route child completed"), act("finish", summary="Receipt collected")])
    light = FakeModel([act("finish", summary="Wrong light route")])
    deps, _ = make_deps(main, FakeBridge(), mini_model=light)
    report = run_task(cfg, deps, "Inspect fixture", "strong-child")
    assert light.calls == [], "a role label or a typo keyword is not a cheap read-only task"
    assert len(main.calls) == 4 and report.stop_reason == "finish"


def test_short_read_only_child_uses_the_optional_light_route_and_records_why(tmp_path):
    cfg = config(tmp_path)
    main = FakeModel([act("spawn", role="researcher", goal="Locate input.txt"), act("wait_children"),
                      act("finish", summary="Reader receipt collected")])
    light = FakeModel([act("read", path="input.txt"), act("finish", summary="Found fixture proof")])
    events = []
    deps, _ = make_deps(main, FakeBridge(), mini_model=light, child_observer=lambda name, payload: events.append((name, payload)))
    report = run_task(cfg, deps, "Inspect fixture", "light-child")
    assert len(main.calls) == 3 and len(light.calls) == 2 and not report.partial
    selected = [row for row in rows(cfg, "light-child") if row.get("kind") == "model_route" and row.get("agent") == "root.1"]
    assert any(row.get("route") == "mini" and row.get("model") == "light-fixture"
               and row.get("reason") == "inexpensive_read_only" for row in selected)
    assert next(payload for name, payload in events if name == "child_spawned")["model"] == "light-fixture"


def test_light_failure_returns_a_named_partial_receipt_to_the_main_without_replay(tmp_path):
    cfg = config(tmp_path)
    main = FakeModel([act("spawn", role="researcher", goal="Locate input.txt"), act("wait_children"),
                      act("read", path="input.txt"), act("finish", summary="Main read completed")])
    light = FakeModel([ModelUnavailable(usage_uncertain=False, kind="access_denied", status=401, model="light-fixture")])
    deps, _ = make_deps(main, FakeBridge(), mini_model=light)
    report = run_task(cfg, deps, "Inspect fixture", "light-failed")
    assert len(light.calls) == 1 and len(main.calls) == 4
    observation = main.calls[2][-1]["content"]
    assert "[partial]" in observation and "light-fixture" in observation
    assert "return_to_main" in observation
    assert "fixture proof" in main.calls[-1][-1]["content"]
    assert report.stop_reason == "finish" and not report.partial


def test_explicit_child_model_precedes_optional_light_selection(tmp_path):
    cfg = config(tmp_path)
    main = FakeModel([act("spawn", role="researcher", goal="Locate input.txt", model="owner-selected"),
                      act("wait_children"), act("finish", summary="Explicit reader collected")])
    light = FakeModel([])
    explicit = FakeModel([act("finish", summary="Explicit route")])
    selections = []

    def choose(model):
        selections.append(model)
        return explicit, cfg.model

    deps, _ = make_deps(main, FakeBridge(), mini_model=light, role_model_factory=choose)
    report = run_task(cfg, deps, "Inspect fixture", "explicit-reader")
    assert selections == ["owner-selected"] and not light.calls
    assert len(explicit.calls) == 1 and report.stop_reason == "finish"


def test_unclassified_read_only_role_does_not_claim_writable_main_reason(tmp_path):
    from dataclasses import replace
    from sqwidix.subagent_registry import SubagentRegistry, default_registry

    cfg = config(tmp_path)
    builtins = default_registry(Path(cfg.workspace.root))
    reader = replace(builtins.get("researcher"), name="reader", title="Reader", tools=frozenset({"read", "finish"}))
    registry = SubagentRegistry({"lead": builtins.get("lead"), "reader": reader})
    main = FakeModel([act("spawn", role="reader", goal="Locate input.txt"), act("wait_children"),
                      act("finish", summary="Reader done"), act("finish", summary="Receipt collected")])
    light = FakeModel([])
    deps, _ = make_deps(main, FakeBridge(), mini_model=light, registry=registry)
    report = run_task(cfg, deps, "Inspect fixture", "unclassified-reader")
    assert report.stop_reason == "finish" and not light.calls
    route = next(row for row in rows(cfg, "unclassified-reader") if row.get("kind") == "model_route" and row["agent"] == "root.1")
    assert route["reason"] == "main_for_unclassified_task"
