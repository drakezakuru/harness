"""Реестр моделей роя (`/etc/swarmdeck/models.json`, управляется `roy-models`) для backend.

Один файл определяет, какие модели существуют, их цены и модель по умолчанию. Здесь — только
чтение: backend ничего в реестр не пишет. Нет файла или он битый — реестр считается пустым,
а проверки, которым он нужен, не блокируют работу (деградация, а не отказ).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

MODELS_FILE_ENV = "ROY_MODELS_FILE"
MODELS_FILE = "/etc/swarmdeck/models.json"
_REF = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}/[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$")


def registry_path(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return env.get(MODELS_FILE_ENV, "").strip() or MODELS_FILE


def load_registry(path: str | os.PathLike[str] | None = None) -> dict[str, Any] | None:
    """Содержимое реестра или `None`, если файла нет, он не читается или не JSON-объект."""
    try:
        data = json.loads(Path(path or registry_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("providers"), dict) else None


def model_refs(registry: Mapping[str, Any] | None) -> list[str]:
    """Все ссылки `провайдер/алиас` в порядке файла."""
    if not registry:
        return []
    refs: list[str] = []
    for provider_id, provider in registry["providers"].items():
        models = provider.get("models") if isinstance(provider, Mapping) else None
        for alias in models if isinstance(models, Mapping) else ():
            ref = f"{provider_id}/{alias}"
            if _REF.match(ref):
                refs.append(ref)
    return refs


def default_ref(registry: Mapping[str, Any] | None) -> str | None:
    value = registry.get("default") if registry else None
    return value if isinstance(value, str) and value in model_refs(registry) else None


def unknown_models(models: list[str], registry: Mapping[str, Any] | None) -> list[str]:
    """Что из `models` не является ссылкой на модель реестра. Без реестра — пусто (нечем проверять)."""
    if registry is None:
        return []
    known = set(model_refs(registry))
    return [item for item in models if item not in known]
