"""Экспорт OpenAPI панели роя без поднятия БД и приложения.

Запуск из корня репозитория:
    backend/.venv/bin/python backend/scripts/export_roy_openapi.py
Пишет `docs/api/roy-control.openapi.json`; из него `panel/scripts/gen-roy-types.mjs`
собирает `panel/src/royControlTypes.ts`.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI

from swarmdeck.api.routes import roy_control

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "api" / "roy-control.openapi.json"


def main() -> None:
    app = FastAPI(
        title="swarmdeck roy control panel",
        version="0.2.0",
        description="Контракт экранов волны 3: монитор, очередь, настройки, аудит.",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.include_router(roy_control.router)
    spec = app.openapi()
    _add_command_contract(spec)
    spec["servers"] = [{"url": "/", "description": "панель ходит в тот же origin"}]
    spec["info"]["x-source"] = "backend/swarmdeck/api/routes/roy_control.py"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"written {OUT.relative_to(ROOT)}: {len(spec['paths'])} paths")


def _add_command_contract(spec: dict) -> None:
    """FastAPI не видит payload: он читается вручную из конверта C02. Добавляем схемы явно."""
    schemas = spec.setdefault("components", {}).setdefault("schemas", {})
    payload_models = {
        "FeatureFlagsPayload": roy_control.FeatureFlagsPayload,
        "RoySettingsPayload": roy_control.RoySettingsPayload,
        "JobCreatePayload": roy_control.JobCreatePayload,
        "JobActionPayload": roy_control.JobActionPayload,
    }
    for name, model in payload_models.items():
        schemas[name] = model.model_json_schema(ref_template="#/components/schemas/{model}")
    envelope = {
        "type": "object",
        "required": ["schema_version", "command_id", "expected_revision", "payload"],
        "properties": {
            "schema_version": {"const": "0.2"},
            "command_id": {"type": "string", "format": "uuid"},
            "expected_revision": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "payload": {"type": "object"},
        },
    }
    mutations = {
        ("patch", "/api/roy/features"): ("FeatureFlags", "FeatureFlagsPayload", "200"),
        ("patch", "/api/roy/settings"): ("RoySettings", "RoySettingsPayload", "200"),
        ("post", "/api/roy/jobs"): ("RoyJob", "JobCreatePayload", "201"),
        ("post", "/api/roy/jobs/{job_id}/cancel"): ("RoyJob", "JobActionPayload", "200"),
        ("post", "/api/roy/jobs/{job_id}/retry"): ("RoyJob", "JobActionPayload", "201"),
    }
    for (method, path), (result_name, payload_name, status) in mutations.items():
        operation = spec["paths"][path][method]
        envelope_name = f"{payload_name}CommandEnvelope"
        result_schema = f"{result_name}CommandResult"
        schemas[envelope_name] = {
            **envelope,
            "properties": {
                **envelope["properties"],
                "payload": {"$ref": f"#/components/schemas/{payload_name}"},
            },
        }
        schemas[result_schema] = {
            "type": "object",
            "required": ["status", "result"],
            "properties": {
                "status": {"enum": ["completed", "accepted", "rejected"]},
                "result": {"anyOf": [{"$ref": f"#/components/schemas/{result_name}"}, {"type": "null"}]},
            },
        }
        operation["requestBody"] = {
            "required": True,
            "content": {
                "application/json": {"schema": {"$ref": f"#/components/schemas/{envelope_name}"}}
            },
        }
        operation["responses"][status] = {
            "description": "Результат команды C02",
            "content": {
                "application/json": {"schema": {"$ref": f"#/components/schemas/{result_schema}"}}
            },
        }


if __name__ == "__main__":
    main()