"""Единый scoped-реестр моделей и мостов + явный роутинг профилей (L9-HERMES-PROVIDERS).

Один реестр описывает провайдеров (модели и мосты) для всех скоупов: `global` — база,
`chat`/`swarm`/`review` (и любой другой допустимый скоуп) — точечные переопределения
дефолта и доступности. Каждая мутация поднимает целочисленную версию — по ней кэшируют
снимок (`SnapshotCache`); регистрация/снятие провайдера горячие, без рестарта.

Роутинг явный: решение (`RoutingDecision`) всегда помечает, кто ответил (`answered_by`),
откуда взят таргет (`source`) и был ли fallback. Fallback возможен только с пометкой
(`fallback=True` + причина) и только на дефолт скоупа/глобальный дефолт; неизвестный
профиль — ошибка, а не скрытая подмена. Ответ (`RoutedResponse`) несёт решение целиком.

Допуск чатов/пользователей — из `authz_mixin` (allowlist, fail-closed); существующие
проверки Telegram-доступа (`swarmdeck.bot.access`) не ослабляются: `ProfileRouter`
принимает дополнительный `access_check` и требует его положительного verdict.

Модуль без БД и сети: только реестр, решения и маркировка. Секреты в записи не
принимаются — `key_ref` это непрозрачная метка, значения ключей живут вне реестра
(проверка распознавания — `dontdo.guards.secrets`, → п. B1/B2).
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from urllib.parse import urlsplit

from dontdo.guards.secrets import find_in_text
from swarmdeck.services.authz_mixin import Allowlist, AuthzError, AuthzMixin

GLOBAL_SCOPE = "global"
KNOWN_SCOPES = ("chat", "swarm", "review")

_PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}")
_SCOPE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_KEY_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")


class ProviderKind(StrEnum):
    model = "model"
    bridge = "bridge"


class RegistryError(ValueError):
    """Некорректная запись/мутация реестра; `reason` — машинный код без значений."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RoutingError(RuntimeError):
    """Явный таргет недоступен и помеченного fallback нет; подмены не происходит."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _check_scope(scope: str) -> str:
    if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
        raise RegistryError("invalid_scope")
    return scope


def _check_no_secret(value: str) -> None:
    if find_in_text(value):
        raise RegistryError("secret_in_entry")


@dataclass(frozen=True)
class ProviderSpec:
    """Провайдер: модельный endpoint или мост. `key_ref` — метка секрета, не значение."""

    provider_id: str
    kind: ProviderKind
    endpoint: str
    models: tuple[str, ...]
    key_ref: str | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.provider_id, str) or not _PROVIDER_ID.fullmatch(self.provider_id):
            raise RegistryError("invalid_provider_id")
        if isinstance(self.kind, str) and self.kind in ProviderKind.__members__:
            object.__setattr__(self, "kind", ProviderKind(self.kind))
        if not isinstance(self.kind, ProviderKind):
            raise RegistryError("invalid_kind")
        if not isinstance(self.endpoint, str) or not self.endpoint.strip():
            raise RegistryError("invalid_endpoint")
        parts = urlsplit(self.endpoint)
        if parts.username is not None or parts.password is not None:
            raise RegistryError("credentials_in_endpoint")
        _check_no_secret(self.endpoint)
        if isinstance(self.models, (list, tuple)):
            object.__setattr__(self, "models", tuple(self.models))
        if not isinstance(self.models, tuple) or not self.models:
            raise RegistryError("empty_models")
        for alias in self.models:
            if not isinstance(alias, str) or not _ALIAS.fullmatch(alias):
                raise RegistryError("invalid_model_alias")
        if len(set(self.models)) != len(self.models):
            raise RegistryError("duplicate_model_alias")
        if self.key_ref is not None:
            if not isinstance(self.key_ref, str) or not _KEY_REF.fullmatch(self.key_ref):
                raise RegistryError("invalid_key_ref")
            _check_no_secret(self.key_ref)
        if type(self.enabled) is not bool:
            raise RegistryError("invalid_enabled")

    def ref(self, alias: str) -> str:
        return f"{self.provider_id}/{alias}"

    @property
    def refs(self) -> tuple[str, ...]:
        return tuple(self.ref(alias) for alias in self.models)


@dataclass(frozen=True)
class RegistrySnapshot:
    """Неизменяемый срез реестра с версией — единица кэширования и роутинга."""

    version: int
    providers: tuple[ProviderSpec, ...]
    defaults: Mapping[str, str]
    disabled: Mapping[str, frozenset[str]]

    def provider(self, provider_id: str) -> ProviderSpec | None:
        for spec in self.providers:
            if spec.provider_id == provider_id:
                return spec
        return None

    def has_ref(self, ref: str) -> bool:
        return self.provider_for_ref(ref) is not None

    def provider_for_ref(self, ref: str) -> ProviderSpec | None:
        if not isinstance(ref, str) or "/" not in ref:
            return None
        provider_id, alias = ref.split("/", 1)
        spec = self.provider(provider_id)
        if spec is None or alias not in spec.models:
            return None
        return spec

    def refs(self) -> tuple[str, ...]:
        return tuple(ref for spec in self.providers for ref in spec.refs)

    def is_enabled(self, provider_id: str, scope: str) -> bool:
        spec = self.provider(provider_id)
        if spec is None or not spec.enabled:
            return False
        if provider_id in self.disabled.get(GLOBAL_SCOPE, frozenset()):
            return False
        return provider_id not in self.disabled.get(scope, frozenset())

    def ref_enabled(self, ref: str, scope: str) -> bool:
        spec = self.provider_for_ref(ref)
        return spec is not None and self.is_enabled(spec.provider_id, scope)

    def default_for(self, scope: str) -> tuple[str | None, str | None]:
        """(дефолт, источник): скоупный дефолт важнее глобального; источник виден явно."""
        if scope != GLOBAL_SCOPE and scope in self.defaults:
            return self.defaults[scope], "scope"
        if GLOBAL_SCOPE in self.defaults:
            return self.defaults[GLOBAL_SCOPE], "global"
        return None, None


class ProviderRegistry:
    """Живой реестр: горячая регистрация, скоупные переопределения, версия для кэша."""

    def __init__(
        self,
        *,
        providers: Iterable[ProviderSpec] = (),
        default: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, ProviderSpec] = {}
        self._defaults: dict[str, str] = {}
        self._disabled: dict[str, frozenset[str]] = {}
        self._version = 0
        for spec in providers:
            self.register(spec)
        if default is not None:
            self.set_default(default)

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def _bump(self) -> int:
        self._version += 1
        return self._version

    def register(self, spec: ProviderSpec, *, replace: bool = False) -> int:
        """Горячая регистрация без рестарта; повтор без `replace` — ошибка."""
        if not isinstance(spec, ProviderSpec):
            raise RegistryError("invalid_spec")
        with self._lock:
            if spec.provider_id in self._providers and not replace:
                raise RegistryError("provider_exists")
            self._providers[spec.provider_id] = spec
            return self._bump()

    def unregister(self, provider_id: str) -> int:
        with self._lock:
            if provider_id not in self._providers:
                raise RegistryError("unknown_provider")
            del self._providers[provider_id]
            self._defaults = {
                scope: ref for scope, ref in self._defaults.items()
                if not ref.startswith(f"{provider_id}/")
            }
            self._disabled = {
                scope: ids - {provider_id} for scope, ids in self._disabled.items()
            }
            return self._bump()

    def set_default(self, ref: str, *, scope: str = GLOBAL_SCOPE) -> int:
        """Дефолт global или скоупа; ссылка обязана существовать в реестре."""
        _check_scope(scope)
        with self._lock:
            if self._provider_for_ref(ref) is None:
                raise RegistryError("unknown_default_ref")
            if self._defaults.get(scope) == ref:
                return self._version
            self._defaults[scope] = ref
            return self._bump()

    def clear_default(self, *, scope: str = GLOBAL_SCOPE) -> int:
        _check_scope(scope)
        with self._lock:
            if scope not in self._defaults:
                return self._version
            del self._defaults[scope]
            return self._bump()

    def set_provider_enabled(self, provider_id: str, *, enabled: bool, scope: str = GLOBAL_SCOPE) -> int:
        """Скоупное переопределение доступности провайдера (global — для всех скоупов)."""
        _check_scope(scope)
        if type(enabled) is not bool:
            raise RegistryError("invalid_enabled")
        with self._lock:
            if provider_id not in self._providers:
                raise RegistryError("unknown_provider")
            current = self._disabled.get(scope, frozenset())
            wanted = current - {provider_id} if enabled else current | {provider_id}
            if wanted == current:
                return self._version
            if wanted:
                self._disabled[scope] = wanted
            else:
                self._disabled.pop(scope, None)
            return self._bump()

    def _provider_for_ref(self, ref: str) -> ProviderSpec | None:
        if not isinstance(ref, str) or "/" not in ref:
            return None
        provider_id, alias = ref.split("/", 1)
        spec = self._providers.get(provider_id)
        if spec is None or alias not in spec.models:
            return None
        return spec

    def snapshot(self) -> RegistrySnapshot:
        with self._lock:
            return RegistrySnapshot(
                version=self._version,
                providers=tuple(self._providers[key] for key in sorted(self._providers)),
                defaults=MappingProxyType(dict(self._defaults)),
                disabled=MappingProxyType({scope: frozenset(ids) for scope, ids in self._disabled.items()}),
            )


class SnapshotCache:
    """Кэш снимка по версии: пока версия не изменилась, возвращается тот же объект."""

    def __init__(self) -> None:
        self._snapshot: RegistrySnapshot | None = None

    def get(self, registry: ProviderRegistry) -> RegistrySnapshot:
        current = self._snapshot
        if current is None or current.version != registry.version:
            current = registry.snapshot()
            self._snapshot = current
        return current


@dataclass(frozen=True)
class RoutingDecision:
    """Кто ответил и почему; fallback существует только с причиной и отличным таргетом."""

    scope: str
    requested_ref: str | None
    answered_by: str
    provider_id: str
    kind: ProviderKind
    source: str
    fallback: bool
    fallback_reason: str | None
    registry_version: int

    def __post_init__(self) -> None:
        if self.fallback:
            if not self.fallback_reason or not self.requested_ref or self.answered_by == self.requested_ref:
                raise RoutingError("unmarked_fallback")
        elif self.fallback_reason is not None:
            raise RoutingError("unmarked_fallback")

    def marking(self) -> dict[str, object]:
        """Машиночитаемая пометка ответа: кто ответил, скоуп, fallback и версия реестра."""
        return {
            "answered_by": self.answered_by,
            "provider_id": self.provider_id,
            "kind": self.kind.value,
            "scope": self.scope,
            "requested_ref": self.requested_ref,
            "source": self.source,
            "fallback": self.fallback,
            "fallback_reason": self.fallback_reason,
            "registry_version": self.registry_version,
        }


def _decision(
    snapshot: RegistrySnapshot,
    scope: str,
    ref: str,
    *,
    requested_ref: str | None,
    source: str,
    fallback: bool = False,
    fallback_reason: str | None = None,
) -> RoutingDecision:
    spec = snapshot.provider_for_ref(ref)
    if spec is None:
        raise RoutingError("unknown_target")
    return RoutingDecision(
        scope=scope,
        requested_ref=requested_ref,
        answered_by=ref,
        provider_id=spec.provider_id,
        kind=spec.kind,
        source=source,
        fallback=fallback,
        fallback_reason=fallback_reason,
        registry_version=snapshot.version,
    )


def _fallback_target(snapshot: RegistrySnapshot, scope: str, excluded: str) -> tuple[str, str] | None:
    """Единственная ступень fallback — дефолт скоупа, затем глобальный; только включённый."""
    for candidate_scope in (scope, GLOBAL_SCOPE):
        ref = snapshot.defaults.get(candidate_scope)
        if ref and ref != excluded and snapshot.ref_enabled(ref, scope):
            return ref, candidate_scope
    return None


def route(
    snapshot: RegistrySnapshot,
    scope: str,
    *,
    profile_ref: str | None = None,
    allow_fallback: bool = True,
) -> RoutingDecision:
    """Явный роутинг профиля в скоупе. Неизвестный профиль — ошибка, без подмены.

    * профиль задан и доступен → ответ им (`source="profile"`);
    * профиль задан, но выключен в скоупе → помеченный fallback на дефолт
      (`allow_fallback=False` запрещает и это — ошибка);
    * профиль не задан → дефолт скоупа, иначе глобальный дефолт; источник виден в `source`;
    * дефолт скоупа выключен → помеченный fallback на глобальный дефолт;
    * ничего доступного нет → `RoutingError`, скрытой подмены нет.
    """
    _check_scope(scope)
    if profile_ref is not None:
        if not snapshot.has_ref(profile_ref):
            raise RoutingError("unknown_profile")
        if snapshot.ref_enabled(profile_ref, scope):
            return _decision(snapshot, scope, profile_ref, requested_ref=profile_ref, source="profile")
        if not allow_fallback:
            raise RoutingError("profile_disabled")
        target = _fallback_target(snapshot, scope, excluded=profile_ref)
        if target is None:
            raise RoutingError("no_fallback_available")
        ref, _ = target
        return _decision(
            snapshot, scope, ref, requested_ref=profile_ref, source="fallback",
            fallback=True, fallback_reason="profile_disabled_in_scope",
        )
    ref, origin = snapshot.default_for(scope)
    if ref is None:
        raise RoutingError("no_default")
    if snapshot.ref_enabled(ref, scope):
        source = "scope_default" if origin == "scope" else "global_default"
        return _decision(snapshot, scope, ref, requested_ref=None, source=source)
    if origin != "scope":
        raise RoutingError("default_disabled")
    if not allow_fallback:
        raise RoutingError("scope_default_disabled")
    target = _fallback_target(snapshot, scope, excluded=ref)
    if target is None:
        raise RoutingError("no_fallback_available")
    fallback_ref, _ = target
    return _decision(
        snapshot, scope, fallback_ref, requested_ref=ref, source="fallback",
        fallback=True, fallback_reason="scope_default_disabled",
    )


@dataclass(frozen=True)
class RoutedResponse:
    """Ответ с обязательной пометкой, кто ответил; fallback не отделим от причины."""

    text: str
    decision: RoutingDecision
    extra: Mapping[str, object] = field(default_factory=dict)

    @property
    def answered_by(self) -> str:
        return self.decision.answered_by

    @property
    def fallback(self) -> bool:
        return self.decision.fallback

    def marking(self) -> dict[str, object]:
        return self.decision.marking()


def mark_response(text: str, decision: RoutingDecision, **extra: object) -> RoutedResponse:
    return RoutedResponse(text=text, decision=decision, extra=MappingProxyType(dict(extra)))


def require_fallback_marked(response: RoutedResponse) -> None:
    """Страж доставки: fallback-ответ без пометки и причины не выпускается наружу."""
    decision = response.decision
    if decision.fallback and (not decision.fallback_reason or decision.answered_by == decision.requested_ref):
        raise RoutingError("unmarked_fallback")
    if response.marking().get("answered_by") != decision.answered_by:
        raise RoutingError("unmarked_fallback")


class ProfileRouter(AuthzMixin):
    """Роутинг профилей с допуском из allowlist и поверх существующих проверок доступа.

    `access_check` — дополнительная проверка (например, verdict `bot.access.authorize`
    должен быть `owner`); она не заменяется allowlist и не ослабляется им.
    """

    def __init__(
        self,
        registry: ProviderRegistry,
        *,
        allowlist: Allowlist | None = None,
        access_check: Callable[[int | None, int | None], bool] | None = None,
    ) -> None:
        self._registry = registry
        self._allowlist = allowlist if allowlist is not None else Allowlist()
        self._access_check = access_check

    @property
    def registry(self) -> ProviderRegistry:
        return self._registry

    def route(
        self,
        scope: str,
        *,
        chat_id: int | None,
        user_id: int | None,
        profile_ref: str | None = None,
        allow_fallback: bool = True,
    ) -> RoutingDecision:
        self.check_allowlist(chat_id=chat_id, user_id=user_id)
        if self._access_check is not None and not self._access_check(chat_id, user_id):
            raise AuthzError("access_denied")
        return route(
            self._registry.snapshot(), scope,
            profile_ref=profile_ref, allow_fallback=allow_fallback,
        )

    def respond(
        self,
        scope: str,
        *,
        chat_id: int | None,
        user_id: int | None,
        text: str,
        profile_ref: str | None = None,
        allow_fallback: bool = True,
    ) -> RoutedResponse:
        decision = self.route(
            scope, chat_id=chat_id, user_id=user_id,
            profile_ref=profile_ref, allow_fallback=allow_fallback,
        )
        response = mark_response(text, decision)
        require_fallback_marked(response)
        return response
