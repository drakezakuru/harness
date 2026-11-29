"""Тела команд владельца и агента для первого вертикального пути (Wire v0.2, transport).

Поля ровно как в таблице transport; неизвестное поле — validation_error, слишком длинный текст — 413.
ID-множества нормализуются (уникальны, отсортированы), чтобы hash команды не зависел от порядка.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from swarmdeck.wire.types import ID, Revision, text_max

GOAL = text_max(32 * 1024)
SUMMARY = text_max(16 * 1024)
SHORT = text_max(4096)


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _id_set(values: list[str]) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError("duplicate_id")
    return sorted(values)


def _non_empty(value: str) -> str:
    if not value.strip():
        raise ValueError("empty_text")
    return value


class CreateTaskPayload(_Payload):
    goal: GOAL
    role: Literal["researcher", "finder", "browser", "coder", "recruiter", "designer", "integrator", "qa-runner", "librarian", "scout", "vault-keeper", "deployer", "backup-keeper", "coder-clean", "harness-keeper", "roy-master", "ramzes-keeper", "sentinel", "gd-writer", "gd-sound", "gd-balancer", "translator", "editor", "channel-analyst", "fixer", "auto", "applier", "finding-researcher", "finding-claimer", "finding-auditor", "key-validator", "pool-keeper", "acceptance", "documentalist", "contenter", "action-judge", "decision-auditor"]
    important: StrictBool
    input_artifact_ids: list[ID]
    template_id: ID | None
    template_revision: Revision | None
    execution: Literal["default", "harness"] = "default"
    server_id: ID | None = None
    chat_session_id: ID | None = None
    workspace_revision: str | None = Field(default=None, min_length=1, max_length=128)

    _goal = field_validator("goal")(_non_empty)
    _artifacts = field_validator("input_artifact_ids")(_id_set)

    @model_validator(mode="after")
    def template_pair(self) -> CreateTaskPayload:
        if (self.template_id is None) != (self.template_revision is None):
            raise ValueError("template_pair")
        refs = (self.server_id, self.chat_session_id, self.workspace_revision)
        if self.execution == "default" and any(value is not None for value in refs):
            raise ValueError("default_context")
        if self.execution == "harness" and any(value is None for value in refs):
            raise ValueError("harness_context_required")
        if self.workspace_revision is not None and not self.workspace_revision.strip():
            raise ValueError("empty_revision")
        return self


def canonical_create_payload(payload: dict) -> dict:
    """Preserve cmdhash-1 receipts for the additive task.create extension."""
    result = dict(payload)
    if result.get("execution", "default") == "default" and all(
        result.get(key) is None for key in ("server_id", "chat_session_id", "workspace_revision")
    ):
        for key in ("execution", "server_id", "chat_session_id", "workspace_revision"):
            result.pop(key, None)
    return result


class PausePayload(_Payload):
    reason: SHORT

    _reason = field_validator("reason")(_non_empty)


class ResumePayload(_Payload):
    hold_id: ID


class EmptyPayload(_Payload):
    pass


class CancelPayload(_Payload):
    """`subtree=true` — «снять ветку»: задача и все её потомки одной транзакцией (по умолчанию — только сама задача)."""

    subtree: StrictBool = False


class AnswerPayload(_Payload):
    question_id: ID
    choice_id: ID | None
    text: SHORT | None

    @model_validator(mode="after")
    def needs_choice_or_text(self) -> AnswerPayload:
        if self.choice_id is None and (self.text is None or not self.text.strip()):
            raise ValueError("answer_required")
        return self


class SpawnPayload(_Payload):
    child_request_id: ID
    role: Literal["researcher", "finder", "browser", "coder", "designer", "integrator", "qa-runner", "librarian", "scout", "vault-keeper", "deployer", "backup-keeper", "coder-clean", "harness-keeper", "roy-master", "ramzes-keeper", "sentinel", "gd-writer", "gd-sound", "gd-balancer", "translator", "editor", "channel-analyst", "fixer", "key-validator", "pool-keeper", "acceptance", "documentalist", "contenter", "applier", "finding-researcher", "finding-claimer", "finding-auditor", "action-judge", "decision-auditor"]
    goal: GOAL
    input_artifact_ids: list[ID]

    _goal = field_validator("goal")(_non_empty)
    _artifacts = field_validator("input_artifact_ids")(_id_set)


class WaitChildrenPayload(_Payload):
    child_task_ids: list[ID]
    completion_policy: Literal["all_terminal"]
    checkpoint_artifact_id: ID

    @field_validator("child_task_ids")
    @classmethod
    def non_empty_set(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("empty_children")
        return _id_set(values)


class ChoicePayload(_Payload):
    choice_id: ID
    label: SHORT

    _label = field_validator("label")(_non_empty)


class AskPayload(_Payload):
    question: SHORT
    choices: list[ChoicePayload]
    checkpoint_artifact_id: ID

    _question = field_validator("question")(_non_empty)

    @field_validator("choices")
    @classmethod
    def at_most_four_unique(cls, values: list[ChoicePayload]) -> list[ChoicePayload]:
        if len(values) > 4 or len({c.choice_id for c in values}) != len(values):
            raise ValueError("choices")
        return values


class FinishPayload(_Payload):
    outcome: Literal["completed", "partial", "failed"]
    summary: SUMMARY
    artifact_ids: list[ID]
    test_result_ids: list[ID]
    limitations: list[SHORT]

    _summary = field_validator("summary")(_non_empty)
    _artifacts = field_validator("artifact_ids", "test_result_ids")(_id_set)


class HeartbeatBody(_Payload):
    schema_version: Literal["0.2"]
