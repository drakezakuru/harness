"""Чек-лист первого запуска: граничные счётчики, готовность сети, подставная сессия без БД."""

import dataclasses
from types import SimpleNamespace

import pytest

from swarmdeck.core.models.core import SystemControl
from swarmdeck.services import readiness
from swarmdeck.services.setup_status import SetupItem, _count, get_setup

KEYS = ["ready", "key", "model", "live", "search", "official", "profile"]
COUNTED = ["key", "model", "live", "official", "profile"]


def _bucket(sql: str) -> str:
    """Пункт чек-листа по тексту запроса; join с моделями проверяется первым."""
    if "source_models" in sql:
        return "model"
    if "credentials" in sql:
        return "key"
    if "official_domains" in sql:
        return "official"
    if "search_profiles" in sql:
        return "profile"
    return "live"  # остаётся один запрос по sources — «связь проверена»


class FakeSession:
    """Минимальный AsyncSession: scalar отвечает по содержимому запроса, get — подстановка."""

    def __init__(self, counts=None, control=None):
        self.counts = {name: 0 for name in COUNTED} | dict(counts or {})
        self.control = control
        self.queries: list[str] = []
        self.get_calls: list[tuple] = []

    async def scalar(self, query):
        sql = str(query)
        self.queries.append(sql)
        return self.counts[_bucket(sql)]

    async def get(self, model, ident):
        self.get_calls.append((model, ident))
        return self.control


class EvaluateSpy:
    """Подмена readiness.evaluate: фиксированная валидность, записанные вызовы."""

    def __init__(self, valid=True):
        self.valid = valid
        self.calls = []

    async def __call__(self, session, **kwargs):
        self.calls.append(session)
        return SimpleNamespace(valid=self.valid)


def _spy(monkeypatch, valid=True):
    spy = EvaluateSpy(valid)
    monkeypatch.setattr(readiness, "evaluate", spy)
    return spy


def _by_key(items):
    return {item.key: item for item in items}


async def test_empty_installation_has_everything_undone(monkeypatch):
    spy = _spy(monkeypatch)
    items = await get_setup(FakeSession(control=None), search_configured=False)
    assert [item.key for item in items] == KEYS  # порядок пунктов — часть контракта панели
    assert all(type(item.done) is bool and not item.done for item in items)
    assert spy.calls == []  # без строки system_control сеть не опрашивается


async def test_fully_configured_installation_is_done(monkeypatch):
    session = FakeSession(
        counts={"key": 2, "model": 1, "live": 3, "official": 4, "profile": 1},
        control=SystemControl(dispatch_ready=True),
    )
    spy = _spy(monkeypatch, valid=True)
    items = await get_setup(session, search_configured=True)
    assert all(item.done for item in items)
    assert spy.calls == [session]  # evaluate вызван ровно один раз и с той же сессией


async def test_missing_control_row_is_not_ready_even_when_all_else_done(monkeypatch):
    spy = _spy(monkeypatch, valid=True)
    session = FakeSession(counts={name: 5 for name in COUNTED}, control=None)
    items = await get_setup(session, search_configured=True)
    done = {item.key: item.done for item in items}
    expected = {key: True for key in KEYS} | {"ready": False}
    assert done == expected
    assert spy.calls == []


@pytest.mark.parametrize("dispatch_ready, valid, expected", [
    (True, True, True),
    (True, False, False),
    (False, True, False),
    (False, False, False),
])
async def test_ready_needs_both_dispatch_flag_and_valid_readiness(
    monkeypatch, dispatch_ready, valid, expected
):
    spy = _spy(monkeypatch, valid=valid)
    session = FakeSession(control=SystemControl(dispatch_ready=dispatch_ready))
    items = await get_setup(session, search_configured=False)
    assert _by_key(items)["ready"].done is expected
    # без флага dispatch готовность сети даже не запрашивается
    assert bool(spy.calls) is dispatch_ready


async def test_readiness_failure_propagates_instead_of_becoming_not_ready(monkeypatch):
    async def boom(_session):
        raise RuntimeError("readiness unavailable")

    monkeypatch.setattr(readiness, "evaluate", boom)
    session = FakeSession(control=SystemControl(dispatch_ready=True))
    with pytest.raises(RuntimeError, match="readiness unavailable"):
        await get_setup(session, search_configured=False)


@pytest.mark.parametrize("bucket", COUNTED)
@pytest.mark.parametrize("value, expected", [(0, False), (1, True), (7, True)])
async def test_counted_items_flip_exactly_at_one(monkeypatch, bucket, value, expected):
    _spy(monkeypatch)
    items = await get_setup(FakeSession(counts={bucket: value}), search_configured=False)
    by_key = _by_key(items)
    assert by_key[bucket].done is expected
    others = [by_key[name].done for name in COUNTED if name != bucket]
    assert others == [False] * (len(COUNTED) - 1)  # соседние пункты не задеваются


@pytest.mark.parametrize("bucket", COUNTED)
async def test_none_from_scalar_counts_as_zero(monkeypatch, bucket):
    _spy(monkeypatch)
    items = await get_setup(FakeSession(counts={bucket: None}), search_configured=False)
    assert _by_key(items)[bucket].done is False


@pytest.mark.parametrize("value, expected", [(None, 0), (0, 0), (5, 5)])
async def test_count_normalizes_scalar(value, expected):
    class _ScalarSession:
        async def scalar(self, _query):
            return value

    assert await _count(_ScalarSession(), object()) == expected


@pytest.mark.parametrize("configured, expected", [(True, True), (False, False)])
async def test_search_item_mirrors_only_the_flag(monkeypatch, configured, expected):
    _spy(monkeypatch)
    session = FakeSession(counts={name: 9 for name in COUNTED})
    items = await get_setup(session, search_configured=configured)
    assert _by_key(items)["search"].done is expected


async def test_five_count_queries_keep_filters_and_order(monkeypatch):
    session = FakeSession(control=SystemControl(dispatch_ready=False))
    _spy(monkeypatch)
    await get_setup(session, search_configured=False)
    assert [_bucket(sql) for sql in session.queries] == COUNTED
    key_sql, model_sql, live_sql, official_sql, profile_sql = session.queries
    assert "credentials" in key_sql and "manual_enabled" in key_sql
    assert "distinct" in model_sql and "JOIN source_models" in model_sql
    assert "manual_enabled" in model_sql and "source_models.enabled" in model_sql
    assert "manual_enabled" in live_sql and "health" in live_sql
    assert "WHERE" not in official_sql  # домены считаются все, без фильтра
    assert "search_profiles.enabled" in profile_sql
    assert session.get_calls == [(SystemControl, 1)]  # singleton system_control


async def test_result_is_a_list_of_unique_setup_items(monkeypatch):
    _spy(monkeypatch)
    items = await get_setup(FakeSession(), search_configured=False)
    assert isinstance(items, list) and len(items) == len(KEYS)
    assert all(isinstance(item, SetupItem) for item in items)
    assert len({item.key for item in items}) == len(items)


async def test_each_item_points_the_owner_to_a_panel_section(monkeypatch):
    _spy(monkeypatch)
    items = await get_setup(FakeSession(), search_configured=False)
    assert {item.key: item.where for item in items} == {
        "ready": "", "key": "/keys", "model": "/keys", "live": "/keys",
        "search": "", "official": "/profiles", "profile": "/profiles",
    }
    assert all(item.title.strip() and item.hint.strip() for item in items)


async def test_search_configured_is_keyword_only():
    with pytest.raises(TypeError):
        await get_setup(FakeSession(), True)


def test_setup_item_is_frozen_and_has_the_api_field_order():
    item = SetupItem("k", "t", True, "h", "/keys")
    with pytest.raises(dataclasses.FrozenInstanceError):
        item.done = False
    # роут /api/setup собирает ответ как Item(**vars(item)) — порядок полей важен
    assert tuple(vars(item)) == ("key", "title", "done", "hint", "where")
