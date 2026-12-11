"""LLM-профили (`S134-04`): сохранённые маршруты, смена посреди сессии и проверка бэкендом.

Профиль — это обычный `ModelConfig` из секции `[profiles.<name>]`; переключение
(команда `/model <profile>` в чате или действие `switch_llm` у агента) сначала
спрашивает бэкенд (`GET /models`), и только при успешной проверке маршрут
применяется. Ошибка — одна понятная строка; профиль не применяется.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from harness.config import Config, ConfigError, ModelConfig
from harness.model import HttpModel, Model

MAX_PROFILES = 32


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


__all__ = [
    "MAX_PROFILES",
    "ProfileError",
    "SwitchResult",
    "build_profile_model",
    "describe_profiles",
    "probe_profile",
    "profile_names",
    "profiles_payload",
    "resolve_profile",
    "switch_profile",
]
