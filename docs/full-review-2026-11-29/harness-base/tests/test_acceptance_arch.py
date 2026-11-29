"""AC-01..AC-03: scoped registry, adapter creation and the control socket."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from hermesrooms.control import ControlSocket, query_control
from hermesrooms.registry import AdapterEntry, ScopedRegistry, create_adapter


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str = "provider"


def test_ac01_scoped_registry_generation_and_cas_restore() -> None:
    registry = ScopedRegistry(provider_cls=Provider)
    global_provider = Provider("p", "global")
    scoped_provider = Provider("p", "scoped")
    registry.register(global_provider)
    registry.register(scoped_provider, scope="a")

    assert registry.get("p", scope="a") is scoped_provider
    assert registry.get("p") is global_provider
    assert registry.get(123) is None

    before = registry.generation(scope="a")
    replacement = Provider("p", "replacement")
    registry.register(replacement, scope="a")
    after = registry.generation(scope="a")
    assert after[1] == before[1] + 1

    assert registry.snapshot("p", scope="a") is replacement
    assert registry.restore("p", replacement, scoped_provider, scope="a") is True
    assert registry.get("p", scope="a") is scoped_provider
    assert registry.restore("p", replacement, scoped_provider, scope="a") is False

    collisions: list[str] = []
    guarded = ScopedRegistry(
        provider_cls=Provider,
        builtin_names=frozenset({"builtin"}),
        on_builtin_collision=collisions.append,
    )
    accepted = guarded.register(Provider("builtin"))
    assert accepted is False and collisions == ["builtin"]
    assert guarded.get("builtin") is None

    merged = registry.merged(scope="a")
    assert merged["p"] is scoped_provider
    assert merged is not registry.merged(scope="a")


def test_ac02_create_adapter_runs_check_install_and_validation() -> None:
    calls: list[str] = []

    def factory(config):
        calls.append("factory")
        return {"config": config}

    entry = AdapterEntry(
        name="telegram",
        adapter_factory=factory,
        check_fn=lambda: calls.append("check") or False,
        ensure_deps_fn=lambda: calls.append("deps") or True,
        validate_config=lambda config: calls.append("validate") or config == "ok",
    )
    assert create_adapter(entry, "ok") == {"config": "ok"}
    assert calls == ["check", "deps", "validate", "factory"]

    blocked_calls: list[str] = []
    no_deps = AdapterEntry(
        name="irc",
        adapter_factory=lambda cfg: blocked_calls.append("factory"),
        check_fn=lambda: False,
    )
    assert create_adapter(no_deps, "ok") is None
    assert blocked_calls == []

    invalid_calls: list[str] = []
    invalid = AdapterEntry(
        name="slack",
        adapter_factory=lambda cfg: invalid_calls.append("factory"),
        check_fn=lambda: True,
        validate_config=lambda cfg: False,
    )
    assert create_adapter(invalid, "bad") is None
    assert invalid_calls == []


def test_ac03_control_socket_verbs_and_bounded_requests(tmp_path) -> None:
    async def scenario() -> None:
        server = ControlSocket(tmp_path / "home")
        assert await server.start() is True
        try:
            identified = await asyncio.to_thread(query_control, tmp_path / "home", "identify")
            assert identified is not None and identified["alive"] is True
            status = await asyncio.to_thread(query_control, tmp_path / "home", "status")
            assert status is not None and status["state"] == "running"

            raw = server.handle_request_line(b'{"verb": "none", "id": 9}')
            payload = json.loads(raw)
            assert payload["ok"] is False and payload["id"] == 9
            assert payload["supported_verbs"] == ["identify", "status"]

            oversized = server.handle_request_line(b"x" * (70 * 1024))
            assert json.loads(oversized)["ok"] is False
            assert await asyncio.to_thread(query_control, tmp_path / "missing", "identify") is None
        finally:
            await server.stop()

    asyncio.run(scenario())
