"""Regression tests for model timeout disabled (`timeout = "off"` / `None`).

Covers the runtime boundary where `ResilientModel` treats `primary_cfg.timeout`
as a retry window and where the sidecar clamps `_btw_model` timeout with
`min(12, effective_cfg.model.timeout)`. All models are local fakes; no HTTP
provider, network access, or real HOME is used.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

import sqwidix.sidecar as sidecar_module
from sqwidix.config import Config, ConfigError, ModelConfig, load, parse
from sqwidix.model import (
    CircuitBreaker,
    FallbackRoute,
    ModelDeadline,
    ModelReply,
    ModelUnavailable,
    ResilientModel,
)
from sqwidix.sidecar import SidecarServer

_FINISH_TEXT = '{"action": "finish", "params": {"summary": "done cleanly", "limitations": ""}}'


def _finish_reply() -> ModelReply:
    return ModelReply(text=_FINISH_TEXT, input_tokens=3, output_tokens=2, usage_known=True)


class _FakeClock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ScriptedModel:
    """Scripted local model: returns/raises items in order and records calls."""

    def __init__(self, script: list[Any]) -> None:
        self._script = list(script)
        self.calls = 0
        self.remainings: list[float] = []

    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        self.calls += 1
        item = self._script.pop(0) if self._script else _finish_reply()
        if isinstance(item, Exception):
            raise item
        return item

    def complete_with_timeout(self, messages: list[dict[str, str]], remaining: float) -> ModelReply:
        self.remainings.append(remaining)
        return self.complete(messages)


class _AlwaysFailingModel:
    """Local model that always raises ModelUnavailable with a fixed kind."""

    def __init__(self, kind: str = "model_unavailable") -> None:
        self.kind = kind
        self.calls = 0
        self.remainings: list[float] = []

    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        self.calls += 1
        raise ModelUnavailable(usage_uncertain=False, kind=self.kind)

    def complete_with_timeout(self, messages: list[dict[str, str]], remaining: float) -> ModelReply:
        self.remainings.append(remaining)
        return self.complete(messages)


class _RecordingHttpModel:
    """Fake replacement for HttpModel: records configs, never opens a connection."""

    created: list[_RecordingHttpModel] = []

    def __init__(self, cfg: ModelConfig, **kwargs: Any) -> None:
        self.cfg = cfg
        self.kwargs = kwargs
        self.calls = 0
        _RecordingHttpModel.created.append(self)

    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        self.calls += 1
        return _finish_reply()

    def complete_with_timeout(self, messages: list[dict[str, str]], remaining: float) -> ModelReply:
        self.calls += 1
        return _finish_reply()


def _advancing_sleep(clock: _FakeClock, sleeps: list[float]):
    def sleep(delay: float) -> None:
        sleeps.append(delay)
        clock.advance(delay)

    return sleep


def _sidecar_cfg(tmp_path: Path, *, timeout_value: object) -> Config:
    ws = tmp_path / "ws"
    ws.mkdir()
    return parse(
        {
            "model": {
                "base_url": "http://127.0.0.1:1/v1",
                "model": "fake-local",
                "timeout": timeout_value,
            },
            "workspace": {"root": str(ws)},
            "session": {"dir": str(tmp_path / "sessions")},
            "limits": {"steps": 10, "minutes": 5},
        }
    )


def _start_command(ws: Path) -> str:
    return json.dumps(
        {
            "v": 1,
            "id": "cmd-start",
            "cmd": "start",
            "cycle": "cy-btw",
            "session": "sess-btw",
            "resume": False,
            "workspace": str(ws),
            "goal": "finish quickly",
            "role": "coder",
            "permission": "ask",
            "deadline": {"kind": "minutes", "minutes": 5},
            "network": "denied",
            "usage_tracked": True,
        }
    )


def _run_sidecar_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, timeout_value: object
) -> tuple[SidecarServer, list[dict[str, Any]], list[_RecordingHttpModel]]:
    _RecordingHttpModel.created.clear()
    monkeypatch.setattr(sidecar_module, "HttpModel", _RecordingHttpModel)
    cfg = _sidecar_cfg(tmp_path, timeout_value=timeout_value)
    out = io.StringIO()
    err = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
        deps_factory=None,
    )
    server.handle_command(_start_command(Path(cfg.workspace.root)))
    assert server._worker is not None
    server._worker.join(timeout=5.0)
    assert not server._worker.is_alive()
    frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    return server, frames, list(_RecordingHttpModel.created)


def test_config_model_timeout_off_and_null_parse_to_none(tmp_path: Path) -> None:
    assert parse({"model": {"timeout": "off"}}).model.timeout is None
    assert parse({"model": {"timeout": None}}).model.timeout is None
    assert parse({"model": {"timeout": 30}}).model.timeout == 30.0
    assert ModelConfig(model="fake", timeout=None).timeout is None

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[model]\ntimeout = "off"\n', encoding="utf-8")
    assert load(cfg_path).model.timeout is None

    for bad in (0, -1, True):
        with pytest.raises(ConfigError):
            parse({"model": {"timeout": bad}})


def test_resilient_model_timeout_none_complete_returns_reply() -> None:
    clock = _FakeClock(100.0)
    primary = _ScriptedModel([ModelReply("off-timeout reply", 2, 3, usage_known=True)])
    rm = ResilientModel(
        primary,
        ModelConfig(model="fake", timeout=None),
        max_retries=2,
        base_delay_s=0.2,
        sleep=lambda _delay: None,
        rand=lambda: 0.5,
        clock=clock,
        circuit_breaker=CircuitBreaker(failure_threshold=10, clock=clock),
    )

    reply = rm.complete([{"role": "user", "content": "hi"}])

    assert reply.text == "off-timeout reply"
    assert reply.used_fallback is False
    assert primary.calls == 1
    assert rm.models_used == ["fake"]


def test_resilient_model_timeout_none_retry_then_success() -> None:
    clock = _FakeClock(50.0)
    sleeps: list[float] = []
    events: list[dict[str, Any]] = []
    primary = _ScriptedModel(
        [
            ModelUnavailable(usage_uncertain=False),
            ModelReply("recovered", 4, 5, usage_known=True),
        ]
    )
    rm = ResilientModel(
        primary,
        ModelConfig(model="fake", timeout=None),
        max_retries=2,
        base_delay_s=0.1,
        sleep=sleeps.append,
        rand=lambda: 0.5,
        clock=clock,
        on_event=events.append,
        circuit_breaker=CircuitBreaker(failure_threshold=10, clock=clock),
    )

    reply = rm.complete([{"role": "user", "content": "hi"}])

    assert reply.text == "recovered"
    assert reply.used_fallback is False
    assert primary.calls == 2
    assert sleeps == [pytest.approx(0.05)]
    assert [event["event"] for event in events].count("provider.retry") == 1


def test_resilient_model_timeout_none_retries_and_uses_fallback() -> None:
    clock = _FakeClock(75.0)
    sleeps: list[float] = []
    events: list[dict[str, Any]] = []
    primary = _AlwaysFailingModel()
    fallback = _ScriptedModel([ModelReply("fallback reply", 1, 1, usage_known=True)])
    rm = ResilientModel(
        primary,
        ModelConfig(model="primary", timeout=None),
        fallbacks=[
            FallbackRoute(
                fallback,
                ModelConfig(model="backup", timeout=None),
                "backup",
                owner_approved=True,
            )
        ],
        max_retries=2,
        base_delay_s=0.2,
        sleep=sleeps.append,
        rand=lambda: 0.5,
        clock=clock,
        on_event=events.append,
        circuit_breaker=CircuitBreaker(failure_threshold=10, clock=clock),
    )

    reply = rm.complete([{"role": "user", "content": "hi"}])

    assert reply.text == "fallback reply"
    assert reply.used_fallback is True
    assert primary.calls == 3
    assert fallback.calls == 1
    assert sleeps == [pytest.approx(0.1), pytest.approx(0.2)]
    assert [event["event"] for event in events].count("provider.retry") == 2
    assert any(event["event"] == "provider.fallback" for event in events)


def test_resilient_model_timeout_none_without_fallback_terminates() -> None:
    clock = _FakeClock(10.0)
    sleeps: list[float] = []
    primary = _AlwaysFailingModel()
    rm = ResilientModel(
        primary,
        ModelConfig(model="primary", timeout=None),
        max_retries=2,
        base_delay_s=0.0,
        sleep=sleeps.append,
        rand=lambda: 0.5,
        clock=clock,
        circuit_breaker=CircuitBreaker(failure_threshold=10, clock=clock),
    )

    with pytest.raises(ModelUnavailable):
        rm.complete([{"role": "user", "content": "hi"}])

    assert primary.calls == 3
    assert sleeps == []

    nonretryable = _AlwaysFailingModel(kind="http_error")
    rm2 = ResilientModel(
        nonretryable,
        ModelConfig(model="primary", timeout=None),
        max_retries=3,
        base_delay_s=0.0,
        sleep=sleeps.append,
        rand=lambda: 0.5,
        clock=clock,
        circuit_breaker=CircuitBreaker(failure_threshold=10, clock=clock),
    )

    with pytest.raises(ModelUnavailable):
        rm2.complete([{"role": "user", "content": "hi"}])

    assert nonretryable.calls == 1
    assert sleeps == []


def test_resilient_model_timeout_none_finite_remaining_bounds_retries() -> None:
    clock = _FakeClock(100.0)
    sleeps: list[float] = []
    primary = _AlwaysFailingModel()
    rm = ResilientModel(
        primary,
        ModelConfig(model="primary", timeout=None),
        max_retries=5,
        base_delay_s=1.0,
        sleep=_advancing_sleep(clock, sleeps),
        rand=lambda: 0.5,
        clock=clock,
        circuit_breaker=CircuitBreaker(failure_threshold=10, clock=clock),
    )

    with pytest.raises((ModelUnavailable, ModelDeadline)):
        rm.complete_with_timeout([{"role": "user", "content": "hi"}], 0.75)

    assert primary.calls == 2
    assert sleeps == [pytest.approx(0.5)]
    assert clock.now == pytest.approx(100.5)
    assert clock.now <= 100.75


def test_resilient_model_timeout_none_forwards_finite_remaining() -> None:
    clock = _FakeClock(200.0)
    sleeps: list[float] = []
    primary = _ScriptedModel(
        [
            ModelUnavailable(usage_uncertain=False),
            ModelReply("bounded success", 2, 2, usage_known=True),
        ]
    )
    rm = ResilientModel(
        primary,
        ModelConfig(model="primary", timeout=None),
        max_retries=3,
        base_delay_s=1.0,
        sleep=_advancing_sleep(clock, sleeps),
        rand=lambda: 0.5,
        clock=clock,
        circuit_breaker=CircuitBreaker(failure_threshold=10, clock=clock),
    )

    reply = rm.complete_with_timeout([{"role": "user", "content": "hi"}], 2.0)

    assert reply.text == "bounded success"
    assert primary.calls == 2
    assert sleeps == [pytest.approx(0.5)]
    assert primary.remainings == [pytest.approx(2.0), pytest.approx(1.5)]


def test_resilient_model_finite_timeout_behaviour_unchanged() -> None:
    clock = _FakeClock(0.0)
    sleeps: list[float] = []
    primary = _AlwaysFailingModel()
    rm = ResilientModel(
        primary,
        ModelConfig(model="primary", timeout=5.0),
        max_retries=10,
        base_delay_s=1.0,
        sleep=_advancing_sleep(clock, sleeps),
        rand=lambda: 0.5,
        clock=clock,
        circuit_breaker=CircuitBreaker(failure_threshold=20, clock=clock),
    )

    assert rm._retry_window_s == 5.0
    with pytest.raises(ModelUnavailable):
        rm.complete([{"role": "user", "content": "hi"}])

    assert primary.calls == 4
    assert sleeps == [pytest.approx(0.5), pytest.approx(1.0), pytest.approx(2.0)]
    assert clock.now == pytest.approx(3.5)

    default_rm = ResilientModel(
        _ScriptedModel([]),
        ModelConfig(model="default"),
        sleep=lambda _delay: None,
        clock=_FakeClock(0.0),
    )
    assert ModelConfig().timeout == 120.0
    assert default_rm._retry_window_s == 120.0


def _internal_error_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event
        for event in events
        if event.get("event") == "error" and event.get("code") == "internal"
    ]


def test_sidecar_btw_model_timeout_none_no_typeerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, frames, created = _run_sidecar_start(tmp_path, monkeypatch, timeout_value="off")
    events = [frame for frame in frames if "event" in frame]

    assert _internal_error_events(events) == []
    assert not any("TypeError" in str(event) or "NoneType" in str(event) for event in events)
    assert server._btw_model is not None
    assert isinstance(server._btw_model, _RecordingHttpModel)
    assert server._btw_model.cfg.timeout is None
    assert server._btw_model.cfg.model == "fake-local"
    assert any(event.get("event") == "finished" and event.get("stop_reason") == "finish" for event in events)
    assert any(model is server._btw_model for model in created)


def test_sidecar_btw_model_finite_timeout_clamped_to_12(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, frames, created = _run_sidecar_start(tmp_path, monkeypatch, timeout_value=30)
    events = [frame for frame in frames if "event" in frame]

    assert _internal_error_events(events) == []
    assert any(event.get("event") == "finished" and event.get("stop_reason") == "finish" for event in events)
    assert server._btw_model is not None
    assert isinstance(server._btw_model, _RecordingHttpModel)
    assert server._btw_model.cfg.timeout == 12
    assert created[0].cfg.timeout == 30.0
