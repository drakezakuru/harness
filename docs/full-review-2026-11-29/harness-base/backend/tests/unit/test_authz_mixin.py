"""L9-HERMES-PROVIDERS: allowlist чатов/пользователей из authz_mixin.

Допуск к роутингу — fail-closed; существующие проверки Telegram-доступа
(`swarmdeck.bot.access.authorize`) не ослабляются: allowlist и access_check —
дополнительные сужения, а не замена.
"""

from __future__ import annotations

import pytest

from swarmdeck.bot.access import BotSettings, Incoming, Verdict, authorize
from swarmdeck.services import hermes_providers as hp
from swarmdeck.services.authz_mixin import Allowlist, AuthzError, AuthzMixin

OWNER_USER = 101
OWNER_CHAT = 202
SETTINGS = BotSettings(owner_user_id=OWNER_USER, owner_chat_id=OWNER_CHAT)


def spec(provider_id: str, *models: str) -> hp.ProviderSpec:
    return hp.ProviderSpec(
        provider_id=provider_id, kind=hp.ProviderKind.model,
        endpoint=f"http://127.0.0.1:{10000 + len(provider_id)}/v1",
        models=tuple(models or ("m",)),
    )


@pytest.fixture
def registry() -> hp.ProviderRegistry:
    reg = hp.ProviderRegistry(providers=[spec("zb", "m"), spec("ds", "m")], default="zb/m")
    reg.set_default("ds/m", scope="chat")
    return reg


@pytest.fixture
def allowlist() -> Allowlist:
    return Allowlist.from_ids(chat_ids=[OWNER_CHAT], user_ids=[OWNER_USER])


def incoming(chat_id: int, user_id: int, **kw) -> Incoming:
    return Incoming(update_id=1, kind="message", chat_id=chat_id, chat_type="private", user_id=user_id, **kw)


class TestAllowlist:
    def test_empty_allowlist_denies_everything(self):
        empty = Allowlist()
        assert not empty.allows_chat(OWNER_CHAT)
        assert not empty.allows_user(OWNER_USER)

    def test_membership(self, allowlist):
        assert allowlist.allows_chat(OWNER_CHAT)
        assert allowlist.allows_user(OWNER_USER)
        assert not allowlist.allows_chat(OWNER_CHAT + 1)
        assert not allowlist.allows_user(OWNER_USER + 1)
        assert not allowlist.allows_chat(None)
        assert not allowlist.allows_user(None)

    def test_non_integer_ids_rejected(self):
        with pytest.raises(AuthzError) as info:
            Allowlist.from_ids(chat_ids=["202"])
        assert info.value.reason == "invalid_allowlist"
        with pytest.raises(AuthzError):
            Allowlist.from_ids(user_ids=[True])

    def test_bool_is_not_an_id(self, allowlist):
        assert not allowlist.allows_chat(True)
        assert not allowlist.allows_user(True)

    def test_mixin_requires_both_identities(self, allowlist):
        class Service(AuthzMixin):
            def __init__(self):
                self._allowlist = allowlist

        service = Service()
        service.check_allowlist(chat_id=OWNER_CHAT, user_id=OWNER_USER)
        for chat_id, user_id, reason in [
            (None, OWNER_USER, "identity_required"),
            (OWNER_CHAT, None, "identity_required"),
            (OWNER_CHAT + 1, OWNER_USER, "chat_not_allowed"),
            (OWNER_CHAT, OWNER_USER + 1, "user_not_allowed"),
        ]:
            with pytest.raises(AuthzError) as info:
                service.check_allowlist(chat_id=chat_id, user_id=user_id)
            assert info.value.reason == reason

    def test_mixin_default_is_fail_closed(self):
        class Service(AuthzMixin):
            pass

        with pytest.raises(AuthzError) as info:
            Service().check_allowlist(chat_id=OWNER_CHAT, user_id=OWNER_USER)
        assert info.value.reason == "chat_not_allowed"


class TestRouterAuthz:
    def test_allowlisted_pair_routes(self, registry, allowlist):
        router = hp.ProfileRouter(registry, allowlist=allowlist)
        decision = router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER)
        assert decision.answered_by == "ds/m"

    def test_stranger_chat_denied_before_routing(self, registry, allowlist):
        router = hp.ProfileRouter(registry, allowlist=allowlist)
        with pytest.raises(AuthzError) as info:
            router.route("chat", chat_id=OWNER_CHAT + 1, user_id=OWNER_USER)
        assert info.value.reason == "chat_not_allowed"

    def test_stranger_user_denied_before_routing(self, registry, allowlist):
        router = hp.ProfileRouter(registry, allowlist=allowlist)
        with pytest.raises(AuthzError) as info:
            router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER + 1)
        assert info.value.reason == "user_not_allowed"

    def test_missing_identity_denied(self, registry, allowlist):
        router = hp.ProfileRouter(registry, allowlist=allowlist)
        with pytest.raises(AuthzError) as info:
            router.route("chat", chat_id=None, user_id=None)
        assert info.value.reason == "identity_required"

    def test_default_router_without_allowlist_denies_owner_too(self, registry):
        router = hp.ProfileRouter(registry)
        with pytest.raises(AuthzError):
            router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER)

    def test_access_check_is_additive_not_replaced_by_allowlist(self, registry, allowlist):
        router = hp.ProfileRouter(registry, allowlist=allowlist, access_check=lambda chat, user: False)
        with pytest.raises(AuthzError) as info:
            router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER)
        assert info.value.reason == "access_denied"
        router = hp.ProfileRouter(registry, allowlist=allowlist, access_check=lambda chat, user: True)
        assert router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER).answered_by == "ds/m"

    def test_respond_returns_marked_response(self, registry, allowlist):
        router = hp.ProfileRouter(registry, allowlist=allowlist)
        response = router.respond("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER, text="ответ")
        assert response.answered_by == "ds/m"
        assert response.marking()["scope"] == "chat"
        assert response.fallback is False

    def test_respond_marks_fallback(self, registry, allowlist):
        registry.set_provider_enabled("ds", enabled=False, scope="chat")
        router = hp.ProfileRouter(registry, allowlist=allowlist)
        response = router.respond("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER, text="ответ")
        assert response.fallback is True
        assert response.marking()["fallback_reason"] == "scope_default_disabled"
        assert response.answered_by == "zb/m"


class TestExistingAccessNotWeakened:
    """Текущие проверки bot.access остаются как были; allowlist их не заменяет."""

    def test_owner_private_chat_still_owner(self):
        assert authorize(incoming(OWNER_CHAT, OWNER_USER), SETTINGS) is Verdict.owner

    def test_stranger_private_chat_still_silent(self):
        assert authorize(incoming(OWNER_CHAT + 1, OWNER_USER + 1), SETTINGS) is Verdict.silent

    def test_group_still_refused(self):
        update = Incoming(update_id=1, kind="message", chat_id=OWNER_CHAT, chat_type="group", user_id=OWNER_USER)
        assert authorize(update, SETTINGS) is Verdict.refuse

    def test_anonymous_admin_channel_and_bot_still_silent(self):
        assert authorize(incoming(OWNER_CHAT, OWNER_USER, is_anonymous_admin=True), SETTINGS) is Verdict.silent
        assert authorize(incoming(OWNER_CHAT, OWNER_USER, sender_chat_id=OWNER_CHAT), SETTINGS) is Verdict.silent
        assert authorize(incoming(OWNER_CHAT, OWNER_USER, is_bot=True), SETTINGS) is Verdict.silent

    def test_router_wired_to_authorize_rejects_non_owner_even_if_allowlisted(self, registry):
        wide = Allowlist.from_ids(chat_ids=[OWNER_CHAT, OWNER_CHAT + 1], user_ids=[OWNER_USER, OWNER_USER + 1])

        def owner_only(chat_id: int | None, user_id: int | None) -> bool:
            if chat_id is None or user_id is None:
                return False
            update = incoming(chat_id, user_id)
            return authorize(update, SETTINGS) is Verdict.owner

        router = hp.ProfileRouter(registry, allowlist=wide, access_check=owner_only)
        assert router.route("chat", chat_id=OWNER_CHAT, user_id=OWNER_USER).answered_by == "ds/m"
        with pytest.raises(AuthzError) as info:
            router.route("chat", chat_id=OWNER_CHAT + 1, user_id=OWNER_USER + 1)
        assert info.value.reason == "access_denied"
