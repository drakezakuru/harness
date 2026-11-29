"""Реестр Telegram: кто чей родитель, какие учётные данные допустимы, правка настроек и чужие записи."""

import uuid

import pytest
from sqlalchemy import select
from test_telegram_integration import OWNER, fixture_route

from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.core.models.source_items import SourceCursorRow
from swarmdeck.services import telegram as svc
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
STRANGER = uuid.UUID(int=999)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def register(sessionmaker, owner=OWNER, **fields):
    async with transaction(sessionmaker) as session:
        return await svc.register(session, owner, dto.RegistryInput(**fields))


async def refused(sessionmaker, expected=ErrorCode.validation_error, **fields):
    with pytest.raises(SwarmError) as info:
        await register(sessionmaker, **fields)
    assert info.value.code == expected
    return info.value


async def credential(sessionmaker, *, zone="owner", kind="api_key"):
    credential_id = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        session.add(CredentialRow(credential_id=credential_id, provider="telegram", zone=zone, kind=kind, label="синтетический", mask=""))
    return credential_id


async def test_hierarchy_topics_and_sources_need_the_right_parent(sessionmaker):
    bot, target = await fixture_route(sessionmaker)  # bot → entity
    account = await register(sessionmaker, kind="account", label="Читатель")
    await refused(sessionmaker, kind="topic", label="т", remote_id="1")  # без родителя
    await refused(sessionmaker, kind="source", label="с", remote_id="@c")
    await refused(sessionmaker, kind="topic", label="т", parent_id=bot.id, remote_id="1")  # тема — только в канале
    await refused(sessionmaker, kind="source", label="с", parent_id=target.id, remote_id="@c")  # источник — у бота/аккаунта, не у канала
    await refused(sessionmaker, kind="entity", label="к", parent_id=target.id, remote_id="-1")
    assert (await register(sessionmaker, kind="topic", label="т", parent_id=target.id, remote_id="7")).parent_id == target.id
    assert (await register(sessionmaker, kind="source", label="с", parent_id=account.id, remote_id="@c")).parent_id == account.id
    assert (await register(sessionmaker, kind="source", label="с2", parent_id=bot.id, remote_id="@d")).parent_id == bot.id
    assert (await register(sessionmaker, kind="entity", label="к2", parent_id=account.id, remote_id="-2")).kind == "entity"


@pytest.mark.parametrize("remote_id", [None, "", "abc", "-5", "1.5"])
async def test_a_topic_needs_a_decimal_remote_id(sessionmaker, remote_id):
    _, target = await fixture_route(sessionmaker)
    fields = {"kind": "topic", "label": "т", "parent_id": target.id}
    if remote_id is not None:
        fields["remote_id"] = remote_id
    await refused(sessionmaker, **fields)


async def test_a_parent_of_another_owner_is_not_found_not_forbidden(sessionmaker):
    _, target = await fixture_route(sessionmaker)
    with pytest.raises(SwarmError) as info:
        await register(sessionmaker, owner=STRANGER, kind="topic", label="т", parent_id=target.id, remote_id="1")
    assert info.value.code == ErrorCode.not_found


async def test_credentials_only_for_bots_and_accounts_and_only_owner_zone_api_keys_for_bots(sessionmaker):
    good, session_cred = await credential(sessionmaker), await credential(sessionmaker, kind="session")
    harvested = await credential(sessionmaker, zone="harvested")
    bot = await register(sessionmaker, kind="bot", label="Бот", credential_id=good)
    assert bot.credential_id == good
    await refused(sessionmaker, kind="bot", label="Бот2", credential_id=session_cred)  # у бота ключ API, не сессия
    await refused(sessionmaker, ErrorCode.not_found, kind="bot", label="Бот3", credential_id=harvested)  # чужая зона
    await refused(sessionmaker, ErrorCode.not_found, kind="bot", label="Бот4", credential_id=uuid.uuid4())
    assert (await register(sessionmaker, kind="account", label="Аккаунт", credential_id=session_cred)).credential_id == session_cred
    for kind in ("entity", "topic", "source"):  # у остальных видов учётных данных быть не может
        parent = bot.id
        await refused(sessionmaker, kind=kind, label="x", credential_id=good, parent_id=parent, remote_id="1")


async def test_registering_a_source_also_registers_its_collector_cursor(sessionmaker):
    account = await register(sessionmaker, kind="account", label="Читатель")
    source = await register(sessionmaker, kind="source", label="с", parent_id=account.id, remote_id="@c", settings={"mode": "watch"})
    async with transaction(sessionmaker) as session:
        cursor = await session.get(SourceCursorRow, str(source.id))
    assert cursor is not None and cursor.status == "active"


async def test_patching_settings_validates_them_toggles_enabled_and_bumps_the_revision(sessionmaker):
    account = await register(sessionmaker, kind="account", label="Читатель")
    source = await register(sessionmaker, kind="source", label="с", parent_id=account.id, remote_id="@c")
    async with transaction(sessionmaker) as session:
        changed = await svc.patch_registry(session, OWNER, source.id, source.revision, enabled=True, settings={"poll_seconds": 600})
    assert changed.enabled is True and changed.settings == {"poll_seconds": 600} and changed.revision == source.revision + 1
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as bad:
            await svc.patch_registry(session, OWNER, source.id, changed.revision, settings={"poll_seconds": 1})
        assert bad.value.code == ErrorCode.validation_error
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as stale:
            await svc.patch_registry(session, OWNER, source.id, source.revision, enabled=False)
        assert stale.value.code == ErrorCode.stale_revision and stale.value.current_revision == str(changed.revision)
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as foreign:
            await svc.patch_registry(session, STRANGER, source.id, changed.revision, enabled=False)
        assert foreign.value.code == ErrorCode.not_found
        row = (await session.scalars(select(type(source)).where(type(source).id == source.id))).one()
        assert row.enabled is True  # отказы ничего не изменили
