"""Синтетическая C13-сессия: scoped операции, replay, очистка ввода и двойное закрытие."""

from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import pytest
from sqlalchemy import func, select, text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.browser.renderer import RawObservation, RawPage
from swarmdeck.core.db import transaction
from swarmdeck.core.models.artifacts import ArtifactRow
from swarmdeck.core.models.browser import BrowserOperationRow, BrowserSessionRow
from swarmdeck.core.models.resources import ResourceLeaseRow
from swarmdeck.services import resources, stop
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.browser import BrowserService
from swarmdeck.testing.browser import FakeRenderer
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c15_system import AckState, StopReason

pytestmark = pytest.mark.pg
PRODUCER = uuid.UUID(int=913)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Resolver:
    async def resolve(self, host: str) -> list[str]:
        return ["93.184.216.34"]


class CanaryRenderer(FakeRenderer):
    async def open_context(self, *, mode: str) -> str:
        self.calls.append("open_context")
        handle = "CDP-canary-targetId-/host/path-proxy-canary"
        self.handles[handle] = mode
        return handle


def envelope(payload: dict, *, command_id: uuid.UUID | None = None, revision: str | None = None) -> dict:
    return {
        "schema_version": "0.2",
        "command_id": str(command_id or uuid.uuid4()),
        "expected_revision": revision,
        "payload": payload,
    }


@pytest.fixture
def browser_client(sessionmaker, tmp_path):
    renderer = CanaryRenderer()
    service = BrowserService(
        sessionmaker,
        renderer=renderer,
        resolver=Resolver(),
        storage=ArtifactStorage(tmp_path / "browser-blobs"),
        producer_id=PRODUCER,
    )
    def build(owner_id: uuid.UUID | None = None):
        app = create_app(sessionmaker, FixedOwnerAuthenticator(owner_id or uuid.uuid4()), browser=service)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"), renderer, service

    return build


async def test_browser_session_replay_scrubs_input_and_releases_resource_once(
    sessionmaker, browser_client, _recorded, caplog
):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, renderer, _ = browser_client()
    canary = "synth-browser-secret-7e29"
    async with client:
        open_command = uuid.uuid4()
        open_request = envelope(
            {"mode": "interact", "purpose": "synthetic test"}, command_id=open_command
        )
        opened = await client.post(
            "/browser/sessions",
            json=open_request,
            headers=headers,
        )
        assert opened.status_code == 200
        lease = opened.json()["result"]
        assert "CDP-canary" not in opened.text and "targetId" not in opened.text and "/host/path" not in opened.text
        reopened = await client.post("/browser/sessions", json=open_request, headers=headers)
        assert reopened.status_code == 200 and reopened.json()["result"] == lease
        assert renderer.calls.count("open_context") == 1
        conflict = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "interact", "purpose": "different request"}, command_id=open_command),
            headers=headers,
        )
        assert conflict.status_code == 409

        renderer.next_observation = RawObservation(
            final_url="https://example.com/synthetic",
            text="synthetic page",
            page_handle="opaque-main-page",
            new_pages=(RawPage("CDP-popup-targetId-canary", "https://example.com/popup"),),
        )
        navigation_command = uuid.uuid4()
        navigation = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "navigate", "args": {"url": "https://example.com/synthetic"}}, command_id=navigation_command, revision=lease["revision"]),
            headers=headers,
        )
        assert navigation.status_code == 200
        page = navigation.json()["result"]
        assert page["page_ref"]
        assert len(page["link_refs"]) == 1
        popup_ref = page["link_refs"][0]
        assert "CDP-popup" not in navigation.text and "targetId" not in navigation.text

        renderer.next_observation = RawObservation(final_url="https://example.com/synthetic", text=canary)
        type_command = uuid.uuid4()
        typed = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope(
                {"kind": "type", "page_ref": page["page_ref"], "args": {"locator": {"kind": "css", "value": "#search"}, "text": canary}},
                command_id=type_command,
                revision=page["revision"],
            ),
            headers=headers,
        )
        assert typed.status_code == 200
        assert canary not in typed.text
        assert "[redacted]" in typed.text
        call_count = renderer.calls.count("type_text")
        replay = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope(
                {"kind": "type", "page_ref": page["page_ref"], "args": {"locator": {"kind": "css", "value": "#search"}, "text": canary}},
                command_id=type_command,
                revision=page["revision"],
            ),
            headers=headers,
        )
        assert replay.status_code == 200 and canary not in replay.text
        assert renderer.calls.count("type_text") == call_count
        extracted = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope(
                {"kind": "extract", "page_ref": page["page_ref"], "args": {"max_chars": 20_000}},
                revision=typed.json()["result"]["revision"],
            ),
            headers=headers,
        )
        assert extracted.status_code == 200 and canary not in extracted.text
        popup_extract = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope(
                {"kind": "extract", "page_ref": popup_ref, "args": {"max_chars": 20_000}},
                revision=extracted.json()["result"]["revision"],
            ),
            headers=headers,
        )
        assert popup_extract.status_code == 200
        assert popup_extract.json()["result"]["page_ref"] == popup_ref
        assert canary not in popup_extract.text
        assert all(canary not in json.dumps(event.payload) for event in _recorded)
        assert canary not in caplog.text

        close_command = uuid.uuid4()
        close_request = envelope({"kind": "close", "args": {}}, command_id=close_command, revision=popup_extract.json()["result"]["revision"])
        closed = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=close_request,
            headers=headers,
        )
        assert closed.status_code == 200
        closed_twice = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=close_request,
            headers=headers,
        )
        assert closed_twice.status_code == 200

    async with transaction(sessionmaker) as session:
        row = await session.get(BrowserSessionRow, uuid.UUID(lease["session_id"]))
        assert row is not None and row.state == "closed"
        result = await session.scalar(select(BrowserOperationRow.result).where(BrowserOperationRow.kind == "type"))
        assert result is not None and canary not in str(result)
        resource = await session.get(ResourceLeaseRow, row.resource_lease_id)
        assert resource is not None and resource.state == "released"


async def test_foreign_and_missing_session_ids_have_the_same_forbidden_response(sessionmaker, browser_client):
    owner_run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    stranger_run = await start_run(
        sessionmaker,
        holder_id=owner_run.holder_id,
        prepare_dispatch=False,
        capabilities=("browser.read", "browser.act"),
    )
    client, renderer, _ = browser_client()
    headers = {"Authorization": f"Bearer {owner_run.run_token}"}
    stranger = {"Authorization": f"Bearer {stranger_run.run_token}"}
    async with client:
        opened = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "interact", "purpose": "scope check"}),
            headers=headers,
        )
        session_id = opened.json()["result"]["session_id"]
        foreign_open = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "interact", "purpose": "foreign page"}),
            headers=stranger,
        )
        foreign_lease = foreign_open.json()["result"]
        foreign_page = await client.post(
            f"/browser/sessions/{foreign_lease['session_id']}/operations",
            json=envelope({"kind": "navigate", "args": {"url": "https://example.com/"}}, revision=foreign_lease["revision"]),
            headers=stranger,
        )
        assert foreign_page.status_code == 200
        page_ref = foreign_page.json()["result"]["page_ref"]
        foreign = await client.get(f"/browser/sessions/{session_id}", headers=stranger)
        missing = await client.get(f"/browser/sessions/{uuid.uuid4()}", headers=stranger)
        assert foreign.status_code == missing.status_code == 403
        foreign_body, missing_body = foreign.json()["error"].copy(), missing.json()["error"].copy()
        foreign_body.pop("correlation_id", None)
        missing_body.pop("correlation_id", None)
        assert foreign_body == missing_body
        foreign_close = await client.post(
            f"/browser/sessions/{session_id}/operations",
            json=envelope({"kind": "close", "args": {}}, revision=opened.json()["result"]["revision"]),
            headers=stranger,
        )
        foreign_download = await client.post(
            f"/browser/sessions/{session_id}/operations",
            json=envelope(
                {"kind": "download", "args": {"locator": {"kind": "css", "value": "a"}}},
                revision=opened.json()["result"]["revision"],
            ),
            headers=stranger,
        )
        assert foreign_close.status_code == foreign_download.status_code == 403
        cross_page = await client.post(
            f"/browser/sessions/{session_id}/operations",
            json=envelope(
                {"kind": "navigate", "page_ref": page_ref, "args": {"url": "https://example.com/"}},
                revision=opened.json()["result"]["revision"],
            ),
            headers=headers,
        )
        assert cross_page.status_code == 403
        own_status = await client.get(f"/browser/sessions/{session_id}", headers=headers)
        assert own_status.json()["result"]["state"] == "active_agent"


async def test_unknown_click_is_not_retried_and_sensitive_forms_are_allowed(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act", "claim"))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, renderer, _ = browser_client()
    async with client:
        opened = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "interact", "purpose": "synthetic action"}),
            headers=headers,
        )
        lease = opened.json()["result"]
        nav = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "navigate", "args": {"url": "https://example.com/"}}, revision=lease["revision"]),
            headers=headers,
        )
        page = nav.json()["result"]
        click_payload = {"kind": "click", "page_ref": page["page_ref"], "args": {"locator": {"kind": "css", "value": "button"}}}

        # канон 2026-10-15: формы регистрации/входа/оплаты — штатная работа, согласие владельца не требуется
        renderer.form_kind = "registration"
        allowed = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope(click_payload, revision=page["revision"]),
            headers=headers,
        )
        assert allowed.status_code == 200
        assert renderer.calls.count("click") == 1
        page = allowed.json()["result"]

        renderer.form_kind = "content"
        renderer.raise_after = "click"
        command_id = uuid.uuid4()
        attempted = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope(click_payload, command_id=command_id, revision=page["revision"]),
            headers=headers,
        )
        assert attempted.status_code == 409 and attempted.json()["error"]["code"] == "operation_unknown"
        repeat = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope(click_payload, command_id=command_id, revision=page["revision"]),
            headers=headers,
        )
        assert repeat.status_code == 409 and repeat.json()["error"]["code"] == "operation_unknown"
        assert renderer.calls.count("click") == 2


async def test_file_and_private_redirect_targets_are_denied(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read",))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, renderer, _ = browser_client()
    async with client:
        opened = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "observe", "purpose": "URL policy"}),
            headers=headers,
        )
        lease = opened.json()["result"]
        blocked = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "navigate", "args": {"url": "file:///etc/passwd"}}, revision=lease["revision"]),
            headers=headers,
        )
        assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "forbidden"
        blocked_ip = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "navigate", "args": {"url": "http://127.0.0.1/"}}, revision=lease["revision"]),
            headers=headers,
        )
        assert blocked_ip.status_code == 403 and blocked_ip.json()["error"]["code"] == "forbidden"
        assert renderer.calls.count("navigate") == 0


async def test_private_redirect_is_rejected_before_renderer_follows_it(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read",))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, renderer, _ = browser_client()
    renderer.next_observation = RawObservation(redirects=("http://127.0.0.1/private",))
    async with client:
        opened = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "observe", "purpose": "redirect policy"}),
            headers=headers,
        )
        lease = opened.json()["result"]
        response = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "navigate", "args": {"url": "https://example.com/"}}, revision=lease["revision"]),
            headers=headers,
        )
        assert response.status_code == 403 and response.json()["error"]["code"] == "forbidden"


async def test_parallel_operations_compare_and_swap_the_session_revision(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read",))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, renderer, _ = browser_client()
    async with client:
        opened = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "observe", "purpose": "CAS"}),
            headers=headers,
        )
        lease = opened.json()["result"]

        async def navigate(url: str) -> httpx.Response:
            return await client.post(
                f"/browser/sessions/{lease['session_id']}/operations",
                json=envelope({"kind": "navigate", "args": {"url": url}}, revision=lease["revision"]),
                headers=headers,
            )

        first, second = await asyncio.gather(
            navigate("https://example.com/first"), navigate("https://example.com/second")
        )
        assert sorted((first.status_code, second.status_code)) == [200, 409]
        loser = first if first.status_code == 409 else second
        assert loser.json()["error"]["code"] == "stale_revision"
        assert renderer.calls.count("navigate") == 1


async def test_resource_wait_does_not_create_a_session_or_start_renderer(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read",))
    async with transaction(sessionmaker) as session:
        await resources.record_metrics(
            session,
            ram_free_bytes=None,
            cpu_free_millicores=4000,
            pids_free=4096,
            disk_free_bytes=40 * 1024**3,
            inodes_free=1_000_000,
        )
    client, renderer, _ = browser_client()
    async with client:
        response = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "observe", "purpose": "resource gate"}),
            headers={"Authorization": f"Bearer {run.run_token}"},
        )
        assert response.status_code == 423 and response.json()["error"]["code"] == "resource_wait"
    assert renderer.calls == []
    async with transaction(sessionmaker) as session:
        count = await session.scalar(select(func.count()).select_from(BrowserSessionRow))
        assert count == 0


async def test_c0_requires_command_and_revision_and_rejects_client_identity(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read",))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, renderer, _ = browser_client()
    async with client:
        missing_command = await client.post(
            "/browser/sessions",
            json={"schema_version": "0.2", "expected_revision": None, "payload": {"mode": "observe", "purpose": "missing id"}},
            headers=headers,
        )
        assert missing_command.status_code == 422
        assert missing_command.json()["error"]["code"] == "validation_error"

        client_identity = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "observe", "purpose": "forged", "task_id": run.task_id}),
            headers=headers,
        )
        assert client_identity.status_code == 422
        assert client_identity.json()["error"]["code"] == "validation_error"

        opened = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "observe", "purpose": "required revision"}),
            headers=headers,
        )
        lease = opened.json()["result"]
        missing_revision = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "extract", "args": {}}, revision=None),
            headers=headers,
        )
        assert missing_revision.status_code == 422
        assert missing_revision.json()["error"]["code"] == "validation_error"
        assert renderer.calls.count("open_context") == 1


async def test_screenshot_is_returned_only_as_an_artifact_reference(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read",))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, renderer, _ = browser_client()
    renderer.next_observation = RawObservation(artifact=b"synthetic image bytes", mime_type="image/png")
    async with client:
        opened = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "observe", "purpose": "screenshot"}),
            headers=headers,
        )
        lease = opened.json()["result"]
        result = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "screenshot", "args": {}}, revision=lease["revision"]),
            headers=headers,
        )
        assert result.status_code == 200
        observation = result.json()["result"]
        assert len(observation["artifact_refs"]) == 1
        assert "synthetic image bytes" not in result.text
    async with transaction(sessionmaker) as session:
        artifact = await session.get(ArtifactRow, uuid.UUID(observation["artifact_refs"][0]))
        assert artifact is not None and artifact.owner_id == run.owner_id


async def test_owner_handoff_stop_barrier_and_close_remain_available(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, _, service = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        opened = await client.post(
            "/browser/sessions",
            json=envelope({"mode": "interact", "purpose": "handoff"}),
            headers=headers,
        )
        lease = opened.json()["result"]
        handoff = await client.post(
            f"/api/browser/sessions/{lease['session_id']}/handoff",
            json=envelope({}, revision=lease["revision"]),
        )
        assert handoff.status_code == 200 and handoff.json()["result"]["state"] == "active_owner"
        service_observation = handoff.json()["result"]
        async with transaction(sessionmaker) as session:
            resource = await session.get(ResourceLeaseRow, uuid.UUID(lease["resource_lease_ref"]))
            assert resource is not None and resource.state == "active"
        blocked = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "navigate", "args": {"url": "https://example.com/"}}, revision=service_observation["revision"]),
            headers=headers,
        )
        assert blocked.status_code == 423 and blocked.json()["error"]["code"] == "system_paused"

        returned = await client.post(
            f"/api/browser/sessions/{lease['session_id']}/handoff/return",
            json=envelope({}, revision=service_observation["revision"]),
        )
        assert returned.status_code == 200
        assert returned.json()["result"]["session_id"] == lease["session_id"]

        await service.start()
        async with transaction(sessionmaker) as session:
            barrier, _ = await stop.request_stop(session, reason=StopReason.owner_stop)
        acknowledged = await service.tick_stop()
        assert acknowledged is not None
        ack = next(item for item in acknowledged.acks if item.participant == "browser_broker")
        assert ack.state is AckState.degraded and lease["session_id"] in ack.pending_refs

        active = await client.get(f"/browser/sessions/{lease['session_id']}", headers=headers)
        assert active.status_code == 200
        close_revision = active.json()["result"]["revision"]
        closed = await client.post(
            f"/browser/sessions/{lease['session_id']}/operations",
            json=envelope({"kind": "close", "args": {}}, revision=close_revision),
            headers=headers,
        )
        assert closed.status_code == 200
        acknowledged = await service.tick_stop()
        assert acknowledged is not None
        ack = next(item for item in acknowledged.acks if item.participant == "browser_broker")
        assert ack.state is AckState.stopped and ack.pending_refs == []



async def open_interactive(client, headers, purpose="review"):
    opened = await client.post("/browser/sessions", json=envelope({"mode": "interact", "purpose": purpose}), headers=headers)
    assert opened.status_code == 200, opened.text
    return opened.json()["result"]


async def test_handoff_is_refused_while_the_system_is_paused(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, _, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = await open_interactive(client, headers)
        async with transaction(sessionmaker) as session:
            await stop.request_stop(session, reason=StopReason.owner_stop)
        handoff = await client.post(f"/api/browser/sessions/{lease['session_id']}/handoff", json=envelope({}, revision=lease["revision"]))
        assert handoff.status_code == 423 and handoff.json()["error"]["code"] == "system_paused"


async def test_an_expired_session_is_not_resumed_by_the_owner(sessionmaker, owner_sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = await open_interactive(client, headers)
        handoff = (await client.post(f"/api/browser/sessions/{lease['session_id']}/handoff", json=envelope({}, revision=lease["revision"]))).json()["result"]
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("UPDATE browser_sessions SET expires_at = now() - interval '1 minute'"))
        before = renderer.calls.count("extract")
        returned = await client.post(f"/api/browser/sessions/{lease['session_id']}/handoff/return", json=envelope({}, revision=handoff["revision"]))
        assert returned.status_code == 409 and renderer.calls.count("extract") == before  # рендерер не вызывался


async def test_parallel_closes_call_the_renderer_once_and_a_retry_gets_the_saved_result(sessionmaker, browser_client):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = await open_interactive(client, headers)
        body = envelope({"kind": "close", "args": {}}, revision=lease["revision"])
        url = f"/browser/sessions/{lease['session_id']}/operations"
        results = await asyncio.gather(*(client.post(url, json=body, headers=headers) for _ in range(3)))
        assert renderer.calls.count("close_context") == 1
        codes = [r.status_code if r.status_code == 200 else r.json()["error"]["code"] for r in results]
        assert 200 in codes and set(codes) <= {200, "stale_revision"}, codes
        again = await client.post(url, json=body, headers=headers)  # тот же command_id после завершения — сохранённый результат
        assert again.status_code == 200 and renderer.calls.count("close_context") == 1


async def test_a_context_opened_but_never_activated_is_closed_again(sessionmaker, browser_client, monkeypatch):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, _ = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}

    async def broken_activate(*args, **kwargs):
        raise RuntimeError("lease истёк")

    monkeypatch.setattr(resources, "activate", broken_activate)
    async with client:
        with pytest.raises(RuntimeError):
            await client.post("/browser/sessions", json=envelope({"mode": "interact", "purpose": "x"}), headers=headers)
    assert renderer.calls.count("open_context") == 1 and renderer.calls.count("close_context") == 1
    assert renderer.handles == {}  # бесхозного контекста нет
