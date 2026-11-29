"""Вызов инструмента реестра (→ B29, B30, B38): допуск и резерв → pin DNS → ключ → отправка → расчёт.

    допуск (права, роль, цена, резерв) ─commit→ pin ─→ dispatch + чтение ключа ─commit→ вызов ВНЕ транзакции ─→ расчёт

Цена неизвестна (NULL) — отказ `budget_unknown` до создания операции. Отказ ДО отправки освобождает резерв; после отправки
ошибка провайдера оставляет стоимость неизвестной (резерв uncertain), таймаут/обрыв — исход неизвестен, слепой повтор запрещён.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import find_in_text, redact_text
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation, Task
from swarmdeck.gateway import tool_adapters as ta
from swarmdeck.services import credentials, leases, operations, paid_calls, tool_registry
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

if TYPE_CHECKING:
    from swarmdeck.api.auth import AuthContext
    from swarmdeck.services.tools import ToolResult, ToolService

_SERVICE_PREFIX = "tool:"


@dataclass
class _Admitted:
    tool: tool_registry.ToolDef
    adapter: ta.Adapter
    admission: paid_calls.Admission
    owner: uuid.UUID
    paid: bool

    @property
    def attempt_id(self) -> uuid.UUID:
        return self.admission.attempt.attempt_id

    @property
    def operation_id(self) -> uuid.UUID:
        return self.admission.operation.operation_id


def _invalid(field: str, code: str = "invalid") -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def check_callable(tool: tool_registry.ToolDef, role: str) -> None:
    """Инструмент выключен, не разрешён роли, без ключа или без цены — отказ до любой записи."""
    if not tool.enabled:
        raise SwarmError(ErrorCode.forbidden, f"Инструмент «{tool.name}» выключен.")
    if role not in tool.roles:
        raise SwarmError(ErrorCode.forbidden, f"Инструмент «{tool.name}» не разрешён роли «{role}».")
    if tool.credential_id is None:
        raise SwarmError(ErrorCode.dependency_unavailable, f"У инструмента «{tool.name}» не выбран ключ.")
    if tool.price_per_call_usd is None:
        raise SwarmError(ErrorCode.budget_unknown, f"Инструмент «{tool.name}»: цена неизвестна, платный вызов отклонён.")


def _usage(ad: _Admitted, *, auth: AuthContext, outcome: str, sent: str, cost: Decimal | None) -> Any:
    if outcome != "success":  # платный вызов без успеха — стоимость неизвестна (не 0); бесплатный стоит 0
        cost = None if ad.paid else Decimal(0)
    known = cost is not None
    return paid_calls.usage_draft(
        operation_id=ad.operation_id, task_id=auth.task_id, run_id=auth.run_id, service=_SERVICE_PREFIX + ad.tool.name, kind="other",
        outcome=outcome, sent=sent, paid=ad.paid, credential_id=ad.tool.credential_id, source_revision=ad.tool.revision,
        price_revision=ad.tool.revision, cost_usd=tool_registry.money_str(cost) if known else None,
        cost_basis=("tariff_calculated" if ad.paid else "free_confirmed") if known else "unknown",
    )


async def run(
    svc: ToolService, *, auth: AuthContext, run_token: str, command_id: uuid.UUID, capability: str, tool_name: str | None,
    tool_id: uuid.UUID | None, data: ta.ToolInput,
) -> ToolResult:
    from swarmdeck.services.tools import ToolResult, _hash, _without_userinfo

    if svc._keys is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    sm = svc._sessionmaker
    key = f"tool:{command_id}"

    async def admit(session: Any) -> _Admitted:
        run_state = await leases.authenticate_run(session, run_id=auth.run_id, run_token=run_token, require_network_ready=True)
        if capability not in run_state.capabilities:
            raise SwarmError(ErrorCode.forbidden)
        role = await session.scalar(select(Task.role).where(Task.id == auth.task_id))
        if tool_id is not None:
            tool = await tool_registry.get_tool(session, tool_id)
        else:
            tool = await tool_registry.get_tool_by_name(session, tool_name or "")
        if tool is None:
            raise _invalid("tool", "unknown")
        check_callable(tool, str(role))
        adapter = ta.ADAPTERS[tool.adapter]
        try:
            adapter.validate(data)
        except ValueError as exc:
            raise _invalid(str(exc) or "query") from None
        used = await session.scalar(
            select(func.count()).select_from(ExternalOperation).where(
                ExternalOperation.origin_run_id == auth.run_id,
                ExternalOperation.kind.in_((OperationKind.fetch.value, OperationKind.search.value, OperationKind.tool_call.value)),
                ExternalOperation.logical_action_key != key,
            )
        )
        if (used or 0) >= svc._max_operations:
            raise SwarmError(ErrorCode.rate_limited, "Достигнут предел обращений к сети для этого запуска.")
        price = tool.price_per_call_usd
        assert price is not None
        paid = price > 0
        if paid:
            # Дневной потолок на платные инструменты: без него фоновый поиск мог
            # накрутить счёт незаметно (у моделей потолок был, у инструментов — нет).
            from swarmdeck.services import roy_cost

            limit = await roy_cost.tools_daily_limit_usd(session)
            if limit is not None:
                spent = await roy_cost.tools_spent_today(session)
                if spent + price > limit:
                    raise SwarmError(
                        ErrorCode.budget_exceeded,
                        f"Дневной потолок инструментов исчерпан: потрачено ${spent}, лимит ${limit}.",
                    )
        admission = await paid_calls.admit(
            session, kind=OperationKind.tool_call, safety=OperationSafety.nonrepeatable, logical_action_key=key,
            arguments_hash=_hash("tool", tool.name, data.query, data.limit, data.url, data.precise), upper_bound_usd=tool_registry.money_str(price * adapter.reserve_units(data)) if paid else None,
            source_revision=tool.revision, price_revision=tool.revision, task_id=auth.task_id, origin_run_id=auth.run_id,
            paid=paid, price_known=True, free_confirmed=not paid,
        )
        owner = await session.scalar(select(Task.created_by).where(Task.id == auth.task_id))
        assert owner is not None
        return _Admitted(tool, adapter, admission, owner, paid)

    async with transaction(sm) as session:
        ad = await admit(session)
    adm = ad.admission
    if not adm.created and adm.attempt.state != "prepared":  # тот же вызов уже был: платный запрос не повторяется
        replay = await svc._replay(operations.Prepared(adm.operation, adm.attempt, False), owner=ad.owner)
        if replay is None:
            raise SwarmError(ErrorCode.state_conflict, operation_id=str(ad.operation_id))
        return replay

    async def abandon() -> None:
        try:
            async with transaction(sm) as session:
                await paid_calls.abandon_unsent(
                    session, ad.attempt_id, evidence_id=uuid.uuid4(), event_key=f"final:{ad.attempt_id}",
                    usage=_usage(ad, auth=auth, outcome="error", sent="no", cost=None),
                )
        except Exception:  # noqa: BLE001 — не вышло освободить: резерв остаётся до сверки
            pass

    secret: str
    try:
        pinned = await ta.pin_tool(ad.tool.base_url, ad.adapter, svc._resolver)
        async with transaction(sm) as session:
            await leases.authenticate_run(session, run_id=auth.run_id, run_token=run_token, require_network_ready=True)
            value = await credentials.read_secret_for_tool(
                session, ad.tool.credential_id, keys=svc._keys, actor_id="tools", run_id=auth.run_id, operation_id=ad.operation_id,
                purpose=credentials.CredentialPurpose.task,
            )
            secret = value.reveal_bytes().decode("utf-8")
            value.clear()
            await paid_calls.dispatch(
                session, ad.attempt_id, expected_revision=adm.operation.revision, paid=ad.paid, price_known=True, free_confirmed=not ad.paid
            )
    except SwarmError:
        await asyncio.shield(abandon())
        raise
    except Exception:  # noqa: BLE001 — DNS/SSRF/ключ: ничего не отправлено
        await asyncio.shield(abandon())
        raise SwarmError(ErrorCode.dependency_unavailable, "Адрес или ключ инструмента не прошли проверку.", operation_id=str(ad.operation_id)) from None
    except BaseException:
        await asyncio.shield(abandon())
        raise

    op_id = str(ad.operation_id)
    price = ad.tool.price_per_call_usd
    try:
        found, units = await ta.execute_priced(
            ad.adapter, base_url=ad.tool.base_url, auth_scheme=ad.tool.auth_scheme, secret=secret, data=data, pinned=pinned,
            transport=svc._registry_transport,
        )
    except ta.OutcomeUnknown as exc:
        await asyncio.shield(_settle_unknown(svc, ad, auth, exc.reason))
        raise SwarmError(ErrorCode.operation_unknown, operation_id=op_id) from None
    except ta.ProviderRejected:
        await asyncio.shield(_settle_error(svc, ad, auth))
        raise SwarmError(ErrorCode.dependency_unavailable, "Инструмент отказал.", operation_id=op_id) from None
    except asyncio.CancelledError:
        await asyncio.shield(_settle_unknown(svc, ad, auth, "cancelled"))
        raise
    except Exception:  # noqa: BLE001 — разбор ответа провайдера: исход после отправки неясен
        await asyncio.shield(_settle_unknown(svc, ad, auth, "parse_error"))
        raise SwarmError(ErrorCode.operation_unknown, operation_id=op_id) from None
    finally:
        secret = ""

    items = [
        {"title": redact_text(i.title[:300])[0], "url": _without_userinfo(i.url)[:2048], "snippet": redact_text(i.snippet[:1000])[0]}
        for i in found[: data.limit]
        if not find_in_text(i.url)
    ]
    if ad.adapter.name != "tinyfish":  # результаты — ссылки для fetch; недопустимые адреса агенту не передаются
        for item in items:
            try:
                net.parse_fetch_url(item["url"], allowed_ports=svc._policy.allowed_ports)
            except GuardViolation:
                item["url"] = ""
        items = [i for i in items if i["url"]]
    artifact_id = None
    try:
        from swarmdeck.services.artifacts import put_artifact
        from swarmdeck.wire.c17_artifacts import ArtifactClassification

        async with sm() as session:
            artifact = await put_artifact(
                session, svc._storage, owner_id=ad.owner, created_by=svc._producer,
                content=json.dumps(items, ensure_ascii=False).encode("utf-8"), mime_type="application/json",
                classification=ArtifactClassification.model_safe, task_id=auth.task_id,
            )
            await session.commit()
        artifact_id = uuid.UUID(artifact.artifact_id)
    except Exception:  # noqa: BLE001 — деньги потрачены: расчёт идёт и без артефакта
        artifact_id = None
    async with transaction(sm) as session:
        await paid_calls.settle_success(
            session, ad.attempt_id, usage=_usage(ad, auth=auth, outcome="success", sent="yes", cost=price * units),
            event_key=f"final:{ad.attempt_id}", result_artifact_id=artifact_id,
        )
    if not items and ad.adapter.name == "parallel_search" and not data.precise:  # быстрый режим ничего не нашёл: одна сверка на точном
        return await run(
            svc, auth=auth, run_token=run_token, command_id=uuid.uuid5(command_id, "precise"), capability=capability,
            tool_name=tool_name, tool_id=tool_id, data=replace(data, precise=True),
        )
    return ToolResult(op_id, [] if artifact_id is None else [str(artifact_id)], items, [] if found else ["no_results"])


async def _settle_unknown(svc: ToolService, ad: _Admitted, auth: AuthContext, reason: str) -> None:
    async with transaction(svc._sessionmaker) as session:
        await paid_calls.settle_unknown(
            session, ad.attempt_id, reason=f"tool_{reason}", usage=_usage(ad, auth=auth, outcome="unknown", sent="unknown", cost=None),
            event_key=f"final:{ad.attempt_id}",
        )


async def _settle_error(svc: ToolService, ad: _Admitted, auth: AuthContext) -> None:
    async with transaction(svc._sessionmaker) as session:
        await paid_calls.settle_error(
            session, ad.attempt_id, evidence_id=uuid.uuid4(), usage=_usage(ad, auth=auth, outcome="error", sent="yes", cost=None),
            event_key=f"final:{ad.attempt_id}",
        )
