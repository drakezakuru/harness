"""L8-OWN-HARNESS: выбор рантайма и approval-поля для воркера.

Дефолт — ``opencode``. Свой in-process рантайм включается только явным
``ROY_RUNTIME=in-process``. Coder без песочницы — отдельный случай: даже при
включённом флаге он допускается только с заполненными approval-полями
(кто одобрил и какая задача), иначе честный отказ. Переход с дефолта делается
по результатам пилота (``services/own_runtime_pilot.recommend_default``), а не
по вере в то, что «свой рантайм наверняка лучше».
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from swarmdeck.runtime.dense import LightResult, LightSpec
from swarmdeck.runtime.own_runtime import (
    CODER_ROLES,
    DEFAULT_RUNTIME,
    OWN_RUNTIME_MODEL,
    ROY_RUNTIME_ENV,
    RUNTIME_OPENCODE,
    RUNTIME_OWN,
    JevCaller,
    ModelCaller,
    OwnRuntime,
    RuntimeNotAllowed,
    is_small_task,
    resolve_runtime,
)


@dataclass(frozen=True)
class ApprovalFields:
    """Approval-поля задачи: их наличие и есть разрешение на coder без песочницы."""

    coder_without_sandbox: bool = False
    approved_by: str = ""
    job_id: str = ""

    @property
    def complete(self) -> bool:
        return (
            self.coder_without_sandbox
            and bool(self.approved_by.strip())
            and bool(self.job_id.strip())
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "coder_without_sandbox": self.coder_without_sandbox,
            "approved_by": self.approved_by,
            "job_id": self.job_id,
            "complete": self.complete,
        }


@dataclass(frozen=True)
class RuntimeDecision:
    """Решение воркера: какой рантайм, можно ли запускать и почему."""

    runtime: str
    allowed: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"runtime": self.runtime, "allowed": self.allowed, "reason": self.reason}


class RuntimeSelector:
    """Политика выбора рантайма; читает окружение один раз за решение, без скрытых fallback."""

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self._env = env

    def decide(
        self,
        job: Mapping[str, Any] | None = None,
        *,
        role: str | None = None,
        sandbox: bool = True,
        approval: ApprovalFields | None = None,
    ) -> RuntimeDecision:
        runtime = resolve_runtime(self._env)
        payload = dict(job or {})
        chosen_role = (role if role is not None else str(payload.get("role") or "coder")).strip().lower()
        no_sandbox_coder = chosen_role in CODER_ROLES and not sandbox
        if runtime == RUNTIME_OPENCODE:
            if no_sandbox_coder:
                return RuntimeDecision(
                    RUNTIME_OPENCODE, False, "coder_without_sandbox_requires_flag"
                )
            return RuntimeDecision(RUNTIME_OPENCODE, True, "default")
        needs_approval = no_sandbox_coder
        if needs_approval and (approval is None or not approval.complete):
            return RuntimeDecision(
                RUNTIME_OWN,
                False,
                "approval_required:coder_without_sandbox",
            )
        if job is not None and not is_small_task(payload):
            return RuntimeDecision(RUNTIME_OWN, False, "not_a_small_task")
        return RuntimeDecision(RUNTIME_OWN, True, "flag_enabled")


def require_allowed(decision: RuntimeDecision) -> None:
    """Единый вход в рантайм: запрет не обходится молча."""
    if not decision.allowed:
        raise RuntimeNotAllowed(decision.reason)


def approval_from_job(job: Mapping[str, Any]) -> ApprovalFields:
    """Approval-поля приходят из доверенного задания, а не из текста промпта модели."""
    raw = job.get("approval") if isinstance(job.get("approval"), Mapping) else {}
    return ApprovalFields(
        coder_without_sandbox=bool(raw.get("coder_without_sandbox", False)),
        approved_by=str(raw.get("approved_by") or "").strip(),
        job_id=str(job.get("job_id") or raw.get("job_id") or "").strip(),
    )


def selector_for_worker() -> RuntimeSelector:
    """Селектор воркера: окружение процесса читается в момент решения."""
    return RuntimeSelector(os.environ)


OwnLightRunner = Callable[[LightSpec, Path], Awaitable[LightResult | None]]


def make_own_runner(
    chat: ModelCaller,
    *,
    jev_ask: JevCaller | None = None,
    model: str = OWN_RUNTIME_MODEL,
) -> OwnLightRunner:
    """Адаптер рантайма для воркера: ACI-цикл → ``LightResult``, совместимый с reap/complete."""
    runtime = OwnRuntime()

    async def runner(spec: LightSpec, workspace: Path) -> LightResult | None:
        report = await runtime.execute(
            spec.prompt,
            chat=chat,
            jev_ask=jev_ask,
            workspace=workspace,
            model=spec.model or model,
            decision=RuntimeDecision(RUNTIME_OWN, True, "worker_selector"),
        )
        if report.status == "stopped":
            return None
        return LightResult(
            text=report.summary[:65536],
            tokens_in=report.log.tokens_in or 0,
            tokens_out=report.log.tokens_out or 0,
            data={
                "runtime": RUNTIME_OWN,
                "jev_ask_calls": report.jev_ask_calls,
                "steps": report.steps,
                "peak_mem_bytes": report.peak_mem_bytes,
                "wall_sec": report.wall_sec,
                "model": spec.model or model,
            },
        )

    return runner


__all__ = [
    "DEFAULT_RUNTIME",
    "RUNTIME_OPENCODE",
    "RUNTIME_OWN",
    "ROY_RUNTIME_ENV",
    "ApprovalFields",
    "OwnRuntime",
    "RuntimeDecision",
    "RuntimeNotAllowed",
    "RuntimeSelector",
    "approval_from_job",
    "make_own_runner",
    "require_allowed",
    "resolve_runtime",
    "selector_for_worker",
]
