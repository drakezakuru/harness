"""OpenAPI operation IDs unique across the two roy route modules.

Both `swarmdeck.api.routes.roy_control` and `swarmdeck.roy_control.routes` register
`create_job`/`cancel_job`/`retry_job`. Route precedence is unchanged (core router is
included last and shadows the panel copies for identical path+method); only the
generated operation IDs were ambiguous. This test pins uniqueness and the
intentional shadow mapping instead of relying on FastAPI warnings.
"""

from __future__ import annotations

import uuid

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator

OWNER = uuid.UUID("00000000-0000-0000-0000-000000000001")


def _operations(app) -> dict[str, str]:
    schema = app.openapi()
    result: dict[str, str] = {}
    for path, methods in schema["paths"].items():
        for method, operation in methods.items():
            result[f"{method.upper()} {path}"] = operation["operationId"]
    return result


def test_operation_ids_are_unique_and_jobs_shadowing_is_explicit() -> None:
    operations = _operations(create_app(None, FixedOwnerAuthenticator(OWNER)))

    values = list(operations.values())
    assert len(values) == len(set(values)), "duplicate OpenAPI operationId"

    assert operations["POST /api/roy/jobs"] == "roy_core_create_job"
    assert operations["POST /api/roy/jobs/{job_id}/cancel"] == "roy_core_cancel_job"
    assert operations["POST /api/roy/jobs/{job_id}/retry"] == "roy_core_retry_job"

    # Unrelated owner routes keep their own identifiers (FastAPI may disambiguate
    # colliding names by appending the path; the exact suffix is not the contract).
    assert operations["GET /api/roy/jobs"].startswith("list_jobs")
    assert operations["POST /api/roy/agents/{agent_id}/pause"].startswith("pause_agent")