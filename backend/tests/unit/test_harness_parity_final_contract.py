"""Remaining catalog bodies checked against actual route DTOs, without network."""
import pytest
from sqwidix.parity_client import BY_ID, ParityError, build_request
from pydantic import ValidationError

from swarmdeck.api.routes import features, notifications, posts
from swarmdeck.wire.c15_system import RestoreResumePayload, ResumePayload, StopPayload
from swarmdeck.wire.envelope import CommandEnvelope
from tests.unit.test_harness_parity_core_contract import normalise  # noqa: F401
from tests.unit.test_harness_parity_core_contract import routes as routes

POST = "00000000-0000-0000-0000-000000000901"


def test_system_stop_uses_null_revision_and_empty_production_payload(routes):
    req = build_request("system.stop", {}, confirmed=True, command_id=POST)
    assert (req.method, req.path) in routes
    assert ("GET", "/api/system") in routes
    assert req.body == {"schema_version": "0.2", "command_id": POST, "expected_revision": None, "payload": {}}
    envelope = CommandEnvelope.model_validate(req.body)
    StopPayload.model_validate(envelope.payload)
    with pytest.raises(ValidationError):
        StopPayload.model_validate({"participant": "forged"})


@pytest.mark.parametrize("action,model,key,path", [
    ("system.resume", ResumePayload, "barrier_id", "/api/system/resume"),
    ("system.restore_resume", RestoreResumePayload, "restore_id", "/api/system/restore/resume"),
])
def test_resume_bodies_follow_distinct_production_dtos(action, model, key, path, routes):
    row = BY_ID[action]
    assert row.rev == "required" and row.confirm is True and row.style == "command"
    req = build_request(action, {key: POST}, revision="2", confirmed=True, command_id=POST)
    assert (req.method, req.path) == ("POST", path)
    assert (req.method, req.path) in routes
    envelope = CommandEnvelope.model_validate(req.body)
    assert envelope.expected_revision == "2" and envelope.command_id == POST
    assert model.model_validate(envelope.payload).model_dump() == {key: POST}
    for bad in ({}, {key: "bad"}, {key: None}, {key: POST, "unexpected": True},
                {"restore_id" if key == "barrier_id" else "barrier_id": POST}):
        with pytest.raises(ValidationError):
            model.model_validate(bad)
    with pytest.raises(ParityError, match="revision"):
        build_request(action, {key: POST}, confirmed=True)
    with pytest.raises(ParityError, match="confirmation_required"):
        build_request(action, {key: POST}, revision="2")


def test_features_bodies_follow_the_production_dto(routes):
    assert ("GET", "/api/settings/features") in routes
    row = BY_ID["features.set"]
    assert (row.method, row.rev, row.confirm, row.style) == ("PATCH", "required", True, "command")
    req = build_request("features.set", {"disabled": ["browser"]}, revision="2", confirmed=True, command_id=POST)
    assert (req.method, normalise(req.path)) in routes
    envelope = CommandEnvelope.model_validate(req.body)
    body = features.FeaturesPayload.model_validate(envelope.payload)
    assert body.disabled == ["browser"] and envelope.expected_revision == "2"
    with pytest.raises(ValidationError):
        features.FeaturesPayload.model_validate({"disabled": "browser"})
    with pytest.raises(ValidationError):
        features.FeaturesPayload.model_validate({"disabled": ["browser"], "unexpected": 1})


@pytest.mark.parametrize("action,model,params", [
    ("posts.validate", posts.ValidateIn, {"html": "<b>x</b>", "caption": False}),
    ("posts.create", posts.CreateIn, {"html": "<b>x</b>", "title": "draft"}),
    ("posts.create", posts.CreateIn, {"html": "<b>x</b>", "title": ""}),
    ("posts.edit", posts.EditIn, {"post_id": POST, "html": "<b>changed</b>"}),
    ("posts.edit", posts.EditIn, {"post_id": POST, "html": "<b>changed</b>", "title": ""}),
    ("posts.approve", posts.RevisionIn, {"post_id": POST}),
    ("posts.reject", posts.RejectIn, {"post_id": POST, "reason": "review"}),
])
def test_post_bodies_follow_production_dtos(action, model, params, routes):
    row = BY_ID[action]
    req = build_request(action, params, revision="2" if row.rev == "required" else None, confirmed=True)
    assert (req.method, normalise(row.path)) in routes
    parsed = model.model_validate(req.body)
    if "title" in params:
        assert parsed.title == params["title"]
    assert req.command_id is None and "command_id" not in req.body
    if row.rev == "required":
        assert type(req.body["expected_revision"]) is int
        with pytest.raises(ValidationError):
            model.model_validate({k: v for k, v in req.body.items() if k != "expected_revision"})
    with pytest.raises(ValidationError):
        model.model_validate({**req.body, "unexpected": True})


def test_notifications_use_wire_envelope_and_strict_nullable_minutes(routes):
    req = build_request("notifications.set", {"quiet_start_utc_minute": None, "quiet_end_utc_minute": None,
                        "owner_utc_offset_minutes": -60, "digest_enabled": False}, revision="1", confirmed=True)
    assert (req.method, req.path) in routes
    envelope = CommandEnvelope.model_validate(req.body)
    body = notifications.NotificationsPayload.model_validate(envelope.payload)
    assert body.quiet_start_utc_minute is body.quiet_end_utc_minute is None
    assert body.digest_enabled is False and envelope.expected_revision == "1"
    with pytest.raises(ValidationError):
        notifications.NotificationsPayload.model_validate({**envelope.payload, "digest_enabled": "false"})
