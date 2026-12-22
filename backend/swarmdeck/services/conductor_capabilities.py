"""Advisory read-only chat capability snapshot, never an admission decision.

No credential material, HMAC, provider calls or budget admission are evaluated.
The caller must use a READ ONLY transaction. Dispatch rechecks all real gates.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from dontdo.guards.network import allowed_bridge_url
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.royal import ConductorSettings
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.services import chat_history, readiness
from swarmdeck.services.conductor_bridge import settings_revision
from swarmdeck.wire.types import utc_now


async def snapshot(session, owner, session_id, adapter) -> dict[str, Any]:
    conversation = await chat_history.require_session(session, owner, session_id)
    configured = adapter is not None
    enabled = configured and adapter.enabled is True
    settings = await session.get(ConductorSettings, 1)
    configuration = {
        "status": "unchecked", "reason": None,
        "settings_revision": str(settings_revision(settings)) if settings is not None else None,
        "source_id": None, "source_revision": None, "price_revision": None,
        "max_output_tokens": None,
    }
    blocked = None
    if configured:
        if not allowed_bridge_url(adapter.base_url):
            blocked = "bridge_endpoint_not_authorized"
        else:
            # Explicit columns: do not load ciphertext, nonce, fingerprints or secrets.
            source, credential, model = SourceRow, CredentialRow, SourceModelRow
            rows = (await session.execute(select(
                source.source_id, source.revision, source.price_revision,
                source.manual_enabled.label("source_enabled"), source.protocol, source.kind,
                source.health.label("source_health"), source.breaker, source.model_aliases, source.capabilities,
                source.input_price_usd_per_million, source.output_price_usd_per_million,
                source.endpoint_policy_id.label("source_policy"),
                credential.manual_enabled.label("credential_enabled"), credential.health.label("credential_health"),
                credential.zone, credential.expires_at, credential.endpoint_policy_id.label("credential_policy"),
                model.alias, model.enabled.label("model_enabled"), model.enforces_max_tokens, model.max_output_cap,
                model.default_max_output,
            ).join(credential, credential.credential_id == source.credential_id)
                .join(model, model.source_id == source.source_id)
                .where(source.base_url == adapter.base_url,
                       model.upstream_model == (settings.model if settings and settings.model else adapter.default_model))
                .limit(2))).mappings().all()
            if len(rows) != 1:
                blocked = "source_mapping_missing" if not rows else "source_mapping_ambiguous"
            else:
                row = rows[0]
                configuration.update(source_id=str(row["source_id"]), source_revision=str(row["revision"]),
                                     price_revision=str(row["price_revision"]), max_output_tokens=row["default_max_output"])
                if not (
                    row["source_enabled"] and row["credential_enabled"] and row["model_enabled"]
                    and row["protocol"] == "openai_chat" and row["kind"] == "bridge"
                    and row["source_health"] == "healthy" and row["breaker"] == "closed"
                    and row["credential_health"] == "healthy" and row["zone"] == "owner"
                    and row["source_policy"] == row["credential_policy"]
                    and row["alias"] in row["model_aliases"] and "llm.paid" in row["capabilities"]
                    and (row["expires_at"] is None or row["expires_at"] > utc_now())
                ):
                    blocked = "source_metadata_unusable"
                elif row["input_price_usd_per_million"] is None or row["output_price_usd_per_million"] is None:
                    blocked = "price_unknown"
                elif (not row["enforces_max_tokens"] or row["default_max_output"] <= 0
                      or row["max_output_cap"] < row["default_max_output"]):
                    blocked = "output_cap_unavailable"
        if blocked is None:
            control = await session.get(SystemControl, 1)
            if control is None:
                blocked = "authority_unavailable"
            elif control.paused:
                blocked = "system_paused"
            elif not (await readiness.evaluate(session, lock=False)).valid:
                blocked = "network_not_ready"
        configuration.update(status="blocked" if blocked else "metadata_ready", reason=blocked)
    writable = conversation.archived_at is None
    if not configured:
        state, reason = "unavailable", "adapter_unavailable"
    elif not enabled:
        state, reason = "disabled", "activation_pending_review"
    elif not writable:
        state, reason = "configuration_blocked", "session_archived"
    elif blocked:
        state, reason = "configuration_blocked", blocked
    else:
        state, reason = "eligible", None
    return {
        "schema_version": "1", "session_id": str(session_id), "supported": True,
        "configured": configured, "available": state == "eligible", "state": state, "reason": reason,
        "session_writable": writable,
        "activation": {"enabled": enabled, "reason": None if enabled else reason},
        "configuration": configuration, "credential_binding": "admission_required",
        "remote_verification": "not_checked", "admission_recheck_required": True,
        "legacy": {"supported": True, "automatic_fallback": False},
    }
