"""T-14: поверхность порта агента. Каждый метод `AgentPort` обязан быть у `JournalingPort` и у любой другой обёртки.

Баг save_key (обёртка не получила новый метод) прошёл 5344 теста и упал в проде: тесты подставляли свой порт и
обёртку не затрагивали. Этот тест сверяет интерфейс с реализациями, а не поведение.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import swarmdeck
from swarmdeck.agents.journaling import JournalingPort
from swarmdeck.agents.loop import AgentPort
from swarmdeck.agents.service_port import ServicePort


def _port_methods() -> set[str]:
    return {name for name, _ in inspect.getmembers(AgentPort, inspect.isfunction) if not name.startswith("_")}


def _all_classes():
    for info in pkgutil.walk_packages(swarmdeck.__path__, "swarmdeck."):
        try:
            module = importlib.import_module(info.name)
        except Exception:  # noqa: BLE001 — модуль с недостающей внешней зависимостью не должен ронять обход
            continue
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ == module.__name__:
                yield cls


def _wrappers() -> set[type]:
    """Обёртка порта — класс, который принимает `inner: AgentPort` в конструкторе и держит его."""
    found: set[type] = set()
    for cls in _all_classes():
        if cls is AgentPort:
            continue
        params = inspect.signature(cls.__init__).parameters if "__init__" in cls.__dict__ else {}
        annotated = [p for p in params.values() if "AgentPort" in str(p.annotation)]
        if annotated:
            found.add(cls)
    return found


def test_the_port_protocol_is_not_empty():
    methods = _port_methods()
    assert {"save_key", "feed_read", "telegram_action", "finish", "chat"} <= methods


def test_journaling_port_implements_every_agent_port_method():
    missing = sorted(name for name in _port_methods() if not callable(getattr(JournalingPort, name, None)))
    assert missing == [], f"JournalingPort не реализует: {missing}"


def test_service_port_implements_every_agent_port_method():
    missing = sorted(name for name in _port_methods() if not callable(getattr(ServicePort, name, None)))
    assert missing == [], f"ServicePort не реализует: {missing}"


def test_every_port_wrapper_implements_every_agent_port_method_with_the_same_signature():
    wrappers = _wrappers()
    assert JournalingPort in wrappers, "обход не нашёл JournalingPort — тест ослеп"
    problems: list[str] = []
    for cls in wrappers:
        for name in sorted(_port_methods()):
            impl = getattr(cls, name, None)
            if not callable(impl):
                problems.append(f"{cls.__name__}.{name}: нет метода")
                continue
            if not inspect.iscoroutinefunction(impl):
                problems.append(f"{cls.__name__}.{name}: не async")
            proto = [p for p in inspect.signature(getattr(AgentPort, name)).parameters if p != "self"]
            have = [p for p in inspect.signature(impl).parameters if p != "self"]
            if proto != have:
                problems.append(f"{cls.__name__}.{name}: параметры {have} вместо {proto}")
    assert problems == [], problems
