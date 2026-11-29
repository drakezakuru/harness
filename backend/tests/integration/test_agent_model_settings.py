"""Настройки моделей агента: owner API, проверка алиасов, аудит и outbox."""

import os
import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator, FixedServiceAuthenticator
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.services.credentials import ingest_credential
from swarmdeck.services.source_models import set_source_model
from swarmdeck.services.sources import create_source, set_source_manual_enabled

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=732)


async def _add_enabled_model(session):
    master, hmac_key = os.urandom(32), os.urandom(32)
    while master == hmac_key:
        hmac_key = os.urandom(32)
    credential = await ingest_credential(
        session,
        provider="provider",
        kind="api_key",
        label="agent-model-test",
        secret="synthetic-" + os.urandom(24).hex(),
        master_keys=CryptoKeyRing({1: master}, 1),
        hmac_key=hmac_key,
        actor_id=str(OWNER),
        owner_authorized=True,
    )
    source = await create_source(
        session,
        credential_id=credential.credential_id,
        kind="provider",
        base_url="https://gateway.example/v1",
        endpoint_policy_id=uuid.uuid4(),
        protocol="openai_chat",
        model_aliases=["alpha"],
        capabilities=["llm.paid"],
        actor_id=str(OWNER),
        owner_authorized=True,
    )
    source = await set_source_manual_enabled(
        session, source.source_id, True, expected_revision=source.revision,
        actor_id=str(OWNER), owner_authorized=True,
    )
    await set_source_model(
        session,
        source.source_id,
        expected_revision=source.revision,
        alias="alpha",
        upstream_model="test/model",
        max_output_cap=4096,
        default_max_output=2048,
        actor_id=str(OWNER),
        owner_authorized=True,
    )


def _matrix(alias: str | None = None, *, any_for: tuple[str, bool] | None = None):
    """Полная матрица всех ролей × 2 важности; `any_for=(role, important)` делает ячейку any-model."""
    from swarmdeck.services.agent_model_settings import ROLES
    rows = []
    for role in ROLES:
        for important in (False, True):
            row = {
                "role": role, "important": important,
                "alias": alias if role == "researcher" and not important else None,
                "model_id": None, "bridge": None,
            }
            if any_for == (role, important):
                row.update(model_id="kimi-k3", bridge="http://127.0.0.1:12044")
            rows.append(row)
    return rows


def _command(models, revision):
    return {
        "schema_version": "0.2",
        "command_id": str(uuid.uuid4()),
        "expected_revision": revision,
        "payload": {"models": models},
    }


async def test_owner_can_set_enabled_alias_and_change_is_audited(sessionmaker):
    async with transaction(sessionmaker) as session:
        await _add_enabled_model(session)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        initial = await client.get("/api/settings/models")
        assert initial.status_code == 200
        from swarmdeck.services.agent_model_settings import ROLES as _ROLES
        assert initial.json()["revision"] == "1" and len(initial.json()["models"]) == len(_ROLES) * 2
        designer = next(m for m in initial.json()["models"] if m["role"] == "designer" and not m["important"])
        assert designer["mode"] == "default" and designer["default_alias"] == "kimi-k3"
        sources = await client.get("/api/sources")
        assert sources.status_code == 200
        assert sources.json()["data"]["items"][0]["enabled_model_aliases"] == ["alpha"]
        aliases = await client.get("/api/settings/model-aliases")
        assert aliases.status_code == 200
        alias = aliases.json()["data"]["items"][0]
        assert alias["alias"] == "alpha"
        assert alias["sources"][0]["upstream_model"] == "test/model"
        assert alias["sources"][0]["candidate_order"] is None
        changed = await client.patch("/api/settings/models", json=_command(_matrix("alpha"), "1"))
        assert changed.status_code == 200
        assert changed.json()["result"]["revision"] == "2"
        assert changed.json()["result"]["models"][0]["alias"] == "alpha"
        stale = await client.patch("/api/settings/models", json=_command(_matrix(), "1"))
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
        invalid = await client.patch("/api/settings/models", json=_command(_matrix("missing"), "2"))
        assert invalid.status_code == 422

    async with sessionmaker() as session:
        audit = (await session.execute(text("""
SELECT actor_id, action, before_state, after_state, revision
FROM audit_log WHERE entity_id = :entity_id
"""), {"entity_id": uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/agent-model-settings")})).one()
        assert audit.actor_id == OWNER
        assert audit.action == "agent_models.changed" and audit.revision == 2
        assert audit.before_state == {"overrides": {}}
        assert audit.after_state["overrides"]["researcher"]["normal"] == {"alias": "alpha"}
        assert await session.scalar(text("""
SELECT count(*) FROM outbox_events
WHERE type = 'system.changed' AND entity_id = :entity_id AND entity_revision = 2
"""), {"entity_id": uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/agent-model-settings")}) == 1


async def test_owner_can_set_any_model_with_loopback_bridge(sessionmaker):
    """Any-model: произвольный id модели + loopback-мост сохраняются и читаются; alias-режим не ломается."""
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        initial = await client.get("/api/settings/models")
        revision = initial.json()["revision"]
        changed = await client.patch(
            "/api/settings/models", json=_command(_matrix(any_for=("designer", False)), revision)
        )
        assert changed.status_code == 200
        result = changed.json()["result"]
        entry = next(m for m in result["models"] if m["role"] == "designer" and not m["important"])
        assert entry["mode"] == "any" and entry["alias"] is None
        assert entry["model_id"] == "kimi-k3" and entry["bridge"] == "http://127.0.0.1:12044"
        again = await client.get("/api/settings/models")
        entry = next(m for m in again.json()["models"] if m["role"] == "designer" and not m["important"])
        assert entry["mode"] == "any" and entry["model_id"] == "kimi-k3"
        untouched = next(m for m in again.json()["models"] if m["role"] == "coder" and not m["important"])
        assert untouched["mode"] == "default"

    async with sessionmaker() as session:
        raw = (await session.execute(text(
            "SELECT overrides FROM agent_model_settings WHERE singleton_id = 1"
        ))).one()
        assert raw.overrides["designer"]["normal"] == {
            "model_id": "kimi-k3", "bridge": "http://127.0.0.1:12044",
        }


async def test_any_model_rejects_non_loopback_bridge_and_partial_any(sessionmaker):
    """Мост вне loopback-диапазона, any без модели/моста и смесь с алиасом отклоняются как validation_error."""
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        revision = (await client.get("/api/settings/models")).json()["revision"]
        bad_patches = [
            {"model_id": "m", "bridge": "http://example.com:12044"},
            {"model_id": "m", "bridge": "http://127.0.0.1:12100"},
            {"model_id": "m", "bridge": "https://127.0.0.1:12044"},
            {"model_id": "", "bridge": "http://127.0.0.1:12044"},
            {"model_id": "m"},
            {"bridge": "http://127.0.0.1:12044"},
            {"alias": "alpha", "model_id": "m", "bridge": "http://127.0.0.1:12044"},
        ]
        for patch in bad_patches:
            rows = _matrix()
            for row in rows:
                if row["role"] == "coder" and not row["important"]:
                    row.update(patch)
            response = await client.patch("/api/settings/models", json=_command(rows, revision))
            assert response.status_code == 422, patch
            assert response.json()["error"]["code"] == "validation_error"


async def test_model_bridge_check_reports_probe_result(sessionmaker, monkeypatch):
    """Кнопка «проверить»: роут отдаёт честный итог пробы моста (httpx подменён, сети нет)."""
    from swarmdeck.services import agent_model_settings

    async def fake_check(bridge, model_id=None, *, client=None):
        return agent_model_settings.BridgeCheck(bridge, True, "ok", 200, 2, model_id == "kimi-k3")

    monkeypatch.setattr(agent_model_settings, "check_bridge", fake_check)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        ok = await client.post(
            "/api/settings/models/check", json={"bridge": "http://127.0.0.1:12044", "model_id": "kimi-k3"}
        )
        assert ok.status_code == 200
        body = ok.json()["data"]
        assert body["ok"] is True and body["status"] == "ok"
        assert body["models_count"] == 2 and body["model_found"] is True
        missing = await client.post(
            "/api/settings/models/check", json={"bridge": "http://127.0.0.1:12044", "model_id": "qwen3"}
        )
        assert missing.json()["data"]["model_found"] is False


async def test_model_bridge_check_validates_loopback_before_probing(sessionmaker):
    """Невалидный адрес отклоняется до сети; проба не-owner'у закрыта."""
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        for bridge in ("http://example.com:12044", "http://127.0.0.1:12100", "https://127.0.0.1:12044", ""):
            response = await client.post("/api/settings/models/check", json={"bridge": bridge})
            assert response.status_code == 422, bridge
    non_owner = create_app(sessionmaker, FixedServiceAuthenticator("test"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=non_owner), base_url="http://t") as client:
        assert (await client.post(
            "/api/settings/models/check", json={"bridge": "http://127.0.0.1:12044"}
        )).status_code == 403


async def test_model_settings_owner_gate(sessionmaker):
    non_owner = create_app(sessionmaker, FixedServiceAuthenticator("test"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=non_owner), base_url="http://t") as client:
        assert (await client.get("/api/settings/models")).status_code == 403
        assert (await client.get("/api/settings/model-aliases")).status_code == 403


# ---- режим «мышления» -----------------------------------------------------------------------

from swarmdeck.services.agent_model_settings import DEFAULT_REASONING_EFFORT  # noqa: E402


def _with_reasoning(rows, effort):
    """Матрица с режимом «мышления» в обеих строках каждой роли."""
    return [{**row, "reasoning_effort": effort} for row in rows]


async def test_reasoning_effort_defaults_to_high_and_is_returned(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        initial = await client.get("/api/settings/models")
        assert initial.status_code == 200
        models = initial.json()["models"]
        assert DEFAULT_REASONING_EFFORT == "high"
        assert {m["reasoning_effort"] for m in models} == {"high"}


async def test_owner_can_set_reasoning_effort_and_it_survives_reload(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        revision = (await client.get("/api/settings/models")).json()["revision"]
        changed = await client.patch(
            "/api/settings/models", json=_command(_with_reasoning(_matrix(), "max"), revision)
        )
        assert changed.status_code == 200
        result = changed.json()["result"]
        assert {m["reasoning_effort"] for m in result["models"]} == {"max"}
        reloaded = (await client.get("/api/settings/models")).json()
        assert {m["reasoning_effort"] for m in reloaded["models"]} == {"max"}
        # Режим — свойство роли: в обеих строках роли одно значение.
        coder = {m["important"]: m["reasoning_effort"] for m in reloaded["models"] if m["role"] == "coder"}
        assert coder == {False: "max", True: "max"}

    async with sessionmaker() as session:
        overrides = await session.scalar(text(
            "SELECT overrides FROM agent_model_settings WHERE singleton_id = 1"
        ))
    assert overrides["coder"]["reasoning"] == "max"


async def test_invalid_reasoning_effort_is_rejected(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        revision = (await client.get("/api/settings/models")).json()["revision"]
        rejected = await client.patch(
            "/api/settings/models", json=_command(_with_reasoning(_matrix(), "ultra"), revision)
        )
        assert rejected.status_code == 422


async def test_default_reasoning_is_not_written_to_overrides(sessionmaker):
    """Дефолт в БД не дублируется: иначе смена дефолта не доехала бы до сохранённых ролей."""
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        revision = (await client.get("/api/settings/models")).json()["revision"]
        changed = await client.patch(
            "/api/settings/models", json=_command(_with_reasoning(_matrix(), "high"), revision)
        )
        assert changed.status_code == 200

    async with sessionmaker() as session:
        overrides = await session.scalar(text(
            "SELECT overrides FROM agent_model_settings WHERE singleton_id = 1"
        ))
    # Матрица всегда пишет пустые записи ролей — это прежнее поведение. Проверяем именно
    # отсутствие ключа режима: дефолт в БД не дублируется.
    assert all("reasoning" not in values for values in overrides.values())
