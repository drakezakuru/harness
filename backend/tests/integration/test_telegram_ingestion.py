"""Stable ingestion, edits and source pause using an injected read transport."""

import uuid

import pytest

from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.services import collectors
from swarmdeck.services import telegram as svc
from swarmdeck.services.telegram_ingestion import ReadBatch, ReadMessage, TelegramIngestion
from swarmdeck.wire import telegram as dto

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=88)


async def reader_source(sm):
    async with transaction(sm) as s:
        credential = CredentialRow(
            credential_id=uuid.uuid4(),
            provider="telegram",
            zone="owner",
            kind="session",
            label="Reader",
            mask="",
        )
        s.add(credential)
        await s.flush()
        account = await svc.register(
            s,
            OWNER,
            dto.RegistryInput(
                kind="account", label="Reader", credential_id=credential.credential_id, enabled=True
            ),
        )
        source = await svc.register(
            s,
            OWNER,
            dto.RegistryInput(
                kind="source",
                label="Источник",
                parent_id=account.id,
                remote_id="@example_source",
                enabled=True,
                settings={"mode": "competitor"},
            ),
        )
    return account, source


class ReadTransport:
    def __init__(self):
        self.batch = ReadBatch(
            [ReadMessage(1, "Проверенный текст", metrics={"views": 100, "reactions": 7})], "1"
        )
        self.error = None

    async def read(self, *args):
        if self.error:
            raise self.error
        return self.batch


async def test_ingestion_cursor_dedup_edit_and_metrics(sessionmaker):
    _, source = await reader_source(sessionmaker)
    transport = ReadTransport()
    ingestion = TelegramIngestion(sessionmaker, transport)
    first = await ingestion.collect(OWNER, source.id)
    assert first["new"] == 1 and first["cursor"] == "1"
    repeat = await ingestion.collect(OWNER, source.id)
    assert repeat["duplicates"] == 1
    transport.batch = ReadBatch(
        [ReadMessage(1, "Отредактированный текст", metrics={"views": 200, "reactions": 12})], "1"
    )
    changed = await ingestion.collect(OWNER, source.id)
    assert changed["changed"] == 1
    async with transaction(sessionmaker) as s:
        report = await svc.analytics(s, OWNER, source.id)
        assert report["posts"] == 1 and report["avg_views"] == 200
        assert report["total_reactions"] == 12


@pytest.mark.parametrize(
    "error,status",
    [
        (collectors.FloodWait(60), "flood_wait"),
        (collectors.SessionMissing(), "session_missing"),
        (collectors.SessionRevoked(), "session_revoked"),
    ],
)
async def test_source_failure_preserves_cursor(sessionmaker, error, status):
    _, source = await reader_source(sessionmaker)
    transport = ReadTransport()
    transport.error = error
    result = await TelegramIngestion(sessionmaker, transport).collect(OWNER, source.id)
    assert result["status"] == status
    async with transaction(sessionmaker) as s:
        assert (await collectors.check_source(s, str(source.id))).cursor is None
