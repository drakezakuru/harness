"""Bounded final slice: real CLI, TLS, owner auth, PostgreSQL and an independent web REST client.

Participant acknowledgements and restore quarantine are explicit synthetic test setup.
Readiness comes from the imported gateway run fixture; no restore operation is invoked.
No configured model/worker or packaged GUI is claimed by these tests.
"""
import asyncio
import io
import json
import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import CommandReceipt, SystemControl
from swarmdeck.core.models.posts import PostDraft
from swarmdeck.core.models.stop import StopAck, StopBarrier
from swarmdeck.services import posts, stop
from swarmdeck.wire.c15_system import AckState
from swarmdeck.wire.c16_backup import RESTORE_REASON
from tests.integration.test_harness_parity_core_pg import (  # noqa: F401 fixture closure
    OWNER,
    _recorded,
    chat_id,
    count,
    frame,
    https,
    node_id,
    owner_sessions,
    p,
    panel,
    parity,
    row,
)
from tests.integration.test_harness_parity_core_pg import (
    app_client as app_client,
)
from tests.integration.test_harness_parity_core_pg import (
    cfg as cfg,
)
from tests.integration.test_harness_parity_core_pg import (
    headers as headers,
)
from tests.integration.test_harness_parity_core_pg import (
    run as run,
)
from tests.integration.test_harness_parity_core_pg import (
    store as store,
)

pytestmark = pytest.mark.pg


@pytest.fixture
def owner_settings_authorities(app_client, tmp_path, monkeypatch):
    from swarmdeck.api.routes import autopilot_execution_policy as policy_route
    from swarmdeck.api.routes import desktop_resource_profile as resource_route
    from swarmdeck.services.autopilot_execution_policy import AutopilotExecutionPolicyStore
    from swarmdeck.services.desktop_resource_profile import DesktopResourceProfileStore

    (tmp_path / "resource").mkdir(mode=0o700)
    (tmp_path / "policy").mkdir(mode=0o700)
    resource = DesktopResourceProfileStore(tmp_path / "resource" / "profile.json")
    policy = AutopilotExecutionPolicyStore(tmp_path / "policy" / "policy.json")
    resource.provision()
    policy.provision()
    app = app_client._transport.app
    app.dependency_overrides[resource_route.profile_store] = lambda: resource
    app.dependency_overrides[policy_route.policy_store] = lambda: policy
    # No bridge/network or upstream declaration probe: a named local catalog stand.
    registry = {"providers": {"zb": {"baseURL": "http://127.0.0.1:12057/v1", "npm": "@ai-sdk/openai-compatible",
        "models": {name: {} for name in ("gpt-6.1-sol", "sonnet-5.5", "gpt-6-astra")}}}}
    monkeypatch.setattr(policy_route, "load_registry", lambda: registry)
    monkeypatch.setattr(policy_route, "_bridge_declarations", lambda: [{"id": "us.anthropic.claude-opus-4-6-v1"}])
    yield resource, policy
    app.dependency_overrides.pop(resource_route.profile_store, None)
    app.dependency_overrides.pop(policy_route.policy_store, None)


async def owner_settings_cli(cfg, *argv):
    from sqwidix import cli
    out, err = io.StringIO(), io.StringIO()
    code = await asyncio.to_thread(cli.main, [*argv, "--config", str(cfg), "--json"], stdout=out, stderr=err)
    return code, json.loads(out.getvalue()), err.getvalue()


async def test_desktop_resources_real_authority_cli_and_independent_owner_client(cfg, app_client, headers, owner_settings_authorities):
    resource, _ = owner_settings_authorities
    path = "/api/harness/desktop-resource-profile"
    code, initial, err = await owner_settings_cli(cfg, "desktop-resources", "show")
    assert code == 0, err
    assert initial["limits"] == (await panel(app_client, headers, path))["limits"]
    cid = str(uuid.uuid4())
    args = ["desktop-resources", "set", "--expected-revision", initial["revision"], "--command-id", cid,
            "--tasks-max", "400", "--memory-max-mib", "2048", "--cpu-quota-percent", "200"]
    code, receipt, err = await owner_settings_cli(cfg, *args)
    assert code == 0, err
    assert receipt["revision"] == "2" and receipt["command_id"] == cid
    assert resource.read()["limits"] == receipt["limits"] == (await panel(app_client, headers, path))["limits"]
    assert (await owner_settings_cli(cfg, *args))[1] == receipt
    args[5] = str(uuid.uuid4())
    assert (await owner_settings_cli(cfg, *args))[0] == 3
    rejected = await app_client.put(path, headers={k: v for k, v in headers.items() if k.lower() != "x-csrf-token"},
        json={"expected_revision": "2", "command_id": str(uuid.uuid4()), "limits": receipt["limits"]})
    assert rejected.status_code == 403
    assert resource.read()["revision"] == "2"


async def test_execution_policy_real_authority_cli_catalog_cas_and_replay(cfg, app_client, headers, owner_settings_authorities):
    _, store = owner_settings_authorities
    path = "/api/autopilot/execution-policy"
    code, initial, err = await owner_settings_cli(cfg, "execution-policy", "show")
    assert code == 0, err
    value = initial["settings"]
    value["context_tokens"] = 450000
    value["autopilots"]["harness"]["fallback_models"] = ["zb/us.anthropic.claude-opus-4-6-v1", "zb/gpt-6-astra"]
    args = ["execution-policy", "set", "--expected-revision", initial["revision"], "--command-id", str(uuid.uuid4()),
            "--settings-json", json.dumps(value)]
    code, receipt, err = await owner_settings_cli(cfg, *args)
    assert code == 0, err
    assert receipt["settings"]["fallback_attempts"] == 2 and receipt["revision"] == "2"
    assert store.read()["settings"] == value == (await panel(app_client, headers, path))["settings"]
    assert (await owner_settings_cli(cfg, *args))[1] == receipt
    args[5] = str(uuid.uuid4())
    assert (await owner_settings_cli(cfg, *args))[0] == 3
    code, catalog, err = await owner_settings_cli(cfg, "execution-policy", "models")
    assert code == 0, err
    opus = next(m for m in catalog["models"] if m["ref"] == "zb/us.anthropic.claude-opus-4-6-v1")
    assert opus["selectable"] and opus["declared"] and not opus["registered"]
    assert opus["available"] is None and opus["context_tokens"] is None


async def test_system_stop_cli_durable_intent_replay_and_independent_read(cfg, app_client, headers):
    initial = (await panel(app_client, headers, "/api/system"))["data"]
    assert initial["paused"] is False
    code, _, _ = await parity(cfg, "system.stop")
    assert code == 2
    assert (await panel(app_client, headers, "/api/system"))["data"] == initial
    cid = str(uuid.uuid4())
    args = ["--yes", "--command-id", cid]
    code, out, err = await parity(cfg, "system.stop", *args)
    assert code == 0, err
    receipt = frame(out)
    assert receipt["command_id"] == cid
    assert receipt["data"]["status"] == "accepted"
    barrier = receipt["data"]["result"]
    assert barrier["reason"] == "owner_stop" and barrier["barrier_id"]
    changed = (await panel(app_client, headers, "/api/system"))["data"]
    assert changed["paused"] is True
    assert int(changed["revision"]) > int(initial["revision"])
    assert changed["stop_barrier"]["barrier_id"] == barrier["barrier_id"]
    assert int(changed["stop_epoch"]) > int(initial["stop_epoch"])
    code, out, err = await parity(cfg, "system.stop", *args)
    assert code == 0 and frame(out)["data"]["replayed"] is True, err
    code, out, err = await parity(cfg, "system.get")
    assert code == 0, err
    seen = frame(out)["data"]["data"]
    assert seen["revision"] == changed["revision"]
    assert seen["stop_epoch"] == changed["stop_epoch"]
    assert seen["stop_barrier"]["barrier_id"] == barrier["barrier_id"]
    # A fresh command coalesces with the active barrier rather than advancing the epoch.
    code, _, err = await parity(cfg, "system.stop", "--yes")
    assert code == 0, err
    after = (await panel(app_client, headers, "/api/system"))["data"]
    assert after["stop_epoch"] == changed["stop_epoch"]
    assert after["stop_barrier"]["barrier_id"] == barrier["barrier_id"]


async def test_system_resume_cli_guards_stale_acknowledgements_and_replay(cfg, app_client, headers, sessionmaker, run):
    initial = (await panel(app_client, headers, "/api/system"))["data"]
    assert initial["dispatch_ready"] is True and initial["readiness_id"] is not None
    code, out, err = await parity(cfg, "system.stop", "--yes")
    assert code == 0, err
    barrier = frame(out)["data"]["result"]
    bid = uuid.UUID(barrier["barrier_id"])
    stopped = await row(sessionmaker, SystemControl, 1)
    rev = str(stopped.revision)
    params = p(barrier_id=bid)
    for args in ([], ["--yes"], ["--revision", rev]):
        code, _, _ = await parity(cfg, "system.resume", *params, *args)
        assert code == 2
    code, _, err = await parity(cfg, "system.resume", *params, "--revision", initial["revision"], "--yes")
    assert code == 3 and "stale_revision" in err
    code, _, err = await parity(cfg, "system.resume", *params, "--revision", rev, "--yes")
    assert code == 3 and "state_conflict" in err  # required participants have not stopped
    unchanged = await row(sessionmaker, SystemControl, 1)
    assert unchanged.paused is True and unchanged.revision == stopped.revision
    assert (await row(sessionmaker, StopBarrier, bid)).resumed_at is None

    assert barrier["required_participants"]  # never replace real requirements with an empty set
    async with transaction(sessionmaker) as session:
        for participant in barrier["required_participants"]:
            # Explicit SYNTHETIC participant acknowledgements, not evidence of real worker shutdown.
            await stop.configure_participant(session, participant, configured=True)
            acknowledged = await stop.acknowledge(
                session, participant=participant, barrier_id=bid, stop_epoch=int(barrier["stop_epoch"]),
                state=AckState.stopped, pending_refs=[],
            )
        assert acknowledged.state.value == "stopped"
    assert await count(sessionmaker, StopAck, StopAck.barrier_id == bid) == len(barrier["required_participants"])
    cid = str(uuid.uuid4())
    argv = [*params, "--revision", rev, "--yes", "--command-id", cid]
    code, out, err = await parity(cfg, "system.resume", *argv)
    assert code == 0, err
    result = frame(out)["data"]
    assert result["replayed"] is False and result["result"]["paused"] is False
    resumed = await row(sessionmaker, SystemControl, 1)
    saved_barrier = await row(sessionmaker, StopBarrier, bid)
    assert resumed.paused is False and resumed.revision == stopped.revision + 1
    assert resumed.stop_epoch == stopped.stop_epoch and saved_barrier.resumed_at is not None
    code, out, err = await parity(cfg, "system.resume", *argv)
    assert code == 0 and frame(out)["data"]["replayed"] is True, err
    replayed = await row(sessionmaker, SystemControl, 1)
    replayed_barrier = await row(sessionmaker, StopBarrier, bid)
    assert (replayed.revision, replayed.stop_epoch, replayed.paused) == (resumed.revision, resumed.stop_epoch, False)
    assert (replayed_barrier.revision, replayed_barrier.resumed_at) == (saved_barrier.revision, saved_barrier.resumed_at)
    assert await count(sessionmaker, CommandReceipt, CommandReceipt.command_id == uuid.UUID(cid)) == 1
    seen = (await panel(app_client, headers, "/api/system"))["data"]
    assert seen["paused"] is False and seen["stop_barrier"] is None and seen["revision"] == str(resumed.revision)


@pytest.fixture
async def restore_quarantine(sessionmaker, run):
    """SQL-only analogue of test_restore_resume.quarantine, with imported readiness."""
    restore_id = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        snapshot = await stop.get_system_snapshot(session)
        assert snapshot.dispatch_ready is True and snapshot.readiness_id is not None
        await session.execute(
            text("UPDATE system_control SET paused = true, pause_reason = :reason, restore_id = :id, revision = revision + 1"),
            {"reason": RESTORE_REASON, "id": restore_id},
        )
    return restore_id


@pytest.mark.parametrize("separate_stop", [False, True], ids=["quarantine-only", "separate-stop-pause"])
async def test_restore_resume_cli_stale_wrong_restore_replay_and_separate_stop_pause(
        cfg, app_client, headers, sessionmaker, restore_quarantine, separate_stop):
    restore_id = restore_quarantine
    if separate_stop:
        # Same separate STOP pause simulation as test_restore_resume; no restore operations.
        async with transaction(sessionmaker) as session:
            await session.execute(text("UPDATE system_control SET pause_reason = 'СТОП владельца'"))
    before = await row(sessionmaker, SystemControl, 1)
    rev = str(before.revision)
    params = p(restore_id=restore_id)
    for args in ([], ["--yes"], ["--revision", rev]):
        code, _, _ = await parity(cfg, "system.restore_resume", *params, *args)
        assert code == 2
    code, _, err = await parity(cfg, "system.restore_resume", *params, "--revision", str(before.revision - 1), "--yes")
    assert code == 3 and "stale_revision" in err
    code, _, err = await parity(cfg, "system.restore_resume", *p(restore_id=uuid.uuid4()), "--revision", rev, "--yes")
    assert code == 2 and "not_found" in err
    unchanged = await row(sessionmaker, SystemControl, 1)
    assert (unchanged.restore_id, unchanged.revision, unchanged.paused) == (restore_id, before.revision, True)
    cid = str(uuid.uuid4())
    argv = [*params, "--revision", rev, "--yes", "--command-id", cid]
    code, out, err = await parity(cfg, "system.restore_resume", *argv)
    assert code == 0, err
    assert frame(out)["data"]["replayed"] is False
    changed = await row(sessionmaker, SystemControl, 1)
    assert changed.restore_id is None and changed.revision == before.revision + 1
    assert changed.paused is separate_stop
    assert (changed.stop_epoch, changed.restore_epoch) == (before.stop_epoch, before.restore_epoch)
    code, out, err = await parity(cfg, "system.restore_resume", *argv)
    assert code == 0 and frame(out)["data"]["replayed"] is True, err
    replayed = await row(sessionmaker, SystemControl, 1)
    assert (replayed.revision, replayed.paused, replayed.restore_id, replayed.updated_at) == (
        changed.revision, separate_stop, None, changed.updated_at)
    assert await count(sessionmaker, CommandReceipt, CommandReceipt.command_id == uuid.UUID(cid)) == 1
    # A new CID cannot repeat a completed restore release, even with the current revision.
    code, _, err = await parity(cfg, "system.restore_resume", *params, "--revision", str(changed.revision), "--yes")
    assert code == 2 and "not_found" in err
    seen = (await panel(app_client, headers, "/api/system"))["data"]
    assert seen["paused"] is separate_stop and seen["revision"] == str(changed.revision)
    assert [h["kind"] for h in seen["holds"]] == (["system"] if separate_stop else [])
    if separate_stop:
        assert changed.pause_reason == "СТОП владельца"


async def test_features_cli_toggle_replay_stale_and_independent_read(cfg, app_client, headers, sessionmaker):
    code, out, err = await parity(cfg, "features.get")
    assert code == 0, err
    initial = frame(out)["data"]
    assert initial["revision"].isdigit() and [f["feature"] for f in initial["features"]] == ["search", "browser", "sandbox"]
    assert initial == (await panel(app_client, headers, "/api/settings/features"))
    params = p(disabled='["browser"]')
    for args in ([], ["--yes"], ["--revision", initial["revision"]]):
        code, _, _ = await parity(cfg, "features.set", *params, *args)
        assert code == 2
    assert (await panel(app_client, headers, "/api/settings/features")) == initial
    cid = str(uuid.uuid4())
    argv = [*params, "--revision", initial["revision"], "--yes", "--command-id", cid]
    code, out, err = await parity(cfg, "features.set", *argv)
    assert code == 0, err
    result = frame(out)["data"]
    assert result["replayed"] is False
    changed = result["result"]
    assert changed["revision"] == str(int(initial["revision"]) + 1)
    by_name = {f["feature"]: f for f in changed["features"]}
    assert by_name["browser"]["disabled_by_owner"] is True and by_name["search"]["disabled_by_owner"] is False
    assert (await panel(app_client, headers, "/api/settings/features"))["revision"] == changed["revision"]
    code, out, err = await parity(cfg, "features.set", *argv)
    assert code == 0 and frame(out)["data"]["replayed"] is True, err
    assert await count(sessionmaker, CommandReceipt, CommandReceipt.command_id == uuid.UUID(cid)) == 1
    code, _, err = await parity(cfg, "features.set", *params, "--revision", initial["revision"], "--yes")
    assert code == 3 and "stale_revision" in err
    code, _, err = await parity(cfg, "features.set", *p(disabled='["bot"]'), "--revision", changed["revision"], "--yes")
    assert code == 2  # unknown switch names are validation errors, nothing changes
    seen = (await panel(app_client, headers, "/api/settings/features"))
    assert seen["revision"] == changed["revision"]
    assert {f["feature"]: f["disabled_by_owner"] for f in seen["features"]}["browser"] is True
    code, out, err = await parity(cfg, "features.get")
    assert code == 0 and frame(out)["data"] == seen, err


async def test_posts_cli_cas_validation_approval_and_second_client(cfg, app_client, headers, sessionmaker):
    async def run(action, **params):
        code, out, err = await parity(cfg, action, *p(**params), "--yes")
        assert code == 0, err
        return frame(out)["data"]["data"]

    before = await count(sessionmaker, PostDraft)
    code, _, _ = await parity(cfg, "posts.create", *p(html="<b>draft</b>"))
    assert code == 2 and await count(sessionmaker, PostDraft) == before
    draft = await run("posts.create", html="<b>draft</b>", title="parity")
    post = draft["id"]
    assert draft["revision"] == 1 and draft["status"] == "draft"
    assert await count(sessionmaker, PostDraft) == before + 1
    assert (await row(sessionmaker, PostDraft, uuid.UUID(post))).html == "<b>draft</b>"
    assert (await panel(app_client, headers, f"/api/posts/{post}"))["data"] == draft
    listed = await run("posts.list", status="draft")
    assert post in [item["id"] for item in listed["items"]]
    assert await run("posts.get", post_id=post) == draft
    assert (await run("posts.validate", html="<b>x</b>"))["ok"] is True
    assert (await run("posts.validate", html="<script>x</script>"))["ok"] is False

    for args in ([], ["--revision", "1"]):
        code, _, _ = await parity(cfg, "posts.edit", *p(post_id=post, html="changed"), *args)
        assert code == 2
    code, out, err = await parity(cfg, "posts.edit", *p(post_id=post, html="<i>changed</i>"), "--revision", "1", "--yes")
    assert code == 0, err
    assert frame(out)["data"]["data"]["revision"] == 2
    for action, params in (("posts.edit", {"html": "lost"}), ("posts.approve", {}), ("posts.reject", {})):
        code, _, err = await parity(cfg, action, *p(post_id=post, **params), "--revision", "1", "--yes")
        assert code == 3 and "stale_revision" in err
    unchanged = await row(sessionmaker, PostDraft, uuid.UUID(post))
    assert (unchanged.html, unchanged.status, unchanged.revision) == ("<i>changed</i>", "draft", 2)
    code, _, _ = await parity(cfg, "posts.edit", *p(post_id=post, html="<script>bad</script>"), "--revision", "2", "--yes")
    assert code == 2

    code, out, err = await parity(cfg, "posts.approve", *p(post_id=post), "--revision", "2", "--yes")
    assert code == 0, err
    approved = frame(out)["data"]["data"]
    assert approved["status"] == "approved" and approved["sent_at"] is None
    assert approved["revision"] == 3 and "command_id" not in frame(out)
    code, _, err = await parity(cfg, "posts.reject", *p(post_id=post, reason="reviewed"), "--revision", "3", "--yes")
    assert code == 0, err
    rejected = (await panel(app_client, headers, f"/api/posts/{post}"))["data"]
    assert (rejected["status"], rejected["revision"], rejected["note"]) == ("rejected", 4, "reviewed")
    assert (await row(sessionmaker, PostDraft, uuid.UUID(post))).status == "rejected"
    code, _, _ = await parity(cfg, "posts.edit", *p(post_id=post, html="terminal"), "--revision", "4", "--yes")
    assert code == 3

    async with transaction(sessionmaker) as session:
        foreign = await posts.create(session, uuid.UUID(int=8402), html="foreign")
        foreign_id = foreign.id
    for target in (foreign_id, uuid.uuid4()):
        code, _, _ = await parity(cfg, "posts.get", *p(post_id=target))
        assert code == 2
        code, _, _ = await parity(cfg, "posts.approve", *p(post_id=target), "--revision", "1", "--yes")
        assert code == 2
    assert (await row(sessionmaker, PostDraft, foreign_id)).status == "draft"


async def test_notifications_cli_revision_replay_and_web_change(cfg, app_client, headers):
    code, out, err = await parity(cfg, "notifications.get")
    assert code == 0, err
    initial = frame(out)["data"]["data"]
    rev = initial["revision"]
    params = p(quiet_start_utc_minute="null", quiet_end_utc_minute="null", owner_utc_offset_minutes=-60, digest_enabled="false")
    for args in ([], ["--yes"], ["--revision", rev]):
        code, _, _ = await parity(cfg, "notifications.set", *params, *args)
        assert code == 2
    assert (await panel(app_client, headers, "/api/settings/notifications"))["data"] == initial
    cid = str(uuid.uuid4())
    argv = [*params, "--revision", rev, "--yes", "--command-id", cid]
    code, out, err = await parity(cfg, "notifications.set", *argv)
    assert code == 0, err
    assert frame(out)["command_id"] == cid
    changed = (await panel(app_client, headers, "/api/settings/notifications"))["data"]
    assert changed["revision"] == str(int(rev) + 1) and changed["digest_enabled"] is False
    assert changed["quiet_start_utc_minute"] is changed["quiet_end_utc_minute"] is None
    code, out, err = await parity(cfg, "notifications.set", *argv)
    assert code == 0 and frame(out)["data"]["replayed"] is True, err
    code, _, _ = await parity(cfg, "notifications.set", *params, "--revision", rev, "--yes")
    assert code == 3
    assert (await panel(app_client, headers, "/api/settings/notifications"))["data"] == changed

    from tests.integration.test_harness_workspace_activation_pg import envelope
    update = {"quiet_start_utc_minute": 60, "quiet_end_utc_minute": 120, "owner_utc_offset_minutes": 0, "digest_enabled": True}
    response = await app_client.patch("/api/settings/notifications", headers=headers, json=envelope(update, changed["revision"]))
    assert response.status_code == 200, response.text
    code, out, err = await parity(cfg, "notifications.get")
    assert code == 0, err
    seen = frame(out)["data"]["data"]
    assert seen["digest_enabled"] is True and seen["quiet_start_utc_minute"] == 60
    assert seen["revision"] == str(int(rev) + 2)
