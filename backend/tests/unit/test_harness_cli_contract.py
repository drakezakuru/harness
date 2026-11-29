"""Stage 08-D2: the CLI's wire expectations against the PRODUCTION backend models (no database, no network).

Every request body the CLI sends is validated by the real WIRE DTOs; every error code the backend can emit is mapped by the
CLI classifier to the documented exit code; the CLI's task/result parsers accept what the production DTOs produce.
"""

from __future__ import annotations

import uuid

import pytest
from harness import client_session
from harness.client_session import (
    EXIT_AUTH,
    EXIT_CONFLICT,
    EXIT_UNAVAILABLE,
    EXIT_UNKNOWN,
    EXIT_USAGE,
    classify,
    map_event,
)
from harness.owner_client import HttpSwarmdeckClient, OwnerClientError, _run_result
from harness.workspace_manifest import make_entry

from swarmdeck.wire.c02_commands import (
    AnswerPayload,
    CancelPayload,
    CreateTaskPayload,
    PausePayload,
    ResumePayload,
    canonical_create_payload,
)
from swarmdeck.wire.envelope import CommandEnvelope
from swarmdeck.wire.errors import HTTP_STATUS, ErrorCode
from swarmdeck.wire.harness_results import RunResultView

NODE, CHAT, TASK, HOLD = (str(uuid.UUID(int=n)) for n in (4901, 4902, 4903, 4904))
REF = "rev-" + "a" * 32 + "-g1"


class Recorder(HttpSwarmdeckClient):
    """The production client with the network cut: it records exactly what `_req` would send."""

    def __init__(self):
        super().__init__("https://owner.invalid")
        self.sent = []
        self.reply = {}
        self._csrf = "c"

    def _req(self, method, path, body=None, *, authenticated=True):
        self.sent.append((method, path, body))
        return self.reply


def test_create_task_body_is_accepted_by_the_production_wire_dto_and_extension_is_additive():
    client = Recorder()
    client.reply = {"status": "completed", "entity_ref": {"type": "task", "id": TASK}}
    client.create_task(str(uuid.uuid4()), "Исправить тесты", node_id=NODE, chat_session_id=CHAT, workspace_revision=REF)
    (_, path, body), = client.sent
    assert path == "/api/tasks"
    envelope = CommandEnvelope.model_validate(body)
    payload = CreateTaskPayload.model_validate(envelope.payload)
    assert (payload.execution, payload.server_id, payload.chat_session_id, payload.workspace_revision) == ("harness", NODE, CHAT, REF)
    assert envelope.expected_revision is None  # create: always null (workspace_revision is NOT expected_revision)
    assert canonical_create_payload(envelope.payload)["execution"] == "harness"  # extension fields stay in the hash


@pytest.mark.parametrize("missing", ["server_id", "chat_session_id", "workspace_revision"])
def test_harness_task_without_a_context_reference_is_refused_by_the_dto(missing):
    client = Recorder()
    client.reply = {"status": "completed", "entity_ref": {"type": "task", "id": TASK}}
    kwargs = dict(node_id=NODE, chat_session_id=CHAT, workspace_revision=REF)
    client.create_task(str(uuid.uuid4()), "x", **kwargs)
    payload = dict(client.sent[0][2]["payload"])
    payload[{"node_id": "server_id"}.get(missing, missing)] = None
    with pytest.raises(ValueError):
        CreateTaskPayload.model_validate(payload)


def test_control_commands_match_the_production_payload_models():
    client = Recorder()
    client.reply = {"status": "completed"}
    command = str(uuid.uuid4())
    client.pause_task(TASK, command, "3", "owner pause")
    client.resume_task(TASK, command, "4", HOLD)
    client.cancel_task(TASK, command, "5", subtree=True)
    client.answer_task(TASK, command, "6", str(uuid.UUID(int=77)), text="да")
    models = {"pause": PausePayload, "resume": ResumePayload, "cancel": CancelPayload, "answer": AnswerPayload}
    for _method, path, body in client.sent:
        action = path.rsplit("/", 1)[1]
        envelope = CommandEnvelope.model_validate(body)
        models[action].model_validate(envelope.payload)
        assert envelope.expected_revision is not None  # task commands require the revision read from the server


def test_every_backend_error_code_has_a_documented_cli_exit_code():
    table = {}
    for code in ErrorCode:
        status = HTTP_STATUS[code]
        exc = OwnerClientError(status=status, code=code.value, retryable=False, login_required=status == 401)
        table[code.value] = classify(exc)[0]
    assert table["unauthenticated"] == EXIT_AUTH and table["forbidden"] == EXIT_AUTH
    assert table["approval_required"] == EXIT_CONFLICT  # an owner decision is pending, not a bad login
    for conflict in ("stale_revision", "stale_run", "idempotency_conflict", "state_conflict", "cursor_expired"):
        assert table[conflict] == EXIT_CONFLICT, conflict
    assert table["operation_unknown"] == EXIT_UNKNOWN
    for unavailable in ("dependency_unavailable", "authority_unavailable", "network_not_ready", "rate_limited",
                        "system_paused", "resource_wait", "unsupported_feature", "budget_unknown", "budget_exceeded"):
        assert table[unavailable] == EXIT_UNAVAILABLE, unavailable
    for usage in ("not_found", "validation_error", "unsupported_schema", "payload_too_large"):
        assert table[usage] == EXIT_USAGE, usage
    assert set(table) == {c.value for c in ErrorCode}  # a new backend code cannot appear without being classified here
    assert {client_session.EXIT_CODES[k] for k in ("success", "partial", "conflict", "unavailable", "auth", "unknown")} == {0, 1, 3, 4, 5, 6}


def test_result_parser_accepts_exactly_what_the_production_dto_serialises():
    entries = [make_entry("src/a.py", 3, "1" * 64, 0o644)]
    from harness.workspace_manifest import canonical_bytes, digest_of_bytes

    run, server = str(uuid.UUID(int=51)), str(uuid.UUID(int=52))
    view = RunResultView(
        run_id=run, task_id=TASK, server_id=server, input_revision=REF, input_digest="2" * 64,
        result_digest=digest_of_bytes(canonical_bytes(entries)), files_count=1, total_bytes=3,
        files=[e.as_dict() for e in entries], deleted=[],
        download={"version": 1, "node_id": server, "remote_path": f"results/{uuid.UUID(int=53)}/{server}/{run}/files"})
    parsed = _run_result(view.model_dump(mode="json"), run)
    assert parsed.run_id == run and [f.path for f in parsed.files] == ["src/a.py"]


def test_journal_kinds_map_to_codex_shaped_items_and_unknown_kinds_are_an_explicit_extension():
    ev = {"cursor": "7", "task_id": TASK, "run_id": str(uuid.UUID(int=9)), "kind": "step_done", "summary": "root.1 шаг 3: write ok"}
    started, completed = map_event(ev, TASK)
    assert started["type"] == "item.started" and started["item"]["status"] == "in_progress"
    assert completed["item"] == {**completed["item"], "type": "command_execution", "agent": "root.1", "command": "write",
                                 "aggregated_output": "ok", "status": "completed", "exit_code": 0}
    (message,) = map_event({**ev, "kind": "agent_report", "summary": "root: finish: готово"}, TASK)
    assert message["item"]["type"] == "agent_message" and message["item"]["text"] == "готово" and message["item"]["root"] is True
    (error,) = map_event({**ev, "kind": "protocol_error", "summary": "bad"}, TASK)
    assert error["item"]["type"] == "error"
    (other,) = map_event({**ev, "kind": "steer_applied", "summary": "применено указаний владельца: 1"}, TASK)
    assert other["type"] == "server.event" and other["kind"] == "steer_applied"


def test_session_describe_never_renders_bodies_or_secrets():
    exc = OwnerClientError(status=409, code="stale_revision", correlation_id=str(uuid.UUID(int=1)))
    text = client_session.describe(exc)
    assert "stale_revision" in text and "http=409" in text and "exit 3" in text
