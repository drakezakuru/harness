"""C02: строгие DTO задач, ожиданий, удержаний и результатов."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, StrictBool, field_validator, model_validator

from swarmdeck.wire.enums import (
    CompletionPolicy,
    HoldKind,
    ResultOutcome,
    Role,
    TaskState,
    WaitReason,
    Watchdog,
)
from swarmdeck.wire.types import ID, Epoch, Revision, Sequence, Time, text_max

Text = text_max(4096)


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Hold(WireModel):
    hold_id: ID
    kind: HoldKind
    reason: Text
    created_at: Time
    stop_epoch: Epoch | None


class Wait(WireModel):
    wait_id: ID
    generation: Sequence
    reason: WaitReason
    question_id: ID | None
    child_task_ids: list[ID]
    completion_policy: CompletionPolicy | None
    operation_id: ID | None
    checkpoint_artifact_id: ID | None
    satisfied: StrictBool

    @field_validator("child_task_ids")
    @classmethod
    def child_ids_are_unique(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("duplicate_child_task_id")
        return values

    @model_validator(mode="after")
    def fields_match_reason(self) -> Wait:
        if self.reason == WaitReason.owner:
            valid = self.question_id is not None and not self.child_task_ids
        elif self.reason == WaitReason.children:
            valid = (
                self.question_id is None
                and bool(self.child_task_ids)
                and self.completion_policy == CompletionPolicy.all_terminal
            )
        elif self.reason == WaitReason.reconciliation:
            valid = self.operation_id is not None
        else:
            valid = True
        if not valid:
            raise ValueError("wait_fields_do_not_match_reason")
        if self.reason != WaitReason.children and (
            self.completion_policy is not None or self.child_task_ids
        ):
            raise ValueError("children_not_applicable")
        if self.reason != WaitReason.owner and self.question_id is not None:
            raise ValueError("question_not_applicable")
        if self.reason != WaitReason.reconciliation and self.operation_id is not None:
            raise ValueError("operation_not_applicable")
        return self


class TaskResult(WireModel):
    summary: text_max(16 * 1024)  # type: ignore[valid-type]
    reason: Text | None
    limitations: list[Text]
    artifact_ids: list[ID]
    test_result_ids: list[ID]

    @field_validator("artifact_ids", "test_result_ids")
    @classmethod
    def ids_are_unique(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("duplicate_id")
        return values


class TaskSnapshot(WireModel):
    task_id: ID
    revision: Revision
    parent_task_id: ID | None
    root_task_id: ID
    retry_of: ID | None
    role: Role
    agent_name: str | None = None
    state: TaskState
    wait: Wait | None
    holds: list[Hold]
    watchdog: Watchdog
    active_run_id: ID | None
    run_epoch: Epoch
    result_outcome: ResultOutcome | None
    artifact_ids: list[ID]
    updated_at: Time

    @field_validator("artifact_ids")
    @classmethod
    def artifact_ids_are_unique(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("duplicate_artifact_id")
        return values

    @model_validator(mode="after")
    def state_matches_holds_and_outcome(self) -> TaskSnapshot:
        if (self.state == TaskState.paused) != bool(self.holds):
            raise ValueError("holds_must_match_paused_state")
        expected = {
            TaskState.done: {ResultOutcome.completed, ResultOutcome.partial},
            TaskState.failed: {ResultOutcome.failed},
            TaskState.cancelled: {ResultOutcome.cancelled},
        }
        if self.state in expected:
            if self.result_outcome not in expected[self.state]:
                raise ValueError("terminal_outcome_mismatch")
        elif self.result_outcome is not None:
            raise ValueError("nonterminal_has_outcome")
        return self


class OwnerChoice(WireModel):
    choice_id: ID
    label: Text


class TaskPauseResult(WireModel):
    hold: Hold
    task: TaskSnapshot


class SpawnResult(WireModel):
    child_task: TaskSnapshot
    parent_revision: Revision


__all__ = [
    "Hold",
    "OwnerChoice",
    "SpawnResult",
    "TaskPauseResult",
    "TaskResult",
    "TaskSnapshot",
    "Wait",
]
