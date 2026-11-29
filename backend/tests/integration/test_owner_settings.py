"""Настройка доверия к claim: сервис, аудит, outbox и owner-only API."""

import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator, FixedServiceAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import owner_settings
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=731)


async def test_default_mode_revision_audit_and_card_requirement(sessionmaker):
    async with transaction(sessionmaker) as session:
        initial = await owner_settings.get_claim_trust(session)
        assert initial.mode == "auto" and initial.revision == 1
        assert await owner_settings.claim_requires_confirmation(session, "none") is False
        assert await owner_settings.claim_requires_confirmation(session, "unknown") is True

    async with transaction(sessionmaker) as session:
        confirmed = await owner_settings.set_claim_trust(
            session,
            "confirm",
            expected_revision=1,
            actor_id=OWNER,
            correlation_id=uuid.uuid4(),
        )
        assert confirmed.mode == "confirm" and confirmed.revision == 2
        assert await owner_settings.claim_requires_confirmation(session, "none") is True

    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as stale:
            await owner_settings.set_claim_trust(
                session,
                "auto",
                expected_revision=1,
                actor_id=OWNER,
                correlation_id=uuid.uuid4(),
            )
        assert stale.value.code is ErrorCode.stale_revision

    async with sessionmaker() as session:
        audit = (await session.execute(text("""
SELECT actor_id, action, entity_type, before_state, after_state, revision, occurred_at
FROM audit_log
WHERE entity_type = 'owner_settings' AND revision = 2
"""))).one()
        assert audit.actor_id == OWNER
        assert audit.action == "claim_trust.changed" and audit.entity_type == "owner_settings"
        assert audit.before_state == {"mode": "auto"} and audit.after_state == {"mode": "confirm"}
        assert audit.revision == 2 and audit.occurred_at is not None
        assert await session.scalar(text("SELECT count(*) FROM outbox_events WHERE type = 'system.changed' AND entity_revision = 2")) == 1


async def test_owner_only_http_api_and_optimistic_revision(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))

    def command(mode, revision):
        return {
            "schema_version": "0.2",
            "command_id": str(uuid.uuid4()),
            "expected_revision": revision,
            "payload": {"mode": mode},
        }

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        initial = await client.get("/api/settings/claim-trust")
        assert initial.status_code == 200
        assert initial.json()["mode"] == "auto" and initial.json()["revision"] == "1"

        changed = await client.patch("/api/settings/claim-trust", json=command("confirm", "1"))
        assert changed.status_code == 200 and changed.json()["result"]["revision"] == "2"
        stale = await client.patch("/api/settings/claim-trust", json=command("auto", "1"))
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
        invalid = await client.patch("/api/settings/claim-trust", json=command("yes", "2"))
        assert invalid.status_code == 422
        missing_revision = await client.patch("/api/settings/claim-trust", json=command("auto", None))
        assert missing_revision.status_code == 422

    non_owner_app = create_app(sessionmaker, FixedServiceAuthenticator("test"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=non_owner_app), base_url="http://t") as client:
        denied = await client.get("/api/settings/claim-trust")
        assert denied.status_code == 403
