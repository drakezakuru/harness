# SPDX-License-Identifier: AGPL-3.0-or-later
"""Волна 6: opt-in телеметрия — согласие, список полей, вырезание секретов, очередь, приёмник.

DDL ниже — тот же, что предложен сборщику в REPORT.md; миграция волны 6 в этой копии
ещё не накатана, поэтому тесты создают таблицы идемпотентно.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.roy_telemetry_receiver import create_receiver_app
from swarmdeck.services import roy_telemetry
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = [pytest.mark.pg]

DDL = """
CREATE TABLE IF NOT EXISTS roy_telemetry_settings (
    singleton_id smallint PRIMARY KEY,
    enabled boolean NOT NULL DEFAULT false,
    consent_version text,
    consented_at timestamptz,
    endpoint text,
    revision bigint NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS roy_telemetry_spool (
    id bigserial PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    kind text NOT NULL,
    payload jsonb NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz,
    last_error text
);
"""


async def _ready(engine) -> None:
    async with engine.begin() as conn:
        for statement in DDL.split(";"):
            if statement.strip():
                await conn.execute(text(statement))


def test_sanitize_keeps_allowlist_and_redacts_secrets():
    event = {
        "kind": "error",
        "error_type": "ValueError",
        "error_message": "boom api_key=abcdefghijklmnop123456",
        "stacktrace": "Traceback\nValueError: boom",
        "agent_name": "roy-p",
        "agent_role": "coder",
        "prompt": "секретная цель задачи",
        "code": "print('secret')",
        "unknown": "drop me",
        "duration_ms": 120.5,
        "at": "2026-10-19T12:00:00.000000Z",
    }
    clean = roy_telemetry.sanitize_event(event)
    assert clean["error_type"] == "ValueError" and clean["agent_name"] == "roy-p"
    assert clean["duration_ms"] == 120.5
    assert "prompt" not in clean and "code" not in clean and "unknown" not in clean
    assert "abcdefghijklmnop123456" not in clean["error_message"]
    assert "redacted" in clean["error_message"]


def test_sanitize_rejects_bad_kind_and_truncates_long_text():
    with pytest.raises(SwarmError):
        roy_telemetry.sanitize_event({"kind": "prompt", "error_message": "x"})
    clean = roy_telemetry.sanitize_event({"kind": "error", "stacktrace": "x" * 100_000})
    assert len(clean["stacktrace"]) == roy_telemetry.MAX_STACKTRACE


def test_consent_text_and_field_list_are_explicit():
    assert roy_telemetry.CONSENT_VERSION.endswith("-v1")
    assert "не отправляются" in roy_telemetry.CONSENT_TEXT
    names = {field["name"] for group in roy_telemetry.FIELD_GROUPS for field in group["fields"]}
    assert {"error_type", "stacktrace", "load1", "agent_name", "node_ip"} <= names
    assert "prompt" not in names and "code" not in names


def test_token_loader_reads_file_without_printing(tmp_path):
    path = tmp_path / "telemetry-token"
    path.write_text("secret-token\n", encoding="utf-8")
    assert roy_telemetry.load_token({"SWARMDECK_TELEMETRY_TOKEN_FILE": str(path)}) == "secret-token"
    assert roy_telemetry.load_token({"SWARMDECK_TELEMETRY_TOKEN_FILE": str(tmp_path / "missing")}) is None
    assert roy_telemetry.constant_time_token("abc", "abc") is True
    assert roy_telemetry.constant_time_token("abc", "abd") is False


async def test_consent_flow_and_default_off(owner_engine, owner_sessionmaker):
    await _ready(owner_engine)
    actor = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        settings = await roy_telemetry.get_settings(session)
        assert settings.enabled is False and settings.needs_consent is True
        with pytest.raises(SwarmError) as caught:
            await roy_telemetry.set_consent(
                session, enabled=True, consent_version="old", endpoint=None,
                expected_revision=0, actor_id=actor,
            )
        assert caught.value.code == ErrorCode.validation_error

    async with transaction(owner_sessionmaker) as session:
        settings = await roy_telemetry.set_consent(
            session, enabled=True, consent_version=roy_telemetry.CONSENT_VERSION,
            endpoint=None, expected_revision=0, actor_id=actor,
        )
    assert settings.enabled is True and settings.needs_consent is False

    async with transaction(owner_sessionmaker) as session:
        with pytest.raises(SwarmError) as caught:
            await roy_telemetry.set_consent(
                session, enabled=False, consent_version=roy_telemetry.CONSENT_VERSION,
                endpoint=None, expected_revision=0, actor_id=actor,
            )
        assert caught.value.code == ErrorCode.stale_revision
    async with transaction(owner_sessionmaker) as session:
        disabled = await roy_telemetry.set_consent(
            session, enabled=False, consent_version=roy_telemetry.CONSENT_VERSION,
            endpoint=None, expected_revision=settings.revision, actor_id=actor,
        )
    assert disabled.enabled is False and disabled.revision == settings.revision + 1


async def test_decline_is_remembered_as_consent_version(owner_engine, owner_sessionmaker):
    await _ready(owner_engine)
    async with transaction(owner_sessionmaker) as session:
        settings = await roy_telemetry.set_consent(
            session, enabled=False, consent_version=roy_telemetry.CONSENT_VERSION,
            endpoint=None, expected_revision=0, actor_id=uuid.uuid4(),
        )
    assert settings.enabled is False and settings.needs_consent is False


class _FakeClient:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls: list[dict] = []

    async def post(self, url, *, json, headers):  # noqa: A002 — совместимость с httpx
        self.calls.append({"url": url, "json": json, "headers": headers})
        return httpx.Response(self.status)

    async def aclose(self) -> None:
        return None


async def test_enqueue_respects_opt_in_and_drain_sends(owner_engine, owner_sessionmaker):
    await _ready(owner_engine)
    actor = uuid.uuid4()
    async with transaction(owner_sessionmaker) as session:
        assert await roy_telemetry.enqueue(session, {"kind": "error", "error_type": "X"}) is None

    async with transaction(owner_sessionmaker) as session:
        await roy_telemetry.set_consent(
            session, enabled=True, consent_version=roy_telemetry.CONSENT_VERSION,
            endpoint="http://receiver/v1/telemetry", expected_revision=0, actor_id=actor,
        )

    async with transaction(owner_sessionmaker) as session:
        spool_id = await roy_telemetry.enqueue(
            session, {"kind": "metric", "load1": 0.4, "agent_role": "coder"}
        )
    assert spool_id is not None

    fake = _FakeClient(200)
    async with transaction(owner_sessionmaker) as session:
        result = await roy_telemetry.drain(
            session, client=fake, endpoint="http://receiver/v1/telemetry",
            token="token", install_id="install-1",
        )
    assert result == {"sent": 1, "failed": 0, "status": 200}
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer token"
    assert fake.calls[0]["json"]["install_id"] == "install-1"
    assert fake.calls[0]["json"]["events"][0]["load1"] == 0.4

    async with owner_engine.begin() as conn:
        assert (await conn.execute(text("SELECT sent_at FROM roy_telemetry_spool"))).scalar_one() is not None


async def test_drain_failure_sets_backoff(owner_engine, owner_sessionmaker):
    await _ready(owner_engine)
    async with transaction(owner_sessionmaker) as session:
        await roy_telemetry.set_consent(
            session, enabled=True, consent_version=roy_telemetry.CONSENT_VERSION,
            endpoint="http://receiver/v1/telemetry", expected_revision=0, actor_id=uuid.uuid4(),
        )
    async with transaction(owner_sessionmaker) as session:
        await roy_telemetry.enqueue(session, {"kind": "error", "error_type": "X"})
    fake = _FakeClient(503)
    async with transaction(owner_sessionmaker) as session:
        result = await roy_telemetry.drain(
            session, client=fake, endpoint="http://receiver/v1/telemetry",
            token="token", install_id="install-1",
        )
    assert result["failed"] == 1
    async with owner_engine.begin() as conn:
        row = (await conn.execute(text("SELECT attempts, last_error, sent_at FROM roy_telemetry_spool"))).one()
    assert row.attempts == 1 and row.last_error == "http_503" and row.sent_at is None


async def test_receiver_rejects_without_token_and_writes_clean_jsonl(tmp_path):
    app = create_receiver_app(inbox=tmp_path, token="receiver-secret")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://receiver") as client:
        payload = {
            "schema_version": roy_telemetry.SCHEMA_VERSION,
            "install_id": "install-1",
            "events": [{"kind": "error", "error_message": "boom", "prompt": "hidden"}],
        }
        assert (await client.post("/v1/telemetry", json=payload)).status_code == 401
        response = await client.post(
            "/v1/telemetry", json=payload, headers={"Authorization": "Bearer receiver-secret"}
        )
    assert response.status_code == 200 and response.json()["accepted"] == 1
    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    record = json.loads(files[0].read_text(encoding="utf-8").splitlines()[0])
    assert record["install_id"] == "install-1" and record["event"]["error_message"] == "boom"
    assert "prompt" not in record["event"]