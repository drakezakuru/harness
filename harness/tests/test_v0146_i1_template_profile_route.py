"""0.1.4.6 I1: a subagent template whose `model` names an LLM profile runs on that profile's route.

Contract 3: the template `model` is `inherit` or a profile id (`[profiles.<id>]`). The profile is resolved
before the generic model-id factory, so the sidecar's `role_model` (which only knows model ids and falls
back to the main model for unknown ones) never receives a profile id. A per-invocation model still wins.
Mock model only: no network, no keys, temporary HOME.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_deps
from sqwidix.config import parse
from sqwidix.loop import run_task
from sqwidix.subagent_registry import (
    SubagentRegistry,
    save_template,
    template_profile_route,
)

BASE = {"slug": "scout", "name": "Scout", "description": "fast reader", "prompt": "Read quickly.",
        "color": "teal", "model": "fast-profile", "tools": ["read", "grep"], "inject_agents_md": False}
PROFILE = {"base_url": "http://127.0.0.1:9/v1", "model": "fast-model"}


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SubagentRegistry:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SQWIDIX_SUBAGENTS_DIR", raising=False)
    save_template(dict(BASE))
    return SubagentRegistry.load(user_dir=home / ".sqwidix" / "subagents")


def _config(tmp_path: Path):
    cfg = parse({
        "workspace": {"root": str(tmp_path / "work")},
        "session": {"dir": str(tmp_path / "sessions")},
        "profiles": {"fast-profile": dict(PROFILE)},
    })
    (tmp_path / "work").mkdir()
    return cfg


class _Child(FakeModel):
    def __init__(self) -> None:
        super().__init__([act("finish", summary="child done")])


def _run(cfg, registry, *, spawn_model: str | None = None, route_factory=None, role_factory=None):
    spawn = act("spawn", role="scout", goal="look around", **({"model": spawn_model} if spawn_model else {}))
    model = FakeModel([spawn, act("wait_children"), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), registry=registry,
                        role_model_factory=role_factory, route_model_factory=route_factory)
    return run_task(cfg, deps, "task", "s1")


def test_template_profile_route_resolution(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    route = template_profile_route(cfg, "fast-profile")
    assert route is not None and (route.base_url, route.model) == (PROFILE["base_url"], PROFILE["model"])
    assert template_profile_route(cfg, "inherit") is None
    assert template_profile_route(cfg, "  ") is None
    assert template_profile_route(cfg, "fast-model") is None  # a model id, not a profile
    assert template_profile_route(cfg, None) is None


def test_child_runs_on_the_profile_route_through_route_factory(tmp_path: Path, registry) -> None:
    cfg = _config(tmp_path)
    routes: list[tuple[str, str]] = []
    role_ids: list[str] = []

    def route_factory(route_cfg):
        routes.append((route_cfg.base_url, route_cfg.model))
        return _Child(), route_cfg

    def role_factory(model_id: str):
        role_ids.append(model_id)
        return _Child(), cfg.model

    report = _run(cfg, registry, route_factory=route_factory, role_factory=role_factory)

    assert report.stop_reason == "finish"
    assert routes == [(PROFILE["base_url"], PROFILE["model"])]
    assert role_ids == []  # the model-id factory never sees the profile id


def test_child_profile_route_without_route_factory_builds_the_profile_model(tmp_path, registry, monkeypatch) -> None:
    cfg = _config(tmp_path)
    import sqwidix.loop as loop_module

    built: list[str] = []

    def fake_build(route_cfg):
        built.append(route_cfg.model)
        return _Child()

    monkeypatch.setattr(loop_module, "build_profile_model", fake_build)
    role_ids: list[str] = []
    report = _run(cfg, registry, role_factory=lambda mid: (role_ids.append(mid), _Child(), cfg.model)[1:])
    assert report.stop_reason == "finish"
    assert built == [PROFILE["model"]]
    assert role_ids == []


def test_per_invocation_model_wins_over_the_template_profile(tmp_path: Path, registry) -> None:
    cfg = _config(tmp_path)
    routes: list[str] = []
    role_ids: list[str] = []
    report = _run(cfg, registry, spawn_model="child-model",
                  route_factory=lambda rc: (routes.append(rc.model), _Child(), rc)[1:],
                  role_factory=lambda mid: (role_ids.append(mid), _Child(), cfg.model)[1:])
    assert report.stop_reason == "finish"
    assert role_ids == ["child-model"]
    assert routes == []


def test_unknown_profile_keeps_the_model_id_factory(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SQWIDIX_SUBAGENTS_DIR", raising=False)
    save_template({**BASE, "model": "missing-profile"})
    registry = SubagentRegistry.load(user_dir=home / ".sqwidix" / "subagents")
    cfg = _config(tmp_path)
    role_ids: list[str] = []
    report = _run(cfg, registry, role_factory=lambda mid: (role_ids.append(mid), _Child(), cfg.model)[1:])
    assert report.stop_reason == "finish"
    # The factory is asked for the stored id and falls back the way it does for any unknown model id.
    assert role_ids == ["missing-profile"]
