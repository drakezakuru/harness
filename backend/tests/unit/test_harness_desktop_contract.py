"""Stage 10-D3: the desktop bridge contract against the PRODUCTION backend (no database, no network).

`harness-app/src/shared/bridge-contract.json` names the owner-API routes each desktop operation ends up calling (through the installed
CLI). Every such route must exist on the real FastAPI app with the declared method, the request bodies the desktop-driven CLI sends
must validate against the production WIRE DTOs, and the desktop must not add a route or a credential path of its own.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqwidix.owner_client import HttpSwarmdeckClient

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.c02_commands import CancelPayload, CreateTaskPayload, PausePayload
from swarmdeck.wire.envelope import CommandEnvelope

CONTRACT = json.loads((Path(__file__).resolve().parents[3] / "harness-app" / "src" / "shared" / "bridge-contract.json").read_text("utf-8"))
OPS = CONTRACT["operations"]
OWNER, NODE, CHAT, TASK = (uuid.UUID(int=i) for i in (1001, 1002, 1003, 1004))
REF = "rev-" + "a" * 32 + "-g1"


def normalise(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


@pytest.fixture(scope="module")
def backend_routes() -> set[tuple[str, str]]:
    auth = SimpleNamespace(authenticate=AsyncMock(return_value=AuthContext(
        principal_id=OWNER, principal_kind=PrincipalKind.owner, owner_id=OWNER)))
    app = create_app(object(), auth)
    found: set[tuple[str, str]] = set()
    for route in app.routes:
        for effective in (route.effective_route_contexts() if hasattr(route, "effective_route_contexts") else [route]):
            path = getattr(effective, "path", None)
            for method in getattr(effective, "methods", None) or ():
                if path:
                    found.add((method, normalise(path)))
    return found


def declared_routes() -> list[tuple[str, str, str]]:
    out = []
    for name, spec in OPS.items():
        for entry in spec.get("routes", []):
            if "<catalog row path>" in entry:
                continue
            method, path = entry.split(" ", 1)
            out.append((name, method, normalise(path)))
    return out


def test_the_contract_declares_routes_for_every_server_operation():
    with_routes = {name for name, _, _ in declared_routes()}
    for name in ("task.list", "task.status", "task.tree", "task.run", "task.steer", "task.pause", "task.unpause", "task.cancel",
                 "task.follow", "task.reopen", "sync.upload", "sync.download", "server.status", "server.worker", "server.check"):
        assert name in with_routes, name


@pytest.mark.parametrize("name,method,path", declared_routes())
def test_every_declared_route_exists_on_the_production_app(name, method, path, backend_routes):
    assert (method, path) in backend_routes, f"{name}: {method} {path} is not served by the backend"


def test_desktop_adds_no_route_credential_or_token_endpoint():
    """The renderer never talks to the server: no operation names a URL, and auth goes only through the CLI's login route."""
    for name, spec in OPS.items():
        assert not any(t.startswith(("http://", "https://")) for t in spec.get("argv", ())), name
        for entry in spec.get("routes", []):
            assert not re.search(r"/(token|apikey|api-key|bearer)", entry, re.IGNORECASE), entry
    assert ("POST /api/auth/login") in OPS["task.list"]["routes"]


# ---- the bodies the desktop-driven CLI sends validate against the production DTOs ----------------------------------------------------

class Recorder(HttpSwarmdeckClient):
    def __init__(self):
        super().__init__("https://owner.invalid")
        self.sent: list[tuple[str, str, dict | None]] = []
        self.reply: dict = {}
        self._csrf = "c"

    def _req(self, method, path, body=None, *, authenticated=True):
        self.sent.append((method, path, body))
        return self.reply


def test_run_request_matches_the_create_task_dto():
    rec = Recorder()
    command_id = str(uuid.uuid4())
    rec.reply = {"status": "completed", "entity_ref": {"type": "task", "id": str(TASK)}}
    rec.create_task(command_id, "сделай задачу", node_id=str(NODE), chat_session_id=str(CHAT), workspace_revision=REF)
    (method, path, body), = rec.sent
    assert (method, path) == ("POST", "/api/tasks")
    envelope = CommandEnvelope.model_validate(body)
    payload = CreateTaskPayload.model_validate(envelope.payload)
    assert payload.execution == "harness" and str(payload.server_id) == str(NODE) and payload.goal == "сделай задачу"
    assert str(envelope.command_id) == command_id and envelope.expected_revision is None


@pytest.mark.parametrize("op,action,payload_cls", [("task.pause", "pause", PausePayload), ("task.cancel", "cancel", CancelPayload)])
def test_control_requests_match_the_command_dtos(op, action, payload_cls):
    rec = Recorder()
    rec.reply = {"status": "completed", "entity_ref": {"type": "task", "id": str(TASK)}}
    command_id = str(uuid.uuid4())
    if action == "pause":
        rec.pause_task(str(TASK), command_id, "3", "owner pause")
    else:
        rec.cancel_task(str(TASK), command_id, "3", subtree=False)
    (method, path, body), = rec.sent
    assert (method, path) == ("POST", f"/api/tasks/{TASK}/{action}")
    assert any(e == f"POST /api/tasks/{{task_id}}/{action}" for e in OPS[op]["routes"])
    envelope = CommandEnvelope.model_validate(body)
    payload_cls.model_validate(envelope.payload)
    assert envelope.expected_revision == "3"


def test_steer_request_is_the_idempotent_override_form_the_desktop_always_uses():
    """The desktop passes --override-id on every steer, so a repeated request after an unknown outcome is the same server override."""
    assert "--override-id" in OPS["task.steer"]["argv"] and "overrideId" in OPS["task.steer"]["params"]
    rec = Recorder()
    override = str(uuid.uuid4())
    rec.reply = {"override_id": override, "kind": "steer", "pending": True}
    rec.steer(str(TASK), "сначала тесты", override_id=override)
    (method, path, body), = rec.sent
    assert (method, path) == ("POST", f"/api/v1/royal/tasks/{TASK}/steer")
    assert body == {"text": "сначала тесты", "kind": "steer", "override_id": override}


def test_exit_code_classification_the_desktop_relies_on_is_stable():
    from sqwidix.client_session import classify
    from sqwidix.owner_client import OwnerClientError

    table = {int(k): v for k, v in CONTRACT["exitCodes"].items()}
    cases = {
        "auth": OwnerClientError(status=401, code="unauthenticated", login_required=True),
        "conflict": OwnerClientError(status=409, code="stale_revision"),
        "unavailable": OwnerClientError(status=None, code="network_error", retryable=True),
        "unknown": OwnerClientError(status=None, code="network_error", outcome_unknown=True),
        "usage": OwnerClientError(status=404, code="not_found"),
    }
    for category, exc in cases.items():
        assert table[classify(exc)[0]] == category
