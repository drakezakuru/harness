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
from sqwidix.loop import Deps, run_task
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
