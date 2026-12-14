"""LLM-профили (`S134-04`): сохранённые маршруты, смена посреди сессии и проверка бэкендом.

Профиль — это обычный `ModelConfig` из секции `[profiles.<name>]`; переключение
(команда `/model <profile>` в чате или действие `switch_llm` у агента) сначала
спрашивает бэкенд (`GET /models`), и только при успешной проверке маршрут
применяется. Ошибка — одна понятная строка; профиль не применяется.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .config import (
    Config,
    ConfigError,
    ModelConfig,
    format_env_secret_ref,
    validate_secret_ref,
)
from .model import HttpModel, Model

MAX_PROFILES = 32
DEFAULT_VALIDATE_MIN_INTERVAL_S = 10.0


class ProfileError(ValueError):
    """Неизвестный или неприменимый LLM-профиль."""


def profile_names(cfg: Config) -> tuple[str, ...]:
    return tuple(sorted(cfg.model_profiles))


def resolve_profile(cfg: Config, name: str) -> ModelConfig:
    """Найти профиль по имени; неизвестное имя — понятная ошибка со списком доступных."""
    profile = cfg.model_profiles.get(name) if isinstance(name, str) else None
    if profile is None:
        known = ", ".join(profile_names(cfg)) or "(профилей нет)"
        raise ProfileError(f"неизвестный LLM-профиль {name!r}; сохранённые профили: {known}")
    return profile


def build_profile_model(route: ModelConfig) -> HttpModel:
    """Новый транспорт под профиль: те же параметры ретраев, что у основного маршрута."""
    return HttpModel(route, retry_max=route.retry_max, retry_base_s=route.retry_base_s)


def probe_profile(route: ModelConfig, *, timeout: float = 10.0) -> tuple[bool, str]:
    """Проверить маршрут профиля запросом `/models`; вернуть `(ok, понятная строка)`.

    Недоступный эндпоинт и настроенный Model ID, отсутствующий в каталоге, —
    ошибка: профиль с несуществующей моделью не должен применяться молча.
    Некорректный или пустой каталог не считается доказательством ошибки (шлюзы
    вправе не перечислять модели), но состояние попадает в текст результата.
    """
    try:
        model = HttpModel(route)
        catalog = model.diagnose_catalog(timeout=timeout)
    except ConfigError as exc:
        return False, f"ключ профиля не прочитан: {exc}"
    except (OSError, ValueError) as exc:
        return False, f"профиль не проверен: {type(exc).__name__}"
    if not catalog.reachable:
        return False, f"эндпоинт профиля недоступен: {catalog.detail}"
    if catalog.state == "model_not_listed":
        return False, f"модель {route.model!r} отсутствует в каталоге {route.base_url} (/models)"
    return True, f"{route.base_url} → {route.model} ({catalog.state})"


@dataclass(frozen=True)
class SwitchResult:
    ok: bool
    detail: str
    model: Model | None = None
    config: ModelConfig | None = None
    name: str = ""


def switch_profile(cfg: Config, name: str, *, timeout: float = 10.0) -> SwitchResult:
    """Проверить профиль бэкендом и построить транспорт; при ошибке ничего не применять."""
    try:
        route = resolve_profile(cfg, name)
    except ProfileError as exc:
        return SwitchResult(False, str(exc), name=name)
    ok, detail = probe_profile(route, timeout=timeout)
    if not ok:
        return SwitchResult(False, f"профиль {name!r} не применён: {detail}", name=name)
    try:
        model = build_profile_model(route)
    except ConfigError as exc:
        return SwitchResult(False, f"профиль {name!r} не применён: ключ не прочитан: {exc}", name=name)
    return SwitchResult(True, detail, model=model, config=route, name=name)


def describe_profiles(cfg: Config) -> str:
    """Строка для `/model` без аргумента и справки: имена и маршруты, без ключей."""
    if not cfg.model_profiles:
        return "сохранённых LLM-профилей нет"
    return "; ".join(f"{name} → {route.base_url} ({route.model})"
                     for name, route in sorted(cfg.model_profiles.items()))


def profiles_payload(cfg: Config) -> dict[str, Any]:
    """Машинный список профилей без значений ключей (пути key_file — указатели)."""
    return {
        name: {"base_url": route.base_url, "model": route.model, "key_file": route.key_file}
        for name, route in sorted(cfg.model_profiles.items())
    }


def format_profile_secret_ref(ref: str | None, *, env_var: str | None = None) -> str | None:
    """Validate/format a disk-safe secret pointer for a saved profile (`H08-S05-04`).

    When `env_var` is given, returns `env:<VAR_NAME>` so only the variable name is
    persisted on disk, never the secret value.
    """
    if env_var is not None:
        return format_env_secret_ref(env_var)
    if ref is None:
        return None
    return validate_secret_ref(ref, section="profiles")


@dataclass(frozen=True)
class KeyValidationResult:
    """Result of an optional 1-step key/route validity check on save (`H08-S08-12`)."""

    ok: bool
    detail: str
    skipped: bool = False
    rate_limited: bool = False
    retry_after_s: float | None = None


class RouteValidationRateLimiter:
    """Per-route/profile minimum-interval rate limiter for save-time validity checks (`H08-S08-12`)."""

    def __init__(
        self,
        *,
        min_interval_s: float = DEFAULT_VALIDATE_MIN_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._last_checked: dict[str, float] = {}

    def check_and_record(self, route_key: str) -> tuple[bool, float]:
        now = self._clock()
        with self._lock:
            prev = self._last_checked.get(route_key)
            if prev is not None and self._min_interval_s > 0.0:
                elapsed = now - prev
                if elapsed < self._min_interval_s:
                    return False, max(0.0, self._min_interval_s - elapsed)
            self._last_checked[route_key] = now
            return True, 0.0

    def reset(self, route_key: str | None = None) -> None:
        with self._lock:
            if route_key is None:
                self._last_checked.clear()
            else:
                self._last_checked.pop(route_key, None)


_DEFAULT_VALIDATION_LIMITER = RouteValidationRateLimiter()


def validate_route_on_save(
    route: ModelConfig,
    *,
    offline: bool = False,
    skip_check: bool = False,
    timeout: float = 10.0,
    rate_limiter: RouteValidationRateLimiter | None = None,
    route_key: str | None = None,
    probe_fn: Callable[[ModelConfig, float], tuple[bool, str]] | None = None,
) -> KeyValidationResult:
    """Optional minimal 1-step key/route validity check with rate limiting (`H08-S08-12`).

    - Skipped cleanly when `offline=True` or `skip_check=True` (no network call, no rate-limit charge).
    - Rate-limited per route/profile to avoid spamming provider endpoints on rapid saves.
    - Uses `/models` probe (`probe_profile`) by default — minimal 1-step, zero billable generation.
    """
    if offline or skip_check:
        reason = "offline" if offline else "skip_check"
        return KeyValidationResult(ok=True, detail=f"проверка маршрута пропущена ({reason})", skipped=True)
    key = route_key or f"{route.base_url.rstrip('/')}|{route.model}"
    limiter = _DEFAULT_VALIDATION_LIMITER if rate_limiter is None else rate_limiter
    allowed, wait_s = limiter.check_and_record(key)
    if not allowed:
        return KeyValidationResult(
            ok=False,
            detail=f"проверка маршрута ограничена по частоте; повторите через {wait_s:.1f}s",
            rate_limited=True,
            retry_after_s=wait_s,
        )
    if probe_fn is not None:
        ok, detail = probe_fn(route, timeout)
    else:
        ok, detail = probe_profile(route, timeout=timeout)
    return KeyValidationResult(ok=ok, detail=detail)


__all__ = [
    "DEFAULT_VALIDATE_MIN_INTERVAL_S",
    "KeyValidationResult",
    "MAX_PROFILES",
    "ProfileError",
    "RouteValidationRateLimiter",
    "SwitchResult",
    "build_profile_model",
    "describe_profiles",
    "format_profile_secret_ref",
    "probe_profile",
    "profile_names",
    "profiles_payload",
    "resolve_profile",
    "switch_profile",
    "validate_route_on_save",
]
