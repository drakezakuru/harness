"""L9-HERMES-PROVIDERS со стороны harness: scoped-реестр и явный роутинг профилей.

Реестр живёт в backend/swarmdeck/services/hermes_providers.py (pythonpath тянет ../backend);
здесь проверяется клиентское употребление: разные дефолты чата/роя/ревью, горячая
регистрация с инвалидацией кэша по версии, помеченный fallback и allowlist из authz_mixin.
Модель подставная (conftest.FakeModel) — без сети, ключей и денег.
"""

from __future__ import annotations

import pytest
from conftest import FakeModel
from swarmdeck.bot.access import BotSettings, Incoming, Verdict, authorize
from swarmdeck.services import hermes_providers as hp
from swarmdeck.services.authz_mixin import Allowlist, AuthzError

OWNER_USER = 11
OWNER_CHAT = 22


def spec(provider_id: str, *models: str, kind: hp.ProviderKind = hp.ProviderKind.model) -> hp.ProviderSpec:
    return hp.ProviderSpec(
        provider_id=provider_id, kind=kind,
        endpoint=f"http://127.0.0.1:{10000 + len(provider_id)}/v1", models=tuple(models),
    )


@pytest.fixture
def registry() -> hp.ProviderRegistry:
    reg = hp.ProviderRegistry(providers=[
        spec("zb", "sonnet"), spec("ds", "kimi"), spec("jev", "main", kind=hp.ProviderKind.bridge),
    ], default="zb/sonnet")
    reg.set_default("ds/kimi", scope="chat")
    reg.set_default("jev/main", scope="review")
    return reg


def test_chat_swarm_review_have_different_defaults(registry):
    snap = registry.snapshot()
    assert hp.route(snap, "chat").answered_by == "ds/kimi"
    assert hp.route(snap, "swarm").answered_by == "zb/sonnet"
    assert hp.route(snap, "review").answered_by == "jev/main"
    assert hp.route(snap, "review").kind is hp.ProviderKind.bridge


def test_hot_registration_invalidates_cache_without_restart(registry):
    cache = hp.SnapshotCache()
    first = cache.get(registry)
    assert cache.get(registry) is first
    registry.register(spec("hot", "m"))
    registry.set_default("hot/m", scope="swarm")
    second = cache.get(registry)
    assert second is not first and second.version > first.version
    assert hp.route(second, "swarm").answered_by == "hot/m"
    registry.unregister("hot")
    assert hp.route(cache.get(registry), "swarm").answered_by == "zb/sonnet"


def test_reply_is_marked_with_who_answered(registry):
    decision = hp.route(registry.snapshot(), "chat")
    model = FakeModel(["ответ чата"])
    reply = model.complete([{"role": "user", "content": "привет"}])
    response = hp.mark_response(reply.text, decision)
    hp.require_fallback_marked(response)
    assert response.text == "ответ чата"
    assert response.answered_by == "ds/kimi"
    assert response.marking()["fallback"] is False
    assert response.marking()["registry_version"] == registry.version


def test_fallback_only_with_marking(registry):
    registry.set_provider_enabled("ds", enabled=False, scope="chat")
    decision = hp.route(registry.snapshot(), "chat")
    assert decision.fallback is True
    assert decision.fallback_reason == "scope_default_disabled"
    assert decision.requested_ref == "ds/kimi"
    assert decision.answered_by == "zb/sonnet"
    response = hp.mark_response("ответ запасной", decision)
    hp.require_fallback_marked(response)
    assert response.marking()["fallback"] is True
    with pytest.raises(hp.RoutingError) as info:
        hp.route(registry.snapshot(), "chat", allow_fallback=False)
    assert info.value.reason == "scope_default_disabled"


def test_unknown_profile_is_not_silently_substituted(registry):
    with pytest.raises(hp.RoutingError) as info:
        hp.route(registry.snapshot(), "chat", profile_ref="ds/ghost")
    assert info.value.reason == "unknown_profile"


def test_allowlist_from_authz_mixin_gates_routing(registry):
    router = hp.ProfileRouter(registry, allowlist=Allowlist.from_ids(chat_ids=[OWNER_CHAT], user_ids=[OWNER_USER]))
    assert router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER).answered_by == "ds/kimi"
    with pytest.raises(AuthzError) as info:
        router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER + 1)
    assert info.value.reason == "user_not_allowed"
    with pytest.raises(AuthzError):
        hp.ProfileRouter(registry).route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER)


def test_existing_telegram_access_still_decides(registry):
    settings = BotSettings(owner_user_id=OWNER_USER, owner_chat_id=OWNER_CHAT)
    wide = Allowlist.from_ids(chat_ids=[OWNER_CHAT, 999], user_ids=[OWNER_USER, 999])

    def owner_only(chat_id: int | None, user_id: int | None) -> bool:
        if chat_id is None or user_id is None:
            return False
        update = Incoming(update_id=1, kind="message", chat_id=chat_id, chat_type="private", user_id=user_id)
        return authorize(update, settings) is Verdict.owner

    router = hp.ProfileRouter(registry, allowlist=wide, access_check=owner_only)
    assert router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER).answered_by == "ds/kimi"
    with pytest.raises(AuthzError) as info:
        router.route("chat", chat_id=999, user_id=999)
    assert info.value.reason == "access_denied"
