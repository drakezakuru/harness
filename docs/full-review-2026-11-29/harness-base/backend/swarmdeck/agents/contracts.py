"""AGENT-01: bootstrap запуска и проверка перед первым обращением к модели или инструменту (Wire v0.2, `AgentBootstrap`).

Bootstrap собирает сервер/запускатель; токен run в нём не лежит (отдельный одноразовый транспорт). Проверка отклоняет чужую
схему, чужую роль/подроль и несовпадение с аутентифицированным run — до первого запроса к модели (счётчик внешних вызовов 0).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from swarmdeck.services import capabilities
from swarmdeck.services.runtime_roles import LoopRole
from swarmdeck.wire.c02_commands import GOAL
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation
from swarmdeck.wire.prompts import PromptBundle
from swarmdeck.wire.types import ID, Digest, Epoch, Revision, text_max


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AdapterRef(_Strict):
    name: Literal["loop", "opencode", "omp", "zcode", "pi", "harness"]
    version: text_max(64)  # type: ignore[valid-type]
    image_digest: Digest

    @model_validator(mode="after")
    def version_required(self):
        if self.name == "harness" and not self.version.strip():
            raise ValueError("adapter_version")
        return self


class HarnessBootstrapContext(_Strict):
    execution: Literal["harness"] = "harness"
    owner_id: ID
    server_id: ID
    chat_session_id: ID
    workspace_revision: str = Field(min_length=1, max_length=128)
    input_digest: Digest
    run_id: ID
    run_epoch: Epoch
    lease_epoch: Epoch
    stop_epoch: Epoch
    restore_epoch: Epoch


class AgentBootstrap(_Strict):
    schema_version: Literal["0.2"]
    task_id: ID
    run_id: ID
    run_epoch: Epoch
    task_revision: Revision
    role: LoopRole | Literal["browser", "coder", "claim", "verify"]
    subrole: text_max(64) | None  # type: ignore[valid-type]
    goal: GOAL  # тот же предел, что при создании задачи: иначе принятая цель не запускалась бы
    workspace_ref: ID
    prompt_bundle: PromptBundle
    adapter_ref: AdapterRef
    capabilities: list[text_max(64)]  # type: ignore[valid-type]
    checkpoint_artifact_id: ID | None
    execution: Literal["default", "harness"] = "default"
    harness_v1: HarnessBootstrapContext | None = None

    @model_validator(mode="after")
    def execution_context(self):
        if self.execution == "harness":
            context = self.harness_v1
            if (self.adapter_ref.name != "harness" or context is None
                or self.workspace_ref != self.task_id or context.run_id != self.run_id
                or context.run_epoch != self.run_epoch or not context.workspace_revision.strip()):
                raise ValueError("harness_bootstrap_context")
        elif self.harness_v1 is not None or self.adapter_ref.name == "harness":
            raise ValueError("unexpected_harness_context")
        return self


def parse_bootstrap(raw: dict) -> AgentBootstrap:
    """Строгий разбор: лишние поля (в том числе «права» из тела), чужая версия схемы и неизвестные значения — отказ."""
    if isinstance(raw, dict) and raw.get("schema_version") not in (None, "0.2"):
        raise SwarmError(ErrorCode.unsupported_schema)
    try:
        return AgentBootstrap.model_validate(raw)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def verify_bootstrap(bootstrap: AgentBootstrap, *, run_id: str, task_id: str,
                     execution: Literal["default", "harness"] = "default",
                     harness_context: HarnessBootstrapContext | None = None) -> None:
    """Сверка с аутентифицированным lease: тело не выбирает задачу, права и роль (T01-A/B)."""
    if bootstrap.run_id != run_id or bootstrap.task_id != task_id:
        raise SwarmError(ErrorCode.forbidden)  # тело про другую задачу/запуск: состояние чужой задачи не читается
    if bootstrap.execution != execution:
        raise SwarmError(ErrorCode.unsupported_feature)
    if execution == "harness" and (harness_context is None or bootstrap.harness_v1 != harness_context):
        raise SwarmError(ErrorCode.forbidden)
    if bootstrap.role in ("claim", "verify"):
        raise SwarmError(ErrorCode.forbidden)  # общий цикл исполняет только обычные роли
    capabilities.check_subrole(bootstrap.role, bootstrap.subrole)
    unknown = set(bootstrap.capabilities) - capabilities.KNOWN_CAPABILITIES - {"task.control"}
    if unknown:
        raise SwarmError(ErrorCode.forbidden)
