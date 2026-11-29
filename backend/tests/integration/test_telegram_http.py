"""Owner HTTP registry and draft onboarding use the real integration service."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.services.commands import PrincipalKind

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=910)


class OwnerAuth:
    async def authenticate(self, request):
        return AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.owner, owner_id=OWNER)


async def test_owner_registry_route_returns_reference_and_publish_off(sessionmaker):
    app = create_app(sessionmaker, OwnerAuth())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post(
            "/api/telegram/registry", json={"kind": "bot", "label": "Synthetic editor"}
        )
        assert created.status_code == 200
        data = created.json()["data"]
        assert data["credential_id"] is None and data["enabled"] is False
        snapshot = await client.get("/api/telegram")
        assert snapshot.status_code == 200
        assert snapshot.json()["data"]["status"]["external_sending"] is False
        assert snapshot.headers["cache-control"] == "no-store"
        bad = await client.patch(
            "/api/telegram/registry/" + data["id"], json={"expected_revision": 99, "enabled": True}
        )
        assert bad.status_code == 409


async def test_local_emoji_preview_is_owner_private(sessionmaker):
    app = create_app(sessionmaker, OwnerAuth())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/telegram/emoji/preview")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content.startswith(b"\x89PNG")
        assert response.headers["cache-control"] == "no-store"


async def test_snapshot_reports_source_health(sessionmaker):
    from swarmdeck.core.db import transaction
    from swarmdeck.services import telegram as svc
    from swarmdeck.wire import telegram as dto

    app = create_app(sessionmaker, OwnerAuth())
    async with transaction(sessionmaker) as session:
        account = await svc.register(session, OWNER, dto.RegistryInput(kind="account", label="Reader", enabled=True))
        await svc.register(session, OWNER, dto.RegistryInput(kind="source", label="chan", parent_id=account.id, remote_id="@chan", enabled=True))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        health = (await client.get("/api/telegram")).json()["data"]["source_health"]
    assert [(h["label"], h["enabled"], h["cursor_status"], h["posts"], h["last_run_status"]) for h in health] == [("chan", True, "active", 0, None)]


async def test_source_health_reports_the_share_the_digest_filter_drops_over_recent_posts(sessionmaker):
    import uuid
    from datetime import UTC, datetime, timedelta

    from swarmdeck.core.db import transaction
    from swarmdeck.core.models.telegram import TelegramMessage
    from swarmdeck.services import telegram as svc
    from swarmdeck.wire import telegram as dto

    app = create_app(sessionmaker, OwnerAuth())
    async with transaction(sessionmaker) as session:
        account = await svc.register(session, OWNER, dto.RegistryInput(kind="account", label="Reader", enabled=True))
        noisy = await svc.register(session, OWNER, dto.RegistryInput(kind="source", label="шумный", parent_id=account.id, remote_id="@noisy", enabled=True))
        await svc.register(session, OWNER, dto.RegistryInput(kind="source", label="пустой", parent_id=account.id, remote_id="@empty", enabled=True))
        posts = ["Бесплатные кредиты OpenAI https://example.com/a", "погода сегодня", "анекдот про кота", "cvv live cards дёшево"]
        for number, body in enumerate(posts):
            session.add(TelegramMessage(
                id=uuid.uuid4(), source_id=noisy.id, remote_id=str(number), content_hash=f"h{number}", body=body, metrics={},
                observed_at=datetime.now(UTC) - timedelta(minutes=number),
            ))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        health = {h["label"]: h for h in (await client.get("/api/telegram")).json()["data"]["source_health"]}
    # канон 2026-10-15: карточный пост больше не отбрасывается (группа C снята) — фильтр режет только «не по теме» (2 из 4)
    assert (health["шумный"]["filtered_share"], health["шумный"]["sampled"]) == (0.5, 4)
    assert (health["пустой"]["filtered_share"], health["пустой"]["sampled"]) == (None, 0)
