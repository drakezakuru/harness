"""D4: every typed action of `harness.parity_client` against the PRODUCTION backend (no database, no network).

1. Each catalog row (method + path template) is a route of the real FastAPI app.
2. The body the CLI builds for each mutation is accepted by the route's own pydantic model / wire DTO, and the DTO refuses the
   shape the client must never send (unknown field, missing revision).
3. The finance view keeps known / unknown / exposure apart on a payload shaped exactly like the production response models.
"""

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqwidix import parity_client as pc
from pydantic import ValidationError

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes import (
    agent_limits,
    agent_models,
    budget,
    features,
    rollback,
    roy_copies,
    royal,
)
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire import harness_operations as ops
from swarmdeck.wire.c02_commands import AnswerPayload, CancelPayload, PausePayload, ResumePayload
from swarmdeck.wire.c05_approval import ApprovalDecisionPayload
from swarmdeck.wire.envelope import CommandEnvelope

OWNER = uuid.UUID(int=1001)
ID1, ID2 = (str(uuid.UUID(int=n)) for n in (7001, 7002))
SAMPLE = {"uuid": ID1, "name": "old-copy", "digest": "a" * 64, "revision": "5", "bool": "true", "money": "1.5", "moneynull": "1.5",
          "int": None, "intnull": None, "json": None, "text": "текст", "enum": None}
JSON_VALUES = {"domains": '["prompts"]', "models": '[{"role":"coder","important":false,"alias":null}]', "scopes": '["paid_global"]',
               "disabled": '["browser"]'}


def normalise(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


@pytest.fixture(scope="module")
def routes() -> set[tuple[str, str]]:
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


def sample(action: pc.Action) -> dict:
    out = {}
    for p in action.params:
        if p.type == "enum":
            out[p.name] = p.enum[0]
        elif p.type in ("int", "intnull"):
            out[p.name] = str(max(p.lo, 1))
        elif p.type == "json":
            out[p.name] = JSON_VALUES[p.name]
        else:
            out[p.name] = SAMPLE[p.type]
    return out


def build(action: pc.Action) -> pc.Request:
    return pc.build_request(action.id, sample(action), revision="5" if action.rev == "required" else None, confirmed=True)


@pytest.mark.parametrize("action", [a for a in pc.CATALOG if a.style != "composite"], ids=lambda a: a.id)
def test_every_catalog_row_is_a_route_of_the_production_app(action, routes):
    assert (action.method, normalise(action.path)) in routes, f"{action.id}: {action.method} {action.path}"


def test_the_composite_finance_view_reads_only_catalog_rows(routes):
    for rid in ("budget.get", "usage.get", "tokens.get"):
        assert (pc.BY_ID[rid].method, normalise(pc.BY_ID[rid].path)) in routes
    assert (pc.BY_ID["budget.view"].method, normalise(pc.BY_ID["budget.view"].path)) in routes


COMMAND_DTOS = {
    "task.pause": PausePayload, "task.resume": ResumePayload, "task.cancel": CancelPayload, "task.answer": AnswerPayload,
    "node.worker": ops.WorkerPayload, "node.check": ops.CheckPayload, "node.cleanup.preview": ops.CleanupPreviewPayload,
    "node.cleanup.execute": ops.CleanupExecutePayload, "approvals.decide": ApprovalDecisionPayload,
    "rollback.revert": rollback.RevertPayload, "rollback.capture": rollback.CapturePayload, "budget.set": budget.PolicyPayload,
    "budget.settle": budget.SettlePayload, "budget.unblock": budget.UnblockPayload, "limits.set": agent_limits.LimitsPayload,
    "models.set": agent_models.AgentModelsPayload, "features.set": features.FeaturesPayload,
}


@pytest.mark.parametrize("action_id,dto", sorted(COMMAND_DTOS.items()))
def test_command_bodies_are_accepted_by_the_production_wire_dto_and_extra_fields_are_not(action_id, dto):
    action = pc.BY_ID[action_id]
    request = build(action)
    envelope = CommandEnvelope.model_validate(request.body)
    dto.model_validate(envelope.payload)
    assert (envelope.expected_revision is not None) == (action.rev == "required")
    with pytest.raises(ValidationError):
        dto.model_validate({**envelope.payload, "unexpected": 1})


PLAIN_DTOS = {
    "chat.send": royal._Text, "chat.session.new": royal._Title, "chat.policy.set": royal._Mode, "task.steer": royal._Steer,
    "models.check": agent_models.BridgeCheckPayload,
}


@pytest.mark.parametrize("action_id,dto", sorted(PLAIN_DTOS.items()))
def test_plain_json_bodies_match_the_route_models(action_id, dto):
    body = build(pc.BY_ID[action_id]).body
    dto.model_validate(body)
    with pytest.raises(ValidationError):
        dto.model_validate({**body, "unexpected": 1})


def test_copy_delete_body_is_the_confirm_name_and_nothing_else():
    body = build(pc.BY_ID["copies.delete"]).body
    assert body == {"confirm": "old-copy"} and roy_copies._Delete.model_validate(body).confirm == "old-copy"


def test_versioned_credential_and_source_bodies_follow_the_credential_route_models():
    from swarmdeck.api.routes import credentials as cr

    enable = build(pc.BY_ID["credential.enable"]).body
    assert cr.ManualEnabledBody.model_validate(enable).manual_enabled is True
    assert cr.DeleteSecretBody.model_validate(build(pc.BY_ID["credential.clear_secret"]).body).expected_revision == "5"
    assert cr.ManualEnabledBody.model_validate(build(pc.BY_ID["source.enable"]).body).expected_revision == "5"
    put = cr.SourceModelBody.model_validate(build(pc.BY_ID["source.model.put"]).body)
    assert (put.max_output_cap, put.default_max_output, put.paid) == (1, 1, True)
    with pytest.raises(ValidationError):
        cr.ManualEnabledBody.model_validate({**enable, "secret": "x"})


def test_revision_is_mandatory_for_every_existing_object_and_creates_carry_null():
    for action in pc.CATALOG:
        if action.style == "command":
            body = build(action).body
            assert body["expected_revision"] == ("5" if action.rev == "required" else None), action.id
            assert uuid.UUID(body["command_id"])
        if action.rev == "required":
            with pytest.raises(pc.ParityError, match="revision"):
                pc.build_request(action.id, sample(action), confirmed=True)


def test_no_key_material_or_raw_secret_field_can_be_sent_through_the_typed_surface():
    assert not [p.name for a in pc.CATALOG for p in a.params if p.name in ("secret", "password", "token", "api_key", "base_url_secret")]
    assert "credentials.ingest" not in pc.BY_ID and "credential.create" not in pc.BY_ID


def test_finance_view_on_production_shaped_payloads_separates_known_unknown_and_exposure():
    scope = budget.ScopeOut.model_validate({
        "policy": {"scope": "paid_global", "revision": "2", "currency": "USD", "limit": "10", "window_seconds": 86400,
                   "enabled": True, "configured": True},
        "known_cost_usd": "2.5", "unsettled_bounds_usd": "1", "held_bounds_usd": "0.5", "total_usd": "4", "remaining_usd": "6",
        "blocked": False}).model_dump(mode="json")
    view = pc.finance_view({"scopes": [scope], "uncertain": []},
                           {"totals": {"known_cost_usd": "2.5", "cost_usd": None, "unknown_cost_count": 3, "coverage": "partial",
                                       "reserved_upper_bound_usd": "1.5", "uncertain_count": 1}},
                           {"by_agent": [{"task_id": ID1, "root_id": ID1, "role": "coder", "depth": 0, "state": "done", "tokens_in": 1,
                                          "tokens_out": 2, "calls": 1},
                                         {"task_id": ID2, "root_id": ID1, "role": "coder", "depth": 1, "state": "done", "tokens_in": 3,
                                          "tokens_out": 4, "calls": 1}]})
    assert view["known_usd"] == "2.5" and view["unknown"]["total_usd"] is None and view["unknown"]["is_unknown"] is True
    assert view["scopes"][0]["exposure_usd"] == "1.5" and view["scopes"][0]["limit_usd"] == "10" and view["scopes"][0]["remaining_usd"] == "6"
    assert [a["task_id"] for a in view["children"][0]["agents"]] == [ID1, ID2]
