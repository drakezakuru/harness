"""H-API contracts v1: версии, реестр, события, интерфейсы и fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from swarmdeck.contracts import CONTRACT_VERSION, CONTRACTS
from swarmdeck.contracts.events import EVENT_TYPES, EventEnvelopeV1
from swarmdeck.contracts.interfaces import (
    INTERFACES,
    EventsPageV1,
    validate_request,
    validate_response,
)
from swarmdeck.contracts.operations import MUTATIONS, Operation
from swarmdeck.contracts.registry import ContractRegistry
from swarmdeck.contracts.version import (
    CONTRACT_HEADER,
    header_version,
    parse_contract_version,
    version_compatible,
)
from swarmdeck.wire.c02_commands import (
    CancelPayload,
    CreateTaskPayload,
    PausePayload,
    ResumePayload,
    canonical_create_payload,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.harness_operations import CleanupExecutePayload, CleanupPreviewPayload

TASK = "11111111-1111-4111-8111-111111111111"
RUN = "22222222-2222-4222-8222-222222222222"
COMMAND = "33333333-3333-4333-8333-333333333333"
OVERRIDE = "44444444-4444-4444-8444-444444444444"
NODE = "55555555-5555-4555-8555-555555555555"
CORRELATION = "66666666-6666-4666-8666-666666666666"
EVENT = "77777777-7777-4777-8777-777777777777"
TIME = "2026-11-22T10:00:00.000000Z"
DIGEST = "sha256:" + "a" * 64

EVENT_PAYLOADS = {
    "task.created": {"role": "coder", "execution": "harness", "workspace_revision": "1"},
    "task.state_changed": {"from_state": "queued", "to_state": "running"},
    "run.started": {"run_epoch": "1"},
    "run.heartbeat": {"run_epoch": "1", "lease_expires_at": TIME},
    "run.finished": {"run_epoch": "1", "outcome": "completed"},
    "steer.accepted": {"override_id": OVERRIDE, "target_run_epoch": "1"},
    "steer.delivered": {"override_id": OVERRIDE, "target_run_epoch": "1"},
    "steer.applied": {"override_id": OVERRIDE, "target_run_epoch": "1"},
    "cancel.requested": {"requested_by": "panel"},
    "cancel.ack": {"exited": True, "observed_at": TIME},
    "revision.activated": {"revision": "1", "digest": DIGEST},
    "node.metrics": {
        "node_id": NODE,
        "cpu_millicores": 2000,
        "ram_bytes": 8192,
        "disk_bytes": 4096,
        "observed_at": TIME,
    },
}


def envelope(event_type: str, payload: dict, **overrides) -> dict:
    data = {
        "schema_version": CONTRACT_VERSION,
        "event_id": EVENT,
        "sequence": "1",
        "occurred_at": TIME,
        "correlation_id": CORRELATION,
        "task_id": TASK,
        "run_id": RUN,
        "event": {"event_type": event_type, **payload},
    }
    data.update(overrides)
    return data


def task_create_payload(**overrides) -> dict:
    payload = {
        "goal": "Сделать задачу",
        "role": "coder",
        "important": False,
        "input_artifact_ids": [],
        "template_id": None,
        "template_revision": None,
    }
    payload.update(overrides)
    return payload


def test_version_parse_and_compatibility():
    assert parse_contract_version("1.0.0") == (1, 0, 0)
    assert version_compatible("1.0.0")
    assert version_compatible("1.0.0", "1.4.2")
    assert version_compatible("1.0.1", "1.0.0")
    assert not version_compatible("2.0.0")
    assert not version_compatible("1.1.0")
    assert not version_compatible("1.4.2")
    for bad in ("1.0", "v1.0.0", "01.0.0", "1.0.0 ", "", None):
        with pytest.raises(ValueError):
            parse_contract_version(bad)


def test_contract_header_is_case_insensitive():
    assert CONTRACT_HEADER == "x-contract-version"
    assert header_version({"X-Contract-Version": "1.0.0"}) == "1.0.0"
    assert header_version({CONTRACT_HEADER: ""}) is None
    assert header_version({}) is None


def test_registry_resolves_by_name_and_version():
    entry = CONTRACTS.resolve("events.envelope.v1")
    assert entry.model is EventEnvelopeV1 and entry.version == CONTRACT_VERSION
    assert CONTRACTS.supports("events.envelope.v1", "1.0.2")
    assert not CONTRACTS.supports("events.envelope.v1", "1.3.0")
    for name, version in (("events.envelope.v1", "2.0.0"), ("no.such.contract", "1.0.0")):
        with pytest.raises(SwarmError) as exc:
            CONTRACTS.resolve(name, version)
        assert exc.value.code is ErrorCode.unsupported_schema
    with pytest.raises(ValueError):
        CONTRACTS.register("Bad Name", EventEnvelopeV1)


def test_registry_picks_the_newest_compatible_version():
    registry = ContractRegistry()
    registry.register("test.versioned", EventEnvelopeV1, "1.0.0")
    registry.register("test.versioned", EventsPageV1, "1.2.0")
    assert registry.resolve("test.versioned", "1.0.0").version == "1.2.0"


def test_registry_parse_is_strict_and_does_not_echo_values():
    valid = envelope("task.created", EVENT_PAYLOADS["task.created"])
    assert isinstance(CONTRACTS.parse("events.envelope.v1", json.dumps(valid)), BaseModel)
    cases = [
        '{"schema_version":"1.0.0","schema_version":"1.0.0"}',
        json.dumps({**valid, "unexpected": "x"}),
        json.dumps({**valid, "schema_version": "0.2"}),
        json.dumps({**valid, "event": {"event_type": "unknown.event"}}),
    ]
    for raw in cases:
        with pytest.raises(SwarmError) as exc:
            CONTRACTS.parse("events.envelope.v1", raw)
        assert exc.value.code in (ErrorCode.validation_error, ErrorCode.payload_too_large)
        assert "unexpected" not in exc.value.message


@pytest.mark.parametrize("event_type,payload", EVENT_PAYLOADS.items())
def test_every_event_type_is_typed_and_roundtrips(event_type, payload):
    assert set(EVENT_PAYLOADS) == set(EVENT_TYPES)
    parsed = CONTRACTS.parse("events.envelope.v1", envelope(event_type, payload))
    assert parsed.event_type == event_type
    dumped = parsed.model_dump(mode="json")
    assert dumped["event"]["event_type"] == event_type
    assert CONTRACTS.parse("events.envelope.v1", dumped).event_type == event_type


def test_event_requires_stable_identity_and_sequence():
    raw = envelope("task.created", EVENT_PAYLOADS["task.created"])
    for key in ("event_id", "sequence", "occurred_at", "correlation_id"):
        bad = dict(raw)
        bad.pop(key)
        with pytest.raises(ValidationError):
            EventEnvelopeV1.model_validate(bad)
    with pytest.raises(ValidationError):
        EventEnvelopeV1.model_validate({**raw, "sequence": "not-a-number"})


def test_event_page_requires_consistent_cursor():
    page = {
        "schema_version": CONTRACT_VERSION,
        "events": [envelope("task.created", EVENT_PAYLOADS["task.created"])],
        "next_cursor": None,
        "has_more": True,
    }
    with pytest.raises(ValidationError):
        EventsPageV1.model_validate(page)
    page["has_more"] = False
    assert not EventsPageV1.model_validate(page).has_more


def test_interface_catalog_covers_every_operation():
    assert set(INTERFACES) == set(Operation)
    assert {op for op in Operation if op in MUTATIONS} == MUTATIONS
    for spec in INTERFACES.values():
        assert spec.route.startswith("/")
        assert spec.request.__name__.endswith("RequestV1") or spec.request.__name__ == "TaskReadRequestV1"
        assert spec.callers
        assert CONTRACTS.supports(f"interfaces.{spec.operation.value.replace('.', '_')}.v1.request")


def test_task_create_keeps_legacy_shape_and_requires_harness_context():
    legacy = validate_request("task.create", {"command_id": COMMAND, "payload": task_create_payload()})
    assert isinstance(legacy.payload, CreateTaskPayload)
    assert legacy.payload.execution == "default"
    assert canonical_create_payload(legacy.payload.model_dump(mode="json")) == legacy.payload.model_dump(
        mode="json", exclude={"execution", "server_id", "chat_session_id", "workspace_revision"}
    )
    harness = validate_request(
        "task.create",
        {
            "command_id": COMMAND,
            "payload": task_create_payload(
                execution="harness", server_id=NODE, chat_session_id=TASK, workspace_revision="rev-1"
            ),
        },
    )
    assert harness.payload.workspace_revision == "rev-1"
    for bad in (
        task_create_payload(execution="harness"),
        task_create_payload(server_id=NODE),
        task_create_payload(execution="default", server_id=NODE, chat_session_id=TASK, workspace_revision="r"),
    ):
        with pytest.raises(SwarmError) as exc:
            validate_request("task.create", {"command_id": COMMAND, "payload": bad})
        assert exc.value.code is ErrorCode.validation_error


def test_command_payloads_reuse_c02_dto():
    cases = {
        "task.pause": (PausePayload, {"reason": "проверка"}),
        "task.resume": (ResumePayload, {"hold_id": TASK}),
        "task.cancel": (CancelPayload, {"subtree": True}),
    }
    for operation, (model, payload) in cases.items():
        parsed = validate_request(operation, {"command_id": COMMAND, "expected_revision": "4", "payload": payload})
        assert isinstance(parsed.payload, model)
        assert parsed.expected_revision == "4"


def test_steer_form_matches_existing_route():
    parsed = validate_request(
        "task.steer", {"task_id": TASK, "text": "Уточни контракт", "override_id": OVERRIDE}
    )
    assert parsed.kind == "steer" and parsed.override_id == OVERRIDE
    for bad in ({"task_id": TASK, "text": ""}, {"task_id": TASK, "text": "x" * 4001}):
        with pytest.raises(SwarmError):
            validate_request("task.steer", bad)


def test_replay_is_a_new_task_request():
    parsed = validate_request("task.replay", {"task_id": TASK, "model": "comet/deepseek-v4.1-flash"})
    assert parsed.task_id == TASK
    with pytest.raises(SwarmError):
        validate_request("task.replay", {"task_id": TASK, "model": "x" * 121})


def test_worker_check_uses_wire_presets():
    parsed = validate_request(
        "worker.check", {"node_id": NODE, "payload": {"preset": "pytest", "deadline_s": 60}}
    )
    assert parsed.payload.preset == "pytest" and parsed.payload.deadline_s == 60
    with pytest.raises(SwarmError):
        validate_request("worker.check", {"node_id": NODE, "payload": {"preset": "unknown"}})


def test_worker_clean_phase_matches_payload():
    preview = validate_request("worker.clean", {"node_id": NODE, "phase": "preview", "payload": {"keep": 3}})
    assert isinstance(preview.payload, CleanupPreviewPayload)
    execute = validate_request(
        "worker.clean", {"node_id": NODE, "phase": "execute", "payload": {"preview_digest": "b" * 64}}
    )
    assert isinstance(execute.payload, CleanupExecutePayload)
    with pytest.raises(SwarmError):
        validate_request(
            "worker.clean", {"node_id": NODE, "phase": "preview", "payload": {"preview_digest": "b" * 64}}
        )


def test_node_profile_contract_exposes_fingerprint_and_freshness():
    profile = validate_response(
        "node.profile",
        {
            "schema_version": CONTRACT_VERSION,
            "node_id": NODE,
            "ssh_fingerprint": "SHA256:" + "A" * 43,
            "cpu_millicores": 2000,
            "ram_bytes": 8192,
            "disk_bytes": 4096,
            "observed_at": TIME,
            "stale": False,
            "source": "observed",
        },
    )
    assert profile.ssh_fingerprint.startswith("SHA256:") and profile.stale is False
    with pytest.raises(SwarmError):
        validate_response("node.profile", {"node_id": NODE, "ssh_fingerprint": "not-a-fingerprint"})


def test_fixtures_are_valid_against_registry():
    path = Path(__file__).resolve().parents[2] / "swarmdeck/contracts/fixtures/v1.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["contract_version"] == CONTRACT_VERSION
    assert len(document["fixtures"]) == 12
    for fixture in document["fixtures"]:
        assert CONTRACTS.supports(fixture["contract"])
        assert isinstance(CONTRACTS.parse(fixture["contract"], fixture["data"]), BaseModel)
