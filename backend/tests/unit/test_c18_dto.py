from __future__ import annotations

import os
import uuid

import pytest
from pydantic import ValidationError

from swarmdeck.wire.c18_credentials import CredentialRead, SourceRead


def credential_payload() -> dict[str, object]:
    return {
        "credential_id": str(uuid.UUID(int=1)),
        "revision": "1",
        "zone": "owner",
        "provider": "provider",
        "kind": "api_key",
        "mask": "last",
        "manual_enabled": False,
        "technical_health": "unverified",
        "expires_at": None,
        "source_ids": [],
        "secret_version": "1",
    }


def test_credential_read_contains_only_metadata() -> None:
    result = CredentialRead.model_validate(credential_payload())
    assert result.mask == "last"
    assert len(result.mask) <= 4
    assert result.manual_enabled is False
    assert result.technical_health == "unverified"


@pytest.mark.parametrize("field", ["secret", "secret_ciphertext", "secret_hmac", "token"])
def test_credential_read_rejects_secret_fields(field: str) -> None:
    payload = credential_payload()
    payload[field] = "synthetic-" + os.urandom(16).hex()
    with pytest.raises(ValidationError) as caught:
        CredentialRead.model_validate(payload)
    assert field in {str(error["loc"][0]) for error in caught.value.errors()}


def test_source_read_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        SourceRead.model_validate(
            {
                "source_id": str(uuid.UUID(int=1)),
                "revision": "1",
                "credential_id": str(uuid.UUID(int=2)),
                "endpoint_policy_id": str(uuid.UUID(int=3)),
                "protocol": "openai_chat",
                "model_aliases": ["default"],
                "capabilities": ["llm.free"],
                "manual_enabled": False,
                "breaker": "closed",
                "retry_at": None,
                "technical_health": "unverified",
                "secret": "not-a-DTO-field",
            }
        )


def test_source_read_validates_health_and_revision() -> None:
    result = SourceRead.model_validate(
        {
            "source_id": str(uuid.UUID(int=1)),
            "revision": "2",
            "credential_id": str(uuid.UUID(int=2)),
            "endpoint_policy_id": str(uuid.UUID(int=3)),
            "protocol": "anthropic_messages",
            "model_aliases": [],
            "capabilities": [],
            "manual_enabled": False,
            "breaker": "open",
            "retry_at": None,
            "technical_health": "transient",
        }
    )
    assert result.technical_health == "transient"
