"""S134-04: LLM-профили — строгий конфиг, probe бэкендом, `/model <profile>`, действие `switch_llm`."""

from __future__ import annotations

import http.server
import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.config import Config, ConfigError, ModelConfig, SessionConfig, WorkspaceConfig, parse
from sqwidix.config_dump import config_to_dict, dump_toml
from sqwidix.llm_profiles import (
    ProfileError,
    SwitchResult,
    describe_profiles,
    probe_profile,
    resolve_profile,
    switch_profile,
)
from sqwidix.loop import Deps, resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.session import Session, SessionError
from sqwidix.tui import LocalOfflineSwarmdeckClient
from sqwidix.tui.chat_repl import ChatReplState, _handle_slash


class _CatalogHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 — stdlib handler API
        if self.path.endswith("/models"):
            ids = getattr(self.server, "model_ids", [])
            body = json.dumps({"object": "list", "data": [{"id": model} for model in ids]}).encode()
            self.send_response(200)
        else:
            body = b"{}"
            self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture
def catalog_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CatalogHandler)
    server.model_ids = ["picked-model"]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _route(port: int, model: str = "picked-model") -> ModelConfig:
    return ModelConfig(base_url=f"http://127.0.0.1:{port}/v1", model=model)


def test_profiles_are_a_strict_config_section_and_dump_roundtrips(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, profiles={"work": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}})
    assert set(cfg.model_profiles) == {"work"}
    assert parse(config_to_dict(cfg)).model_profiles["work"].model == "m"
    assert "work = {" in dump_toml(cfg)

    with pytest.raises(ConfigError, match="profiles"):
        parse({"profiles": {"bad name": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}}})
    with pytest.raises(ConfigError, match="неизвестные ключи"):
        parse({"profiles": {"work": {"base_url": "http://127.0.0.1:9/v1", "model": "m", "bogus": 1}}})
    with pytest.raises(ConfigError, match="base_url"):
        parse({"profiles": {"work": {"model": "m"}}})
    with pytest.raises(ConfigError, match="HTTP\\(S\\)"):
        parse({"profiles": {"work": {"base_url": "ftp://127.0.0.1/v1", "model": "m"}}})


def test_resolve_and_describe_profiles() -> None:
    cfg = parse({"profiles": {"work": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}}})
    assert resolve_profile(cfg, "work").model == "m"
    with pytest.raises(ProfileError, match="work"):
        resolve_profile(cfg, "missing")
    assert "work →" in describe_profiles(cfg)


def test_probe_profile_accepts_a_listed_model(catalog_server: object) -> None:
    ok, detail = probe_profile(_route(catalog_server.server_address[1]), timeout=3)
    assert ok, detail
    assert "picked-model" in detail


def test_probe_profile_rejects_a_model_absent_from_the_catalog(catalog_server: object) -> None:
    ok, detail = probe_profile(_route(catalog_server.server_address[1], "absent"), timeout=3)
    assert not ok
    assert "отсутствует" in detail


def test_probe_profile_rejects_an_unreachable_endpoint() -> None:
    ok, detail = probe_profile(ModelConfig(base_url="http://127.0.0.1:9/v1", model="m"), timeout=1)
    assert not ok
    assert "недоступен" in detail


def test_switch_profile_does_not_build_a_model_on_failure(catalog_server: object, tmp_path: Path) -> None:
    cfg = make_config(tmp_path, profiles={
        "work": {"base_url": f"http://127.0.0.1:{catalog_server.server_address[1]}/v1", "model": "absent"},
    })
    result = switch_profile(cfg, "work", timeout=3)
    assert not result.ok and result.model is None and "не применён" in result.detail
    assert switch_profile(cfg, "missing").ok is False


def test_switch_profile_returns_a_transport_and_route(catalog_server: object, tmp_path: Path) -> None:
    cfg = make_config(tmp_path, profiles={
        "work": {"base_url": f"http://127.0.0.1:{catalog_server.server_address[1]}/v1", "model": "picked-model"},
    })
    result = switch_profile(cfg, "work", timeout=3)
    assert result.ok and result.model is not None and result.config is not None
    assert result.config.model == "picked-model"


def test_switch_llm_action_uses_only_the_switched_model(cfg, tmp_path: Path) -> None:
    switched = FakeModel([act("finish", summary="после переключения")])
    seen: list[str] = []

    def switcher(name: str) -> SwitchResult:
        seen.append(name)
        return SwitchResult(True, "probe ok", model=switched, config=replace(cfg.model, model="picked"), name=name)

    primary = FakeModel([act("switch_llm", profile="work")])  # a second call would exhaust the script
    deps, lines = make_deps(primary)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    report = run_task(cfg, replace(deps, llm_switch=switcher), "t", "s-switch")
    assert report.stop_reason == "finish"
    assert seen == ["work"]
    assert len(switched.calls) == 1
    records = [json.loads(line) for line in
               (Path(cfg.session.dir) / "s-switch" / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(item.get("kind") == "model.switched" and item.get("profile") == "work"
               and item.get("model") == "picked" for item in records)


def test_switch_llm_failure_keeps_the_current_model(cfg, tmp_path: Path) -> None:
    def switcher(name: str) -> SwitchResult:
        return SwitchResult(False, "эндпоинт профиля недоступен", name=name)

    primary = FakeModel([act("switch_llm", profile="work"), act("finish", summary="ok")])
    deps, lines = make_deps(primary)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    report = run_task(cfg, replace(deps, llm_switch=switcher), "t", "s-switch-fail")
    assert report.stop_reason == "finish"
    assert len(primary.calls) == 2  # the same model answered after the failed switch
    records = [json.loads(line) for line in
               (Path(cfg.session.dir) / "s-switch-fail" / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(item.get("action") == "switch_llm" and item.get("note") == "ошибка" for item in records)


def test_chat_model_profile_is_validated_before_it_is_applied(catalog_server: object, tmp_path: Path) -> None:
    port = catalog_server.server_address[1]
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(tmp_path / "sessions")),
        model_profiles={"work": ModelConfig(base_url=f"http://127.0.0.1:{port}/v1", model="picked-model"),
                        "broken": ModelConfig(base_url=f"http://127.0.0.1:{port}/v1", model="absent")},
    )
    state = ChatReplState(cfg=cfg, deps=Deps(model=None), client=LocalOfflineSwarmdeckClient(cfg))  # type: ignore[arg-type]
    out: list[str] = []

    _handle_slash(state, "/model broken", out.append)
    assert state.model_profile is None
    assert "не применён" in out[-1]
    assert state.cfg.model.model == "local"

    _handle_slash(state, "/model work", out.append)
    assert state.model_profile == "work"
    assert state.cfg.model.model == "picked-model"
    assert state.deps.model is not None
    assert "применён" in out[-1]

    _handle_slash(state, "/model gpt-5-mini", out.append)
    assert state.model_override == "gpt-5-mini" and state.model_profile is None


def cp(cfg, sid="s1"):
    return json.loads((Path(cfg.session.dir) / sid / "checkpoint.json").read_text(encoding="utf-8"))


def _switched_profile_checkpoint(tmp_path, sid="s-profile"):
    """Drive a real switch_llm checkpoint, then change only the trusted config."""
    work_route = ModelConfig(base_url="http://127.0.0.1:9/work/v1", model="work-saved")
    cfg = make_config(
        tmp_path,
        model={"base_url": "http://127.0.0.1:9/old-default/v1", "model": "default-old"},
        profiles={"work": {
            "base_url": work_route.base_url,
            "model": work_route.model,
        }},
    )
    primary = FakeModel([act("switch_llm", profile="work")])
    switched = FakeModel([ModelError("fixture interruption")])
    seen = []

    def switcher(name):
        seen.append(name)
        return SwitchResult(True, "fixture switch", model=switched, config=work_route, name=name)

    deps, _ = make_deps(primary, llm_switch=switcher)
    report = run_task(cfg, deps, "profile resume fixture", sid)
    assert report.stop_reason == "model_error"
    assert seen == ["work"] and len(primary.calls) == 1 and len(switched.calls) == 1
    assert cp(cfg, sid)["model_route"] == "profile:work"

    # The checkpoint retains the identifier only. Resume resolves the current
    # trusted route, not a serialized transport or a stale model configuration.
    work_now = replace(work_route, base_url="http://127.0.0.1:9/work-now/v1", model="work-current")
    resumed_cfg = replace(
        cfg,
        model=ModelConfig(base_url="http://127.0.0.1:9/new-default/v1", model="default-current"),
        model_profiles={"work": work_now},
    )
    assert cp(resumed_cfg, sid)["model_route"] == "profile:work"
    return resumed_cfg, work_now


def test_resume_restores_saved_profile_before_loop_build_without_probe(tmp_path, monkeypatch):
    cfg, work_route = _switched_profile_checkpoint(tmp_path)
    default_model = FakeModel([act("finish", summary="wrong default")])
    work_model = FakeModel([act("finish", summary="resumed work")])
    built_routes = []
    probe_calls = []

    def build_route(route):
        built_routes.append(route)
        return work_model

    def forbidden_probe(*args, **kwargs):
        probe_calls.append((args, kwargs))
        raise AssertionError("resume must not probe a profile catalog")

    monkeypatch.setattr("sqwidix.loop.build_profile_model", build_route)
    monkeypatch.setattr("sqwidix.llm_profiles.probe_profile", forbidden_probe)
    deps, _ = make_deps(default_model)
    report = resume_task(cfg, deps, "s-profile")

    assert (len(built_routes), len(default_model.calls), len(work_model.calls)) == (1, 0, 1)
    assert built_routes == [work_route]
    assert probe_calls == []
    assert default_model.calls == []
    assert len(work_model.calls) == 1
    assert (report.stop_reason, report.summary) == ("finish", "resumed work")
    assert cp(cfg, "s-profile")["model_route"] == "profile:work"


def test_resume_missing_profile_fails_before_loop_model_build(tmp_path, monkeypatch):
    cfg, _ = _switched_profile_checkpoint(tmp_path)
    cfg = replace(cfg, model_profiles={})
    default_model = FakeModel([])
    build_calls = []

    def forbidden_build(*args, **kwargs):
        build_calls.append((args, kwargs))
        raise AssertionError("default loop/model build reached before profile validation")

    monkeypatch.setattr("sqwidix.loop._build", forbidden_build)
    deps, _ = make_deps(default_model)
    with pytest.raises(ProfileError, match="work"):
        resume_task(cfg, deps, "s-profile")
    assert build_calls == [] and default_model.calls == []


@pytest.mark.parametrize("route", ["profile:", "profile", "profile:work:extra", 17])
def test_resume_rejects_malformed_saved_route_before_loop_model_build(tmp_path, monkeypatch, route):
    cfg, _ = _switched_profile_checkpoint(tmp_path)
    session = Session(Path(cfg.session.dir), "s-profile")
    saved = cp(cfg, "s-profile")
    saved["model_route"] = route
    session.write_checkpoint(saved)

    def forbidden_build(*args, **kwargs):
        raise AssertionError("default loop/model build reached for malformed model_route")

    monkeypatch.setattr("sqwidix.loop._build", forbidden_build)
    deps, _ = make_deps(FakeModel([]))
    with pytest.raises((ProfileError, SessionError)):
        resume_task(cfg, deps, "s-profile")


def test_resume_explicit_model_override_wins_without_resolving_saved_profile(tmp_path, monkeypatch):
    cfg, _ = _switched_profile_checkpoint(tmp_path)
    cfg = replace(cfg, model_profiles={})
    default_model = FakeModel([])
    override_model = FakeModel([act("finish", summary="explicit override")])
    override_ids = []

    def role_factory(model_id):
        override_ids.append(model_id)
        return override_model, replace(cfg.model, model=model_id)

    def forbidden_profile_build(route):
        raise AssertionError("saved profile must not displace the explicit resume override")

    monkeypatch.setattr("sqwidix.loop.build_profile_model", forbidden_profile_build)
    deps, _ = make_deps(default_model, model_override="operator-model", role_model_factory=role_factory)
    report = resume_task(cfg, deps, "s-profile")

    assert override_ids == ["operator-model"]
    assert report.summary == "explicit override"
    assert default_model.calls == [] and len(override_model.calls) == 1
    assert cp(cfg, "s-profile")["model_route"] == "main"


@pytest.mark.parametrize("route", [None, "", "main", "architect", "editor"])
def test_resume_null_and_legacy_routes_keep_default_model_semantics(tmp_path, monkeypatch, route):
    cfg, _ = _switched_profile_checkpoint(tmp_path)
    session = Session(Path(cfg.session.dir), "s-profile")
    saved = cp(cfg, "s-profile")
    saved["model_route"] = route
    session.write_checkpoint(saved)
    default_model = FakeModel([act("finish", summary="legacy default")])

    def forbidden_profile_build(route):
        raise AssertionError("legacy resume must not construct a profile transport")

    monkeypatch.setattr("sqwidix.loop.build_profile_model", forbidden_profile_build)
    deps, _ = make_deps(default_model)
    report = resume_task(cfg, deps, "s-profile")

    assert report.summary == "legacy default" and len(default_model.calls) == 1
    assert cp(cfg, "s-profile")["model_route"] == "main"


def test_new_session_uses_current_default_not_another_sessions_profile(tmp_path, monkeypatch):
    cfg, _ = _switched_profile_checkpoint(tmp_path)
    default_model = FakeModel([act("finish", summary="fresh default")])

    def forbidden_profile_build(route):
        raise AssertionError("a fresh session must not inherit a persisted profile route")

    monkeypatch.setattr("sqwidix.loop.build_profile_model", forbidden_profile_build)
    deps, _ = make_deps(default_model)
    report = run_task(cfg, deps, "fresh task", "s-fresh")

    assert report.summary == "fresh default" and len(default_model.calls) == 1
    assert cp(cfg, "s-fresh")["model_route"] == "main"
