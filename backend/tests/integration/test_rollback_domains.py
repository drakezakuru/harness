"""C21 по HTTP: снимок и откат версий промптов и официальных доменов; квитанция честна про то, что вернуть нельзя."""

import asyncio
import uuid

import httpx
import pytest
from test_rollback_points import _seed_task_run  # noqa: F401

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.services import approvals, official_domains, profiles, prompts, rollback
from swarmdeck.services.rollback import DomainRevert, RollbackContext
from swarmdeck.services.rollback_domains import ConfigDomainHandler
from swarmdeck.wire.c21_rollback import RollbackCaptureDTO
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=92)
AUTHOR = uuid.UUID(int=5)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def command(payload, revision, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def publish(sessionmaker, kind, name, content, revision):
    async with sessionmaker.begin() as session:
        return await prompts.publish(session, kind=kind, name=name, content=content, author_id=AUTHOR, expected_revision=revision)


async def current_text(sessionmaker, kind, name):
    async with sessionmaker.begin() as session:
        pointer = await prompts.current(session, kind=kind, name=name)
        return await prompts.version_content(session, pointer.version.version_id)


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def take_point(client, domains):
    response = await client.post("/api/rollback/points", json=command({"reason": "перед правкой", "domains": domains}, None))
    assert response.status_code == 201, response.text
    return response.json()["result"]


async def revert(client, sessionmaker, point):
    revert_id = uuid.uuid4()
    point_id = uuid.UUID(point["rollback_point_id"])
    target = rollback.revert_approval_target(revert_id, point_id, point["expected_revision"])
    async with sessionmaker.begin() as session:
        approval = await approvals.create_approval(session, owner_id=OWNER, target=target, approved=True)
    response = await client.post(
        "/api/rollback/revert",
        json=command({"rollback_point_id": str(point_id), "approval_id": str(approval.approval_id)}, point["expected_revision"], revert_id),
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


async def test_prompts_and_official_domains_come_back_with_one_revert(client, sessionmaker):
    first = await publish(sessionmaker, "common", "common", "старый общий", None)
    async with sessionmaker.begin() as session:
        await official_domains.set_official(session, "example.com", official=True)
    point = await take_point(client, ["prompts", "config"])
    assert point["state"] == "ready" and point["domains"] == ["prompts", "config"]

    await publish(sessionmaker, "common", "common", "новый общий", first.revision)
    async with sessionmaker.begin() as session:
        await official_domains.set_official(session, "example.com", official=False)
        await official_domains.set_official(session, "other.org", official=True)

    receipt = await revert(client, sessionmaker, point)
    assert receipt["state"] == "reverted" and receipt["reverted_domains"] == ["prompts", "config"] and receipt["skipped_domains"] == []
    assert await current_text(sessionmaker, "common", "common") == "старый общий"
    async with sessionmaker.begin() as session:
        assert await official_domains.list_domains(session) == ["example.com"]


PROFILE = {
    "name": "Ежедневный обход", "categories": ["llm"], "languages": ["ru"], "source_refs": [], "filters": {},
    "free_text": None, "schedule": None, "enabled": True,
}


async def test_search_profiles_come_back_with_the_config_domain_and_a_new_one_is_reported(client, sessionmaker):
    async with sessionmaker.begin() as session:
        kept = await profiles.create_profile(session, PROFILE)
    point = await take_point(client, ["config"])
    async with sessionmaker.begin() as session:
        await profiles.update_profile(session, kept.profile_id, expected_revision=kept.revision, patch={"name": "Испорчено", "enabled": False})
        created = await profiles.create_profile(session, {**PROFILE, "name": "Новый после точки"})

    receipt = await revert(client, sessionmaker, point)
    assert receipt["state"] == "partial" and receipt["skipped_domains"] == [{"domain": "config", "reason": "new_targets_kept"}]
    async with sessionmaker.begin() as session:
        restored = await profiles.get_profile(session, kept.profile_id)
        assert restored.name == PROFILE["name"] and restored.enabled is True
        assert (await profiles.get_profile(session, created.profile_id)).name == "Новый после точки"


async def test_a_prompt_target_created_after_the_point_is_reported_not_hidden(client, sessionmaker):
    await publish(sessionmaker, "common", "common", "общий", None)
    point = await take_point(client, ["prompts"])
    await publish(sessionmaker, "role", "researcher", "роль после точки", None)

    receipt = await revert(client, sessionmaker, point)
    assert receipt["state"] == "partial" and receipt["reverted_domains"] == []
    assert receipt["skipped_domains"] == [{"domain": "prompts", "reason": "new_targets_kept"}]
    assert await current_text(sessionmaker, "role", "researcher") == "роль после точки"


async def test_capture_validates_input_and_a_repeated_command_returns_the_same_point(client):
    bad = await client.post("/api/rollback/points", json=command({"reason": "x", "domains": ["db_rows"]}, None))
    assert bad.status_code == 422
    dup = await client.post("/api/rollback/points", json=command({"reason": "x", "domains": ["config", "config"]}, None))
    assert dup.status_code == 422
    with_revision = await client.post("/api/rollback/points", json=command({"reason": "x", "domains": ["config"]}, "1"))
    assert with_revision.status_code in (409, 422)
    sent = command({"reason": "один раз", "domains": ["config"]}, None)
    one, two = await client.post("/api/rollback/points", json=sent), await client.post("/api/rollback/points", json=sent)
    assert one.status_code == two.status_code == 201 and one.json()["result"] == two.json()["result"]
    listed = (await client.get("/api/rollback/points")).json()["items"]
    assert [p["rollback_point_id"] for p in listed] == [one.json()["result"]["rollback_point_id"]]


async def test_a_system_point_cannot_be_reverted_without_approval(client, sessionmaker):
    point = await take_point(client, ["config"])
    refused = await client.post(
        "/api/rollback/revert", json=command({"rollback_point_id": point["rollback_point_id"]}, point["expected_revision"])
    )
    assert refused.status_code == 403 and refused.json()["error"]["code"] == ErrorCode.approval_required.value


async def test_a_confirmed_owner_click_records_the_approval_itself_for_a_system_point(client, sessionmaker):
    first = await publish(sessionmaker, "common", "common", "до", None)
    point = await take_point(client, ["prompts"])
    await publish(sessionmaker, "common", "common", "после", first.revision)
    response = await client.post(
        "/api/rollback/revert",
        json=command({"rollback_point_id": point["rollback_point_id"], "confirmed": True}, point["expected_revision"]),
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["state"] == "reverted"
    assert await current_text(sessionmaker, "common", "common") == "до"
    again = await client.post(
        "/api/rollback/revert",
        json=command({"rollback_point_id": point["rollback_point_id"], "confirmed": True}, point["expected_revision"]),
    )
    assert again.status_code == 409  # точка уже использована другим откатом


async def test_two_concurrent_reverts_of_one_point_cannot_both_succeed(sessionmaker, owner_engine):
    task_id, _ = await _seed_task_run(owner_engine)
    handlers = {"config": ConfigDomainHandler()}
    request = RollbackCaptureDTO(
        scope="task", reason="r", trigger="manual", task_id=str(task_id), run_id=None, release_id=None,
        consistency_epoch="1", expected_revision="1", domains=["config"],
    )
    async with sessionmaker.begin() as session:
        point = await rollback.capture_rollback_point(session, request, handlers=handlers)

    async def attempt():
        try:
            async with sessionmaker.begin() as session:
                return await rollback.revert_rollback_point(
                    session, revert_id=uuid.uuid4(), rollback_point_id=uuid.UUID(point.rollback_point_id),
                    expected_revision="1", handlers=handlers,
                )
        except SwarmError as exc:
            return exc

    results = await asyncio.gather(attempt(), attempt(), attempt())
    errors = [r for r in results if isinstance(r, SwarmError)]
    assert len(results) - len(errors) == 1 and {e.code for e in errors} == {ErrorCode.state_conflict}


async def test_a_config_revert_that_ends_with_a_different_list_is_not_reported_as_reverted(sessionmaker, monkeypatch):
    context = RollbackContext(point_id=uuid.uuid4(), workspace_root=None, snapshot_root=None, paths=(), allowlist=())
    async with sessionmaker.begin() as session:
        await official_domains.set_official(session, "example.com", official=True)
        manifest = (await ConfigDomainHandler().capture(session, context)).manifest
        await official_domains.set_official(session, "example.com", official=False)

    original = official_domains.set_official

    async def noisy(session, domain, *, official):
        result = await original(session, domain, official=official)
        await original(session, "intruder.example", official=True)  # правка, пришедшая во время отката
        return result

    monkeypatch.setattr(official_domains, "set_official", noisy)
    async with sessionmaker.begin() as session:
        assert await ConfigDomainHandler().revert(session, context, manifest) == DomainRevert(False, "changed_concurrently")
