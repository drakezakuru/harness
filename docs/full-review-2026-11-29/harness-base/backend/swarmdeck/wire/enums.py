"""Общие перечисления Wire v0.2 для C01–C05. Значения — ровно как в WIRE-v0.2.md.

Единственное место определения: БД строит CHECK из этих значений, DTO импортируют их.
Перечисления C06–C09 живут рядом с их DTO в своих модулях wire.
"""

from __future__ import annotations

from enum import StrEnum


class TaskState(StrEnum):
    queued = "queued"
    starting = "starting"
    running = "running"
    waiting = "waiting"
    paused = "paused"
    done = "done"
    failed = "failed"
    cancelled = "cancelled"


TERMINAL_TASK_STATES = frozenset({TaskState.done, TaskState.failed, TaskState.cancelled})


class Role(StrEnum):
    researcher = "researcher",
    finder = "finder",
    browser = "browser",
    coder = "coder",
    claim = "claim",
    verify = "verify",
    reviewer = "reviewer",
    recruiter = "recruiter",
    designer = "designer",
    integrator = "integrator",
    qa_runner = "qa-runner",
    librarian = "librarian",
    scout = "scout",
    vault_keeper = "vault-keeper",
    deployer = "deployer",
    backup_keeper = "backup-keeper",
    coder_clean = "coder-clean",
    harness_keeper = "harness-keeper",
    roy_master = "roy-master",
    ramzes_keeper = "ramzes-keeper",
    sentinel = "sentinel",
    gd_writer = "gd-writer",
    gd_sound = "gd-sound",
    gd_balancer = "gd-balancer",
    translator = "translator",
    editor = "editor",
    channel_analyst = "channel-analyst",
    fixer = "fixer"
    key_validator = "key-validator"
    pool_keeper = "pool-keeper"
    acceptance = "acceptance"
    documentalist = "documentalist"
    contenter = "contenter"
    applier = "applier"
    finding_researcher = "finding-researcher"
    finding_claimer = "finding-claimer"
    finding_auditor = "finding-auditor"
    action_judge = "action-judge"
    decision_auditor = "decision-auditor"


class TaskSource(StrEnum):
    """Внутреннее поле хранения (не wire): кто создал задачу."""

    owner = "owner"
    schedule = "schedule"
    spawn = "spawn"
    retry = "retry"


class WaitReason(StrEnum):
    owner = "owner"
    children = "children"
    budget = "budget"
    resource = "resource"
    reconciliation = "reconciliation"


class CompletionPolicy(StrEnum):
    all_terminal = "all_terminal"


class HoldKind(StrEnum):
    owner = "owner"
    system = "system"
    restore = "restore"
    backup = "backup"
    subtree = "subtree"
    preempt = "preempt"


class ResumeState(StrEnum):
    queued = "queued"
    waiting = "waiting"


class Watchdog(StrEnum):
    ok = "ok"
    hung = "hung"
    unknown = "unknown"


class ResultOutcome(StrEnum):
    completed = "completed"
    partial = "partial"
    failed = "failed"
    cancelled = "cancelled"


class RunStatus(StrEnum):
    """Состояние запуска (внутреннее): `stopping` — состояние run, не успех задачи."""

    starting = "starting"
    running = "running"
    stopping = "stopping"
    finished = "finished"
    failed = "failed"
    cancelled = "cancelled"
    lost = "lost"


class LeaseState(StrEnum):
    active = "active"
    revoked = "revoked"
    expired = "expired"


class CommandStatus(StrEnum):
    accepted = "accepted"
    completed = "completed"
    rejected = "rejected"


class OperationKind(StrEnum):
    llm = "llm"
    search = "search"
    fetch = "fetch"
    browser_action = "browser_action"
    registration = "registration"
    credential_check = "credential_check"
    model_verification = "model_verification"
    proxy = "proxy"
    patch_accept = "patch_accept"
    deployment = "deployment"
    restore = "restore"
    host_control = "host_control"
    media_generation = "media_generation"
    tool_call = "tool_call"


class OperationSafety(StrEnum):
    read_only = "read_only"
    remote_idempotent = "remote_idempotent"
    nonrepeatable = "nonrepeatable"


class OperationState(StrEnum):
    prepared = "prepared"
    dispatched = "dispatched"
    succeeded = "succeeded"
    failed = "failed"
    unknown = "unknown"


class AttemptState(StrEnum):
    prepared = "prepared"
    dispatched = "dispatched"
    final = "final"


class AttemptOutcome(StrEnum):
    success = "success"
    error = "error"
    cancelled = "cancelled"
    unknown = "unknown"


class Sent(StrEnum):
    yes = "yes"
    no = "no"
    unknown = "unknown"
