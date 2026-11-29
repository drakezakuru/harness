"""Owner-эндпоинт со списком моделей реестра роя (`/etc/swarmdeck/models.json`).

Панель «Настройки роя» показывает по нему, какие `провайдер/алиас` можно ставить в цепочку запасных
моделей. Цены и upstream-id наружу не отдаются, ключи мостов тем более: только ссылки, признак
«есть цена» и выбранная по умолчанию модель. Реестра нет — `available=false`, панель не блокируется.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services import model_registry

router = APIRouter()


@router.get("/api/roy/model-registry")
async def get_model_registry(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    registry = model_registry.load_registry()
    if registry is None:
        return {"schema_version": "0.2", "available": False, "default": None, "models": []}
    models = []
    for ref in model_registry.model_refs(registry):
        provider, alias = ref.split("/", 1)
        meta = registry["providers"][provider]["models"][alias]
        models.append({"ref": ref, "priced": isinstance(meta, dict) and isinstance(meta.get("price"), list)})
    return {"schema_version": "0.2", "available": True, "default": model_registry.default_ref(registry), "models": models}
