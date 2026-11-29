"""Single-target conductor transport. Production activation requires a trusted credential binding.

No fallbacks, provider retries, secret discovery, or credential-purpose widening.
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.network import allowed_bridge_url
from dontdo.guards.secrets import find_in_text
from swarmdeck.core.crypto import constant_time_equal, fingerprint_secret
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.gateway import chat, pricing
from swarmdeck.gateway.db_sources import _config
from swarmdeck.gateway.models import ModelSpec, Secret, SourceConfig


class ConfigurationBlocked(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class CallUnknown(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class PreparedTarget:
    source: SourceConfig
    spec: ModelSpec
    body: dict[str, Any]

    def snapshot(self) -> dict[str, Any]:
        pin = self.source.credential
        return {
            "source_id": str(self.source.source_id), "source_revision": self.source.revision,
            "price_revision": self.source.price_revision, "model": self.spec.upstream_model,
            "alias": self.spec.alias, "max_tokens": self.body["max_tokens"],
            "credential_id": str(pin.credential_id), "credential_revision": pin.credential_revision,
            "secret_version": pin.secret_version, "endpoint_policy_id": str(pin.endpoint_policy_id),
            "input_price": str(self.spec.input_usd_per_mtok), "output_price": str(self.spec.output_usd_per_mtok),
            "fixed_fee": str(self.spec.fixed_fee_usd), "max_output_cap": self.spec.max_output_cap,
            "context_limit": self.spec.context_limit, "enforces_max_tokens": self.spec.enforces_max_tokens,
        }


@dataclass(frozen=True)
class Received:
    text: str
    usage: chat.UsageReport


class PreparedBridge:
    def __init__(
        self, base_url: str, default_model: str, key: Secret, *,
        enabled: bool = False, transport: httpx.AsyncBaseTransport | None = None,
        max_tokens: int = 2000, hmac_key: bytes | None = None, hmac_version: int | None = None,
    ):
        self.base_url = base_url
        self.default_model = default_model
        self.key = key
        self.enabled = enabled
        self.transport = transport
        self.max_tokens = max_tokens
        self._hmac_key = hmac_key
        self._hmac_version = hmac_version

    async def prepare(self, session: AsyncSession, model: str | None, messages: list[dict[str, str]]) -> PreparedTarget:
        if not self.enabled:
            raise ConfigurationBlocked("activation_pending_review")
        if not allowed_bridge_url(self.base_url):
            raise ConfigurationBlocked("bridge_endpoint_not_authorized")
        if any(find_in_text(message["content"]) for message in messages):
            raise ConfigurationBlocked("prompt_requires_redaction")
        chosen = model or self.default_model
        rows = (await session.execute(
            select(SourceRow, CredentialRow, SourceModelRow)
            .join(CredentialRow, CredentialRow.credential_id == SourceRow.credential_id)
            .join(SourceModelRow, SourceModelRow.source_id == SourceRow.source_id)
            .where(SourceRow.base_url == self.base_url, SourceModelRow.upstream_model == chosen)
            .with_for_update(read=True)
        )).all()
        if len(rows) != 1:
            raise ConfigurationBlocked("source_mapping_missing" if not rows else "source_mapping_ambiguous")
        source, credential, model_row = rows[0]
        if self._hmac_key is None or len(self._hmac_key) != 32 or credential.secret_hmac is None:
            raise ConfigurationBlocked("credential_fingerprint_unavailable")
        if self._hmac_version != credential.hmac_version:
            raise ConfigurationBlocked("credential_fingerprint_version_mismatch")
        if not constant_time_equal(fingerprint_secret(self.key.reveal(), self._hmac_key), credential.secret_hmac):
            raise ConfigurationBlocked("credential_binding_mismatch")
        if credential.zone != "owner" or credential.endpoint_policy_id != source.endpoint_policy_id:
            raise ConfigurationBlocked("credential_scope_mismatch")
        if not (
            source.manual_enabled and credential.manual_enabled and model_row.enabled
            and source.protocol == "openai_chat" and source.kind == "bridge"
            and source.health == "healthy" and source.breaker == "closed"
            and credential.health == "healthy" and credential.zone == "owner"
            and credential.endpoint_policy_id == source.endpoint_policy_id
            and model_row.alias in source.model_aliases and "llm.paid" in source.capabilities
            and model_row.enforces_max_tokens and model_row.max_output_cap >= self.max_tokens
            and source.input_price_usd_per_million is not None
            and source.output_price_usd_per_million is not None
        ):
            raise ConfigurationBlocked("source_metadata_unusable")
        if credential.expires_at is not None:
            from swarmdeck.wire.types import utc_now
            if credential.expires_at <= utc_now():
                raise ConfigurationBlocked("source_metadata_unusable")
        config = _config(source, credential, model_row)
        spec = config.models[model_row.alias]
        body = {"model": chosen, "messages": messages, "max_tokens": self.max_tokens, "stream": False}
        if pricing.upper_bound_usd(spec, input_bytes=len(chat.encode(body)), max_output_tokens=self.max_tokens) is None:
            raise ConfigurationBlocked("price_unknown")
        return PreparedTarget(config, spec, body)

    async def send(self, target: PreparedTarget, operation_id: uuid.UUID) -> Received:
        try:
            async with asyncio.timeout(130):
                async with httpx.AsyncClient(
                    transport=self.transport, timeout=120, trust_env=False, follow_redirects=False,
                ) as client:
                    async with client.stream(
                        "POST", self.base_url.rstrip("/") + "/chat/completions",
                        json=target.body,
                        headers={
                            "Authorization": f"Bearer {self.key.reveal()}", "X-Correlation-ID": str(operation_id),
                            "Accept-Encoding": "identity",
                        },
                    ) as response:
                        if response.status_code in {401, 403, 404, 422, 429}:
                            # A rejection does not prove zero billing; no fabricated evidence.
                            raise CallUnknown(f"provider_rejected_http_{response.status_code}")
                        if response.status_code != 200:
                            raise CallUnknown("http_outcome_unknown")
                        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                            raise CallUnknown("response_encoding_unsupported")
                        raw = bytearray()
                        chunks = 0
                        async for chunk in response.aiter_raw():
                            chunks += 1
                            if chunks > 16384 or len(raw) + len(chunk) > 1024 * 1024:
                                raise CallUnknown("response_too_large")
                            raw.extend(chunk)
            from swarmdeck.wire.canonical import strict_json_loads

            data = strict_json_loads(bytes(raw))
            choices = data["choices"]
            if data.get("model") != target.spec.upstream_model or not isinstance(choices, list) or len(choices) != 1:
                raise CallUnknown("response_identity_or_completion_unknown")
            choice = choices[0]
            if type(choice.get("index")) is not int or choice["index"] != 0 or choice.get("finish_reason") != "stop":
                raise CallUnknown("response_identity_or_completion_unknown")
            message = choice["message"]
            if message.get("role") != "assistant" or "tool_calls" in message or "function_call" in message:
                raise CallUnknown("response_identity_or_completion_unknown")
            text = message["content"]
            counters = data["usage"]
            tin, tout = counters["prompt_tokens"], counters["completion_tokens"]
            total = counters.get("total_tokens", tin + tout)
            if (
                not isinstance(text, str) or find_in_text(text) or message.get("tool_calls")
                or any(type(value) is not int or value < 0 or value > chat.SANE_TOKENS for value in (tin, tout, total))
                or total != tin + tout or tout > target.body["max_tokens"]
                or tin > len(chat.encode(target.body))
            ):
                raise CallUnknown("response_or_usage_unknown")
            # Only public text and validated counters cross the boundary. Never
            # persist provider envelope, reasoning_content or raw tool arguments.
            report = chat.UsageReport(tokens_in=tin, tokens_out=tout)
            return Received(text, report)
        except CallUnknown:
            raise
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise CallUnknown("transport_or_response_unknown") from None
