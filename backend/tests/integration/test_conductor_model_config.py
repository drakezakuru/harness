"""Global model CAS and owner receipts on private PostgreSQL, with provider I/O forbidden."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.royal import ConductorSettings
from swarmdeck.services import commands, conductor_bridge, conductor_model_config
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=1)
OTHER = uuid.UUID(int=2)
PATH = "/api/v1/royal/conductor"


@pytest.fixture(autouse=True)
def no_provider_io(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("provider I/O is forbidden for model configuration")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(conductor_bridge, "list_bridge_models", forbidden)


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))

    async def forbidden_inventory():
        raise AssertionError("config GET must not invoke live inventory loader")

    app.state.conductor_info = {
        "url": "http://127.0.0.1:12040/v1", "default_model": "env/model",
        "models": forbidden_inventory,
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def envelope(revision, *, command_id=None, model="exact/model-a", fallbacks=None):
    return {
        "schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()),
        "expected_revision": revision,
        "payload": {"model": model, "fallbacks": fallbacks or []},
    }


async def current(sessionmaker):
    async with transaction(sessionmaker) as s:
        return await conductor_model_config.snapshot(s)


async def apply(sessionmaker, body, *, owner=OWNER):
    async with transaction(sessionmaker) as s:
        return await conductor_model_config.execute(
            s, owner_id=owner, command_id=uuid.UUID(body["command_id"]),
            expected_revision=body["expected_revision"], **body["payload"],
        )


async def test_lost_response_recovered_by_receipt_and_exact_replay(client, sessionmaker):
    before = (await client.get(PATH)).json()
    assert before["inventory_status"] == "unavailable" and before["available"] == []
    assert before["configured_refs"] == {"model": None, "fallbacks": []}
    body = envelope(before["revision"], fallbacks=["exact/fallback", "exact/fallback"])
    # Simulate client losing the response after the server commits.
    first = await client.put(PATH, json=body)
    assert first.status_code == 200
    receipt = await client.get("/api/commands/" + body["command_id"])
    assert receipt.status_code == 200 and receipt.json() == first.json()
    replay = (await client.put(PATH, json=body)).json()
    assert replay == {**receipt.json(), "replayed": True}
    assert receipt.json()["status"] == "completed"
    stored = await current(sessionmaker)
    assert stored == receipt.json()["result"]
    assert stored["fallbacks"] == ["exact/fallback"]
    assert int(stored["revision"]) > int(before["revision"])
    assert receipt.json()["revision"] == stored["revision"]
    await client.put(PATH, json={"model": "later/model"})
    replay_after_change = (await client.put(PATH, json=body)).json()
    assert replay_after_change == {**receipt.json(), "replayed": True}
    assert (await current(sessionmaker))["model"] == "later/model"


async def test_receipt_denies_other_owner_but_global_config_is_shared(client, sessionmaker):
    body = envelope((await current(sessionmaker))["revision"])
    assert (await client.put(PATH, json=body)).status_code == 200
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OTHER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as other:
        assert (await other.get("/api/commands/" + body["command_id"])).status_code == 404
        shared = (await other.get(PATH)).json()
        assert shared["model"] == "exact/model-a"
        # Same UUID is independent under another principal, not a cross-owner replay.
        changed = envelope(shared["revision"], command_id=body["command_id"], model="exact/model-b")
        result = await other.put(PATH, json=changed)
        assert result.status_code == 200 and result.json()["replayed"] is False
    assert (await client.get("/api/commands/" + body["command_id"])).json()["result"]["model"] == "exact/model-a"


@pytest.mark.parametrize("kind", ["same_id_same_body", "same_id_different_body", "different_id"])
async def test_concurrent_writers(sessionmaker, kind):
    before = await current(sessionmaker)
    first = envelope(before["revision"])
    second = dict(first)
    if kind == "same_id_different_body":
        second = {**second, "payload": {"model": "exact/model-b", "fallbacks": []}}
    if kind == "different_id":
        second = envelope(before["revision"], model="exact/model-b")
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_write():
        async with transaction(sessionmaker) as s:
            result = await conductor_model_config.execute(
                s, owner_id=OWNER, command_id=uuid.UUID(first["command_id"]),
                expected_revision=first["expected_revision"], **first["payload"],
            )
            entered.set()
            await release.wait()
            return result

    winner = asyncio.create_task(held_write())
    await entered.wait()
    follower = asyncio.create_task(apply(sessionmaker, second))
    try:
        done, _ = await asyncio.wait({follower}, timeout=0.1)
        assert not done  # blocked on receipt claim or singleton row, not racing writes
    finally:
        release.set()
    r1, r2 = await asyncio.gather(winner, follower, return_exceptions=True)
    assert r1.status.value == "completed"
    if kind == "same_id_same_body":
        assert r2.replayed and r2.result == r1.result
    elif kind == "same_id_different_body":
        assert isinstance(r2, SwarmError) and r2.code is ErrorCode.idempotency_conflict
    else:
        assert r2.status.value == "rejected" and r2.error.code == "stale_revision"
        assert r2.revision == r1.revision
    assert await current(sessionmaker) == r1.result


async def test_legacy_noop_and_aba_invalidate_cas_and_stale_rejection_replays(client, sessionmaker):
    before = await current(sessionmaker)
    stale_body = envelope(before["revision"])
    for model in (None, "exact/model-b", None):
        response = await client.put(PATH, json={"model": model, "fallbacks": []})
        assert response.status_code == 200
        assert response.json() == {"model": model, "fallbacks": []}  # legacy shape retained
        after = await current(sessionmaker)
        assert int(after["revision"]) > int(before["revision"])
        before = after
    stale = await client.put(PATH, json=stale_body)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
    receipt = (await client.get("/api/commands/" + stale_body["command_id"])).json()
    assert receipt["status"] == "rejected" and receipt["revision"] == before["revision"]
    await client.put(PATH, json={"model": "exact/model-c"})
    repeated = await client.put(PATH, json=stale_body)
    assert repeated.status_code == 409 and repeated.json() == stale.json()
    assert (await current(sessionmaker))["model"] == "exact/model-c"


@pytest.mark.parametrize("change", ["model", "fallbacks", "revision"])
async def test_same_id_changed_request_conflicts(client, sessionmaker, change):
    body = envelope((await current(sessionmaker))["revision"])
    first = (await client.put(PATH, json=body)).json()
    if change == "revision":
        body["expected_revision"] = first["revision"]
    elif change == "model":
        body["payload"]["model"] = "exact/model-b"
    else:
        body["payload"]["fallbacks"] = ["exact/fallback"]
    response = await client.put(PATH, json=body)
    assert response.status_code == 409 and response.json()["error"]["code"] == "idempotency_conflict"
    assert await current(sessionmaker) == first["result"]


@pytest.mark.parametrize("model,fallbacks", [("bad model!", []), ("valid/model", ["bad model"]), ("valid/model", ["a"] * 6)])
async def test_invalid_model_input_never_mutates(client, sessionmaker, model, fallbacks):
    before = await current(sessionmaker)
    body = envelope(before["revision"], model=model, fallbacks=fallbacks)
    assert (await client.put(PATH, json=body)).status_code == 422
    assert await current(sessionmaker) == before
    assert (await client.put(PATH, json=body["payload"])).status_code == 422
    assert await current(sessionmaker) == before


@pytest.mark.parametrize("revision", [None, 12, "1.0", "-1"])
async def test_envelope_requires_canonical_revision(client, sessionmaker, revision):
    before = await current(sessionmaker)
    assert (await client.put(PATH, json=envelope(revision))).status_code == 422
    assert await current(sessionmaker) == before


async def test_noop_new_command_is_not_inferred_from_value_equality(client, sessionmaker):
    before = await current(sessionmaker)
    body = envelope(before["revision"], model=None)
    result = (await client.put(PATH, json=body)).json()
    assert result["status"] == "completed" and not result["replayed"]
    assert int(result["revision"]) > int(before["revision"])
    assert (await client.get("/api/commands/" + body["command_id"])).json() == result


async def test_transaction_rollback_leaves_neither_settings_nor_receipt(sessionmaker):
    before = await current(sessionmaker)
    body = envelope(before["revision"])
    with pytest.raises(RuntimeError, match="rollback"):
        async with transaction(sessionmaker) as s:
            await conductor_model_config.execute(
                s, owner_id=OWNER, command_id=uuid.UUID(body["command_id"]),
                expected_revision=body["expected_revision"], **body["payload"],
            )
            raise RuntimeError("rollback")
    assert await current(sessionmaker) == before
    async with transaction(sessionmaker) as s:
        assert await commands.lookup_owner_command(s, principal_id=OWNER, command_id=uuid.UUID(body["command_id"])) is None


async def test_direct_legacy_setter_and_clock_rollback_preserve_monotonic_revision(sessionmaker):
    future = datetime(2100, 1, 1, 0, 0, 0, 123456, tzinfo=UTC)
    async with transaction(sessionmaker) as s:
        row = await s.scalar(select(ConductorSettings).where(ConductorSettings.id == 1).with_for_update())
        row.updated_at = future
    before = await current(sessionmaker)
    async with transaction(sessionmaker) as s:
        await conductor_bridge.set_settings(s, None, [])
        row = await s.get(ConductorSettings, 1)
        assert row.updated_at == future + timedelta(microseconds=1)
    after = await current(sessionmaker)
    assert int(after["revision"]) == int(before["revision"]) + 1
    result = await apply(sessionmaker, envelope(before["revision"]))
    assert result.error.code == "stale_revision"


async def test_non_owner_cannot_read_or_write_or_lookup_receipts(sessionmaker):
    class ServiceAuth:
        async def authenticate(self, request):
            return AuthContext(principal_id=OTHER, principal_kind=commands.PrincipalKind.service)

    app = create_app(sessionmaker, ServiceAuth())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get(PATH)).status_code == 403
        assert (await c.put(PATH, content="not json")).status_code == 403
        assert (await c.get("/api/commands/" + str(uuid.uuid4()))).status_code == 403


async def test_cached_inventory_is_not_confused_with_configured_references(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.conductor_info = {
        "url": "http://127.0.0.1:12040/v1", "default_model": "env/model",
        "available": ["inventory/exact", "invalid model", 123],
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        before = (await c.get(PATH)).json()
        assert before["available"] == ["inventory/exact"] and before["inventory_status"] == "cached"
        # Existing syntax validator remains authority, not a newly invented catalog gate.
        result = await c.put(PATH, json=envelope(before["revision"], model="configured/exact"))
        assert result.status_code == 200
        after = (await c.get(PATH)).json()
        assert after["configured_refs"]["model"] == "configured/exact"
        assert after["available"] == ["inventory/exact"]


@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:12040/v1", "http://127.0.0.1:12040/v1"),
    ("https://synthetic-user:synthetic-pass@example.test/v1", "https://example.test/v1"),
    ("https://example.test/v1?token=synthetic-secret#private-fragment", "https://example.test/v1?…"),
    ("https://synthetic-user:synthetic-pass@[::1]:12040/v1?key=synthetic-secret#private-fragment", "https://[::1]:12040/v1?…"),
    ("https://example.test/abcdefghijklmnopqrstuvwxyz012345/v1", "https://example.test/…/v1"),
    ("https://synthetic-user:synthetic-pass@example.test:invalid/v1?key=synthetic-secret", "…invalid-url…"),
])
async def test_bridge_url_sanitizes_userinfo_query_and_recognized_path_tokens(sessionmaker, url, expected):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.conductor_info = {"url": url, "default_model": "env/model"}
    before = await current(sessionmaker)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        response = await c.get(PATH)
    assert response.status_code == 200
    assert response.json()["bridge_url"] == expected
    for secret in ("synthetic-user", "synthetic-pass", "synthetic-secret", "private-fragment", "abcdefghijklmnopqrstuvwxyz012345"):
        assert secret not in response.text
    assert app.state.conductor_info["url"] == url  # projection only; never alter runtime routing
    assert await current(sessionmaker) == before


async def test_cross_owner_concurrent_same_revision_has_separate_receipts(sessionmaker):
    before = await current(sessionmaker)
    # Even identical UUIDs have independent owner receipts, but share the global CAS.
    command_id = uuid.uuid4()
    first = envelope(before["revision"], command_id=command_id)
    second = envelope(before["revision"], command_id=command_id, model="other/model")
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_owner_write():
        async with transaction(sessionmaker) as s:
            result = await conductor_model_config.execute(
                s, owner_id=OWNER, command_id=command_id,
                expected_revision=before["revision"], **first["payload"],
            )
            entered.set()
            await release.wait()
            return result

    winner = asyncio.create_task(held_owner_write())
    await entered.wait()
    follower = asyncio.create_task(apply(sessionmaker, second, owner=OTHER))
    try:
        done, _ = await asyncio.wait({follower}, timeout=0.1)
        assert not done
    finally:
        release.set()
    r1, r2 = await asyncio.gather(winner, follower)
    assert [r1.status.value, r2.status.value] == ["completed", "rejected"]
    assert r2.error.code == "stale_revision" and r2.revision == r1.revision
    assert not r1.replayed and not r2.replayed
    assert await current(sessionmaker) == r1.result
    for owner, result, body in ((OWNER, r1, first), (OTHER, r2, second)):
        app = create_app(sessionmaker, FixedOwnerAuthenticator(owner))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            receipt = await c.get("/api/commands/" + str(command_id))
            assert receipt.status_code == 200
            assert receipt.json() == result.model_dump(mode="json")
        replay = await apply(sessionmaker, body, owner=owner)
        assert replay.replayed
        assert replay.model_dump(exclude={"replayed"}) == result.model_dump(exclude={"replayed"})
    assert await current(sessionmaker) == r1.result


async def test_receipts_use_authenticated_principal_not_owner_group(sessionmaker):
    class SeparatePrincipalAuth:
        async def authenticate(self, request):
            return AuthContext(principal_id=OTHER, owner_id=OWNER, principal_kind=commands.PrincipalKind.owner)

    app = create_app(sessionmaker, SeparatePrincipalAuth())
    body = envelope((await current(sessionmaker))["revision"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        response = await c.put(PATH, json=body)
        assert response.status_code == 200
        assert (await c.get("/api/commands/" + body["command_id"])).json() == response.json()
    async with transaction(sessionmaker) as s:
        assert await commands.lookup_owner_command(s, principal_id=OWNER, command_id=uuid.UUID(body["command_id"])) is None
