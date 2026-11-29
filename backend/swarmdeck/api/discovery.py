"""Автоподхват роутеров из пакета `swarmdeck.api.routes`.

Зачем: раньше каждый новый экран требовал правки одного списка на 40 строк в `api/app.py`.
Из-за этого агенты не могли писать в общий файл, и код оставался в отчётах вместо репозитория.

Правило: модуль в `api/routes/` с атрибутом `router` (APIRouter) подключается сам.
Модуль с `agent_router` подключается ещё раз как агентская поверхность.

Порядок подключения — по имени модуля. Если конкретный маршрут должен идти раньше
другого (перекрытие путей), это задаётся в `_ORDER`, а не порядком в списке импортов.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from types import ModuleType

log = logging.getLogger("swarmdeck.api.routes")

# Модули, которым нужен приоритет при перекрытии путей. Остальные — по алфавиту.
_ORDER = ("telegram",)

# Служебные модули, которые не являются роутерами.
_SKIP = frozenset({"__init__", "__pycache__"})


def discover_routers(package: str = "swarmdeck.api.routes") -> list[ModuleType]:
    """Импортировать все модули пакета и вернуть те, у которых есть `router`."""
    base = importlib.import_module(package)
    found: dict[str, ModuleType] = {}
    for info in pkgutil.iter_modules(base.__path__):
        if info.name in _SKIP or info.ispkg:
            continue
        try:
            module = importlib.import_module(f"{package}.{info.name}")
        except Exception:  # noqa: BLE001 — сломанный модуль не должен валить всё приложение
            log.exception("роутер %s не импортирован", info.name)
            continue
        if getattr(module, "router", None) is None:
            continue
        found[info.name] = module
    ordered = [found[name] for name in _ORDER if name in found]
    ordered += [module for name, module in sorted(found.items()) if name not in _ORDER]
    return ordered
