"""L9-HERMES-PROVIDERS: единый scoped-реестр моделей/мостов и явный роутинг профилей.

Реестр: global + per-scope override, версия для кэша, горячая регистрация без рестарта.
Роутинг: ответ помечен, кто ответил; fallback только с пометкой; неизвестный профиль —
ошибка, а не скрытая подмена. Синтетические секреты собираются на лету, чтобы сам
репозиторий не срабатывал на сканере (как в dontdo/tests).
"""

from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from swarmdeck.services.hermes_providers import (
    GLOBAL_SCOPE,
    ProviderKind,
    ProviderRegistry,
    ProviderSpec,
    RegistryError,
    RoutingDecision,
    RoutingError,
    SnapshotCache,
    mark_response,
    require_fallback_marked,
    route,
)


def spec(provider_id: str, *models: str, kind: ProviderKind = ProviderKind.model, **kw) -> ProviderSpec:
    return ProviderSpec(
        provider_id=provider_id, kind=kind,
        endpoint=f"http://127.0.0.1:{10000 + len(provider_id)}/v1",
        models=tuple(models or ("m",)), **kw,
    )


@pytest.fixture
def registry() -> ProviderRegistry:
    reg = ProviderRegistry(providers=[
        spec("zb", "sonnet-5.5", "gpt-6.1-sol", key_ref="zb_main"),
        spec("ds", "kimi-k3"),
        spec("jev", "main", kind=ProviderKind.bridge),
    ], default="zb/sonnet-5.5")
    reg.set_default("ds/kimi-k3", scope="chat")
    reg.set_default("jev/main", scope="review")
    return reg


class TestRegistry:
    def test_global_default_applies_where_no_override(self, registry):
        snap = registry.snapshot()
        assert snap.default_for("swarm") == ("zb/sonnet-5.5", "global")
        assert snap.default_for(GLOBAL_SCOPE) == ("zb/sonnet-5.5", "global")

    def test_scopes_have_independent_defaults(self, registry):
        snap = registry.snapshot()
        assert snap.default_for("chat") == ("ds/kimi-k3", "scope")
        assert snap.default_for("review") == ("jev/main", "scope")
        assert snap.default_for("swarm") == ("zb/sonnet-5.5", "global")

    def test_scope_override_wins_and_clear_restores_global(self, registry):
        registry.set_default("zb/gpt-6.1-sol", scope="swarm")
        assert registry.snapshot().default_for("swarm") == ("zb/gpt-6.1-sol", "scope")
        registry.clear_default(scope="swarm")
        assert registry.snapshot().default_for("swarm") == ("zb/sonnet-5.5", "global")

    def test_version_bumps_on_every_mutation(self, registry):
        start = registry.version
        assert registry.register(spec("new", "m")) == start + 1
        assert registry.set_default("new/m", scope="swarm") == start + 2
        assert registry.set_provider_enabled("new", enabled=False, scope="chat") == start + 3
        assert registry.unregister("new") == start + 4
        assert registry.snapshot().version == start + 4

    def test_noop_mutations_do_not_bump_version(self, registry):
        start = registry.version
        assert registry.set_default("ds/kimi-k3", scope="chat") == start
        assert registry.set_provider_enabled("zb", enabled=True) == start
        assert registry.clear_default(scope="swarm") == start
        assert registry.version == start

    def test_snapshot_cache_reuses_object_until_version_changes(self, registry):
        cache = SnapshotCache()
        first = cache.get(registry)
        assert cache.get(registry) is first
        registry.register(spec("hot", "m"))
        second = cache.get(registry)
        assert second is not first
        assert second.version == first.version + 1
        assert cache.get(registry) is second

    def test_hot_register_unregister_without_restart(self, registry):
        before = route(registry.snapshot(), "swarm")
        assert before.answered_by == "zb/sonnet-5.5"
        registry.register(spec("hot", "m"))
        registry.set_default("hot/m", scope="swarm")
        after = route(registry.snapshot(), "swarm")
        assert after.answered_by == "hot/m"
        assert after.registry_version > before.registry_version
        registry.unregister("hot")
        assert route(registry.snapshot(), "swarm").answered_by == "zb/sonnet-5.5"

    def test_unregister_cleans_dangling_defaults_and_overrides(self, registry):
        registry.set_default("ds/kimi-k3", scope="swarm")
        registry.set_provider_enabled("ds", enabled=False, scope="review")
        registry.unregister("ds")
        snap = registry.snapshot()
        assert snap.default_for("swarm") == ("zb/sonnet-5.5", "global")
        assert "ds" not in snap.disabled.get("review", frozenset())
        assert not snap.has_ref("ds/kimi-k3")

    def test_duplicate_register_requires_replace(self, registry):
        with pytest.raises(RegistryError) as info:
            registry.register(spec("zb", "other"))
        assert info.value.reason == "provider_exists"
        registry.register(spec("zb", "other"), replace=True)
        assert registry.snapshot().has_ref("zb/other")
        assert not registry.snapshot().has_ref("zb/sonnet-5.5")

    def test_unregister_unknown_provider(self, registry):
        with pytest.raises(RegistryError) as info:
            registry.unregister("no-such")
        assert info.value.reason == "unknown_provider"

    def test_default_must_exist(self, registry):
        with pytest.raises(RegistryError) as info:
            registry.set_default("zb/no-such")
        assert info.value.reason == "unknown_default_ref"
        with pytest.raises(RegistryError):
            registry.set_default("no-such/m", scope="chat")

    def test_scope_override_unknown_provider(self, registry):
        with pytest.raises(RegistryError) as info:
            registry.set_provider_enabled("ghost", enabled=False, scope="chat")
        assert info.value.reason == "unknown_provider"

    def test_per_scope_disable_does_not_leak_to_other_scopes(self, registry):
        registry.set_provider_enabled("zb", enabled=False, scope="chat")
        snap = registry.snapshot()
        assert not snap.is_enabled("zb", "chat")
        assert snap.is_enabled("zb", "swarm")
        assert snap.is_enabled("zb", "review")
        registry.set_provider_enabled("zb", enabled=True, scope="chat")
        assert registry.snapshot().is_enabled("zb", "chat")

    def test_global_disable_covers_all_scopes(self, registry):
        registry.set_provider_enabled("zb", enabled=False)
        snap = registry.snapshot()
        for scope in ("chat", "swarm", "review", GLOBAL_SCOPE):
            assert not snap.is_enabled("zb", scope)

    def test_spec_enabled_false_disables_everywhere(self):
        reg = ProviderRegistry(providers=[spec("off", "m", enabled=False)], default="off/m")
        assert not reg.snapshot().is_enabled("off", "swarm")

    def test_snapshot_is_immutable_and_frozen_in_time(self, registry):
        snap = registry.snapshot()
        with pytest.raises(TypeError):
            snap.defaults["chat"] = "zb/sonnet-5.5"
        with pytest.raises(TypeError):
            snap.disabled["chat"] = frozenset()
        registry.unregister("ds")
        assert snap.has_ref("ds/kimi-k3")
        assert snap.version < registry.version

    def test_concurrent_mutations_keep_version_consistent(self):
        reg = ProviderRegistry()
        errors: list[Exception] = []

        def worker(index: int) -> None:
            try:
                for step in range(25):
                    pid = f"w{index}-{step}"
                    reg.register(spec(pid, "m"))
                    reg.set_provider_enabled(pid, enabled=False, scope="chat")
                    reg.unregister(pid)
            except Exception as exc:  # noqa: BLE001 — собираем ошибки потоков для проверки
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors
        assert reg.version == 8 * 25 * 3
        assert reg.snapshot().providers == ()


class TestSpecValidation:
    @pytest.mark.parametrize("provider_id", ["", "Zb", "-zb", "a" * 33, "zb/x"])
    def test_invalid_provider_id(self, provider_id):
        with pytest.raises(RegistryError) as info:
            spec(provider_id, "m")
        assert info.value.reason == "invalid_provider_id"

    def test_empty_models(self):
        with pytest.raises(RegistryError) as info:
            ProviderSpec("zb", ProviderKind.model, "http://127.0.0.1:1/v1", ())
        assert info.value.reason == "empty_models"

    @pytest.mark.parametrize("alias", ["", "-m", "a" * 129, "m m"])
    def test_invalid_alias(self, alias):
        with pytest.raises(RegistryError) as info:
            spec("zb", alias)
        assert info.value.reason == "invalid_model_alias"

    def test_duplicate_alias(self):
        with pytest.raises(RegistryError) as info:
            spec("zb", "m", "m")
        assert info.value.reason == "duplicate_model_alias"

    def test_invalid_kind(self):
        with pytest.raises(RegistryError) as info:
            ProviderSpec("zb", "teleport", "http://127.0.0.1:1/v1", ("m",))
        assert info.value.reason == "invalid_kind"

    def test_kind_accepts_plain_string(self):
        assert spec("zb", "m", kind="bridge").kind is ProviderKind.bridge

    @pytest.mark.parametrize("scope", ["", "Chat", "a" * 33, "chat scope", "../chat"])
    def test_invalid_scope(self, registry, scope):
        with pytest.raises(RegistryError) as info:
            registry.set_default("ds/kimi-k3", scope=scope)
        assert info.value.reason == "invalid_scope"
        with pytest.raises(RegistryError):
            route(registry.snapshot(), scope)

    def test_credentials_in_endpoint_rejected(self):
        with pytest.raises(RegistryError) as info:
            ProviderSpec("zb", ProviderKind.model, "http://user:pass@127.0.0.1:1/v1", ("m",))
        assert info.value.reason == "credentials_in_endpoint"

    def test_secret_looking_key_ref_rejected(self):
        fake_key = "sk-" + "a" * 30
        with pytest.raises(RegistryError) as info:
            spec("zb", "m", key_ref=fake_key)
        assert info.value.reason == "secret_in_entry"

    def test_secret_looking_endpoint_rejected(self):
        fake_key = "sk-" + "b" * 30
        with pytest.raises(RegistryError) as info:
            ProviderSpec("zb", ProviderKind.model, f"http://127.0.0.1:1/v1?key={fake_key}", ("m",))
        assert info.value.reason == "secret_in_entry"

    def test_key_ref_is_opaque_label(self):
        with pytest.raises(RegistryError) as info:
            spec("zb", "m", key_ref="ключ с пробелом")
        assert info.value.reason == "invalid_key_ref"
        assert spec("zb", "m", key_ref="zb_main").key_ref == "zb_main"

    def test_invalid_enabled_flag(self):
        with pytest.raises(RegistryError) as info:
            spec("zb", "m", enabled="yes")
        assert info.value.reason == "invalid_enabled"
        with pytest.raises(RegistryError):
            ProviderRegistry(providers=[spec("zb", "m")]).set_provider_enabled("zb", enabled=1)


class TestRouting:
    def test_explicit_profile_is_answered_by_itself(self, registry):
        decision = route(registry.snapshot(), "swarm", profile_ref="zb/gpt-6.1-sol")
        assert decision.answered_by == "zb/gpt-6.1-sol"
        assert decision.requested_ref == "zb/gpt-6.1-sol"
        assert decision.source == "profile"
        assert decision.fallback is False
        assert decision.fallback_reason is None
        assert decision.provider_id == "zb"
        assert decision.kind is ProviderKind.model

    def test_bridge_profile_routes_with_kind(self, registry):
        decision = route(registry.snapshot(), "review", profile_ref="jev/main")
        assert decision.kind is ProviderKind.bridge
        assert decision.answered_by == "jev/main"

    def test_scope_defaults_route_without_substitution(self, registry):
        snap = registry.snapshot()
        assert route(snap, "chat").answered_by == "ds/kimi-k3"
        assert route(snap, "chat").source == "scope_default"
        assert route(snap, "review").answered_by == "jev/main"
        assert route(snap, "swarm").answered_by == "zb/sonnet-5.5"
        assert route(snap, "swarm").source == "global_default"

    def test_unknown_profile_is_error_not_substitution(self, registry):
        with pytest.raises(RoutingError) as info:
            route(registry.snapshot(), "chat", profile_ref="zb/ghost")
        assert info.value.reason == "unknown_profile"
        with pytest.raises(RoutingError):
            route(registry.snapshot(), "chat", profile_ref="ghost/m")

    def test_disabled_profile_falls_back_with_marking(self, registry):
        registry.set_default("ds/kimi-k3", scope="swarm")
        registry.set_provider_enabled("zb", enabled=False, scope="swarm")
        decision = route(registry.snapshot(), "swarm", profile_ref="zb/gpt-6.1-sol")
        assert decision.fallback is True
        assert decision.fallback_reason == "profile_disabled_in_scope"
        assert decision.requested_ref == "zb/gpt-6.1-sol"
        assert decision.answered_by == "ds/kimi-k3"
        assert decision.source == "fallback"

    def test_fallback_skips_disabled_scope_default_to_global(self, registry):
        registry.set_default("ds/kimi-k3", scope="swarm")
        registry.set_provider_enabled("ds", enabled=False, scope="swarm")
        registry.set_provider_enabled("zb", enabled=False, scope="swarm")
        registry.set_provider_enabled("jev", enabled=True, scope="swarm")
        registry.set_default("jev/main")
        decision = route(registry.snapshot(), "swarm", profile_ref="zb/gpt-6.1-sol")
        assert decision.fallback is True
        assert decision.answered_by == "jev/main"

    def test_fallback_can_be_forbidden(self, registry):
        registry.set_provider_enabled("zb", enabled=False, scope="swarm")
        with pytest.raises(RoutingError) as info:
            route(registry.snapshot(), "swarm", profile_ref="zb/gpt-6.1-sol", allow_fallback=False)
        assert info.value.reason == "profile_disabled"

    def test_no_fallback_target_is_error(self, registry):
        registry.set_provider_enabled("zb", enabled=False)
        with pytest.raises(RoutingError) as info:
            route(registry.snapshot(), "swarm", profile_ref="zb/gpt-6.1-sol")
        assert info.value.reason == "no_fallback_available"

    def test_no_default_is_error(self):
        reg = ProviderRegistry(providers=[spec("zb", "m")])
        with pytest.raises(RoutingError) as info:
            route(reg.snapshot(), "chat")
        assert info.value.reason == "no_default"

    def test_disabled_scope_default_falls_back_to_global_with_marking(self, registry):
        registry.set_provider_enabled("ds", enabled=False, scope="chat")
        decision = route(registry.snapshot(), "chat")
        assert decision.fallback is True
        assert decision.fallback_reason == "scope_default_disabled"
        assert decision.requested_ref == "ds/kimi-k3"
        assert decision.answered_by == "zb/sonnet-5.5"

    def test_disabled_global_default_is_error(self, registry):
        registry.set_provider_enabled("zb", enabled=False)
        with pytest.raises(RoutingError) as info:
            route(registry.snapshot(), "swarm")
        assert info.value.reason == "default_disabled"

    def test_disabled_scope_default_without_fallback_is_error(self, registry):
        registry.set_provider_enabled("ds", enabled=False, scope="chat")
        with pytest.raises(RoutingError) as info:
            route(registry.snapshot(), "chat", allow_fallback=False)
        assert info.value.reason == "scope_default_disabled"

    def test_decision_carries_registry_version(self, registry):
        decision = route(registry.snapshot(), "chat")
        assert decision.registry_version == registry.version
        registry.register(spec("hot", "m"))
        assert route(registry.snapshot(), "chat").registry_version == registry.version

    def test_fallback_decision_cannot_be_unmarked(self):
        base = dict(
            scope="chat", requested_ref="zb/m", answered_by="ds/m", provider_id="ds",
            kind=ProviderKind.model, source="fallback", fallback=True,
            fallback_reason=None, registry_version=1,
        )
        with pytest.raises(RoutingError) as info:
            RoutingDecision(**base)
        assert info.value.reason == "unmarked_fallback"
        with pytest.raises(RoutingError):
            RoutingDecision(**{**base, "fallback_reason": "x", "answered_by": "zb/m"})
        with pytest.raises(RoutingError):
            RoutingDecision(**{**base, "fallback": False, "fallback_reason": "x"})

    def test_marking_contains_responder_and_version(self, registry):
        decision = route(registry.snapshot(), "chat")
        marking = decision.marking()
        assert marking["answered_by"] == "ds/kimi-k3"
        assert marking["scope"] == "chat"
        assert marking["fallback"] is False
        assert marking["registry_version"] == registry.version
        assert marking["kind"] == "model"


class TestResponseMarking:
    def test_response_carries_who_answered(self, registry):
        decision = route(registry.snapshot(), "chat")
        response = mark_response("текст ответа", decision)
        assert response.answered_by == "ds/kimi-k3"
        assert response.fallback is False
        assert response.marking() == decision.marking()
        require_fallback_marked(response)

    def test_fallback_response_is_marked(self, registry):
        registry.set_provider_enabled("ds", enabled=False, scope="chat")
        response = mark_response("текст", route(registry.snapshot(), "chat"))
        assert response.fallback is True
        assert response.marking()["fallback_reason"] == "scope_default_disabled"
        assert response.marking()["requested_ref"] == "ds/kimi-k3"
        require_fallback_marked(response)

    def test_guard_rejects_stripped_fallback_marking(self, registry):
        registry.set_provider_enabled("ds", enabled=False, scope="chat")
        response = mark_response("текст", route(registry.snapshot(), "chat"))
        stripped = replace(response.decision)
        object.__setattr__(stripped, "fallback_reason", None)
        object.__setattr__(response, "decision", stripped)
        with pytest.raises(RoutingError) as info:
            require_fallback_marked(response)
        assert info.value.reason == "unmarked_fallback"
