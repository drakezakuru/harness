"""Scoped provider/adapter registry: ARCH-1 and ARCH-2 of the verified spec."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Generic, Optional, TypeVar

T = TypeVar("T")


def normalize_scope(scope: Optional[str]) -> Optional[str]:
    value = str(scope).strip() if scope is not None else ""
    return value or None


class RegistryError(ValueError):
    """A registration could not be accepted."""


class ScopedRegistry(Generic[T]):
    """Global map overlaid by per-scope maps, with cache generations and CAS restore."""

    def __init__(
        self,
        *,
        label: str = "provider",
        provider_cls: type = object,
        normalize: Callable[[str], str] = str.strip,
        builtin_names: frozenset[str] = frozenset(),
        on_builtin_collision: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.label = label
        self.provider_cls = provider_cls
        self.normalize = normalize
        self.builtin_names = builtin_names
        self.on_builtin_collision = on_builtin_collision
        self._providers: dict[str, T] = {}
        self._scoped_providers: dict[str, dict[str, T]] = {}
        self._generation = 0
        self._scoped_generations: dict[str, int] = {}
        self._lock = threading.RLock()

    def _target(self, scope: Optional[str], *, create: bool) -> dict[str, T]:
        scope = normalize_scope(scope)
        if scope is None:
            return self._providers
        if create:
            return self._scoped_providers.setdefault(scope, {})
        return self._scoped_providers.get(scope, {})

    def _bump(self, scope: Optional[str]) -> None:
        scope = normalize_scope(scope)
        if scope is None:
            self._generation += 1
        else:
            self._scoped_generations[scope] = self._scoped_generations.get(scope, 0) + 1

    def register(self, provider: T, *, scope: Optional[str] = None) -> bool:
        if not isinstance(provider, self.provider_cls):
            raise TypeError(
                f"{self.label} expects a {self.provider_cls.__name__} instance, "
                f"got {type(provider).__name__}"
            )
        raw_name = getattr(provider, "name", None)
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"{self.label} .name must be a non-empty string")
        key = self.normalize(raw_name)
        if key in self.builtin_names:
            if self.on_builtin_collision is not None:
                self.on_builtin_collision(key)
            return False
        with self._lock:
            target = self._target(scope, create=True)
            existed = key in target
            target[key] = provider
            self._bump(scope)
        return existed

    def get(self, name: str, *, scope: Optional[str] = None) -> Optional[T]:
        if not isinstance(name, str):
            return None
        key = self.normalize(name)
        with self._lock:
            active = normalize_scope(scope)
            scoped = self._scoped_providers.get(active or "", {}) if active else {}
            if key in scoped:
                return scoped[key]
            return self._providers.get(key)

    def merged(self, *, scope: Optional[str] = None) -> dict[str, T]:
        with self._lock:
            merged = dict(self._providers)
            active = normalize_scope(scope)
            if active:
                merged.update(self._scoped_providers.get(active, {}))
            return merged

    def generation(self, *, scope: Optional[str] = None) -> tuple[int, int]:
        active = normalize_scope(scope)
        with self._lock:
            return self._generation, self._scoped_generations.get(active or "", 0)

    def snapshot(self, name: str, *, scope: Optional[str] = None) -> Optional[T]:
        with self._lock:
            return self._target(scope, create=False).get(self.normalize(name))

    def restore(
        self,
        name: str,
        current: T,
        previous: Optional[T],
        *,
        scope: Optional[str] = None,
    ) -> bool:
        key = self.normalize(name)
        with self._lock:
            target = self._target(scope, create=True)
            if key not in target or target[key] is not current:
                return False
            if previous is None:
                target.pop(key, None)
            else:
                target[key] = previous
            self._bump(scope)
            if normalize_scope(scope) is not None and not target:
                self._scoped_providers.pop(normalize_scope(scope), None)
            return True

    def reset(self) -> None:
        with self._lock:
            self._providers.clear()
            self._scoped_providers.clear()
            self._scoped_generations.clear()
            self._generation += 1


@dataclass
class AdapterEntry:
    """Metadata and real callables for one platform adapter (ARCH-2)."""

    name: str
    adapter_factory: Callable[[Any], Any]
    check_fn: Callable[[], bool]
    validate_config: Optional[Callable[[Any], bool]] = None
    ensure_deps_fn: Optional[Callable[[], bool]] = None
    trusted_inbound: bool = False
    required_env: list[str] = field(default_factory=list)


def create_adapter(entry: AdapterEntry, config: Any) -> Optional[Any]:
    """check_fn -> ensure_deps_fn -> validate_config -> factory; never raises."""
    def probe(fn: Callable[[], Any]) -> bool:
        try:
            return bool(fn())
        except Exception:
            return False

    deps_ok = probe(entry.check_fn)
    if not deps_ok and entry.ensure_deps_fn is not None:
        deps_ok = probe(entry.ensure_deps_fn)
    if not deps_ok:
        return None
    if entry.validate_config is not None and not probe(lambda: entry.validate_config(config)):
        return None
    try:
        return entry.adapter_factory(config)
    except Exception:
        return None
