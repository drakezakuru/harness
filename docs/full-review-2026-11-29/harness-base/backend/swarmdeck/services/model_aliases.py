"""Read-only overview of configured model aliases and gateway candidates."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.gateway.db_sources import _eligible


async def list_model_aliases(session: AsyncSession) -> list[dict[str, object]]:
    rows = (
        await session.execute(
            select(SourceRow, CredentialRow, SourceModelRow)
            .join(CredentialRow, CredentialRow.credential_id == SourceRow.credential_id)
            .join(SourceModelRow, SourceModelRow.source_id == SourceRow.source_id)
        )
    ).all()
    eligible = (await session.execute(_eligible())).all()
    candidate_order: dict[tuple[object, str], int] = {}
    per_alias: dict[str, int] = {}
    for source, _credential, model in eligible:
        per_alias[model.alias] = per_alias.get(model.alias, 0) + 1
        candidate_order[(source.source_id, model.alias)] = per_alias[model.alias]

    grouped: dict[str, list[dict[str, object]]] = {}
    for source, credential, model in rows:
        key = (source.source_id, model.alias)
        paid = model.paid or "llm.free" not in source.capabilities
        grouped.setdefault(model.alias, []).append(
            {
                "source_id": str(source.source_id),
                "source_name": credential.label or credential.provider,
                "revision": str(source.revision),
                "protocol": source.protocol,
                "manual_enabled": source.manual_enabled,
                "source_health": source.health,
                "credential_enabled": credential.manual_enabled,
                "credential_health": credential.health,
                "breaker": source.breaker,
                "model_enabled": model.enabled,
                "upstream_model": model.upstream_model,
                "max_output_cap": model.max_output_cap,
                "default_max_output": model.default_max_output,
                "paid": paid,
                "free_confirmed": model.free_confirmed and "llm.free" in source.capabilities and not paid,
                "output_price_usd_per_million": (
                    None if source.output_price_usd_per_million is None
                    else str(source.output_price_usd_per_million)
                ),
                "candidate_order": candidate_order.get(key),
            }
        )

    for items in grouped.values():
        items.sort(
            key=lambda item: (
                item["candidate_order"] is None,
                item["candidate_order"] or 0,
                item["source_id"],
            )
        )
    return [
        {"alias": alias, "sources": grouped[alias]}
        for alias in sorted(grouped)
    ]
