from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from swarmdeck.services.agent_model_settings import (
    DEFAULT_REASONING_EFFORT,
    REASONING_EFFORTS,
    ROLES,
    AgentModelResolver,
    BridgeCheck,
    check_bridge,
    env_default_models,
    validate_bridge_url,
    validate_overrides,
    validate_reasoning_effort,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError


def _selections(alias=None, patches=None, reasoning=None):
    """Полная матрица ролей × 2 важности; `patches[(role, important)]` подменяет ячейку.

    `reasoning` — режим «мышления» для всех ролей: по умолчанию поля нет, как у старого
    клиента, чтобы проверять обратную совместимость.
    """
    patches = patches or {}
    rows = []
    for role in ROLES:
        for important in (False, True):
            base = {"role": role, "important": important,
                    "alias": alias if role == "researcher" and not important else None}
            if reasoning is not None:
                base["reasoning_effort"] = reasoning
            rows.append({**base, **patches.get((role, important), {})})
    return rows


def test_env_defaults_preserve_strong_model_fallback():
    defaults = env_default_models("base", "strong")
    assert defaults["researcher"] == {"normal": "base", "important": "strong"}
    assert env_default_models("base", None)["coder"]["important"] == "base"


def test_designer_is_a_role_and_defaults_to_kimi_k3():
    assert "designer" in ROLES
    defaults = env_default_models("base", "strong")
    assert defaults["designer"] == {"normal": "kimi-k3", "important": "kimi-k3"}
    assert env_default_models(None, None)["designer"]["normal"] == "kimi-k3"


def test_override_matrix_accepts_null_fallback_and_alias():
    result = validate_overrides(_selections("alpha"))
    assert result["researcher"] == {"normal": {"alias": "alpha"}}
    assert result["finder"] == {}


def test_override_matrix_accepts_any_model_with_loopback_bridge():
    result = validate_overrides(_selections(patches={
        ("designer", False): {"alias": None, "model_id": "glm-4.6", "bridge": "http://127.0.0.1:12044"},
        ("coder", True): {"alias": None, "model_id": "kimi-k3", "bridge": "http://127.0.0.1:12000/"},
    }))
    assert result["designer"]["normal"] == {"model_id": "glm-4.6", "bridge": "http://127.0.0.1:12044"}
    assert result["coder"]["important"]["bridge"] == "http://127.0.0.1:12000"  # путь отброшен, как у советника


@pytest.mark.parametrize("patch", [
    {"alias": None, "model_id": "kimi-k3"},                       # any без моста
    {"alias": None, "bridge": "http://127.0.0.1:12044"},          # any без модели
    {"alias": None, "model_id": "  ", "bridge": "http://127.0.0.1:12044"},  # пустая модель
    {"alias": "alpha", "model_id": "kimi-k3", "bridge": "http://127.0.0.1:12044"},  # алиас и any вместе
    {"alias": None, "model_id": "m", "bridge": "http://example.com:12044"},  # не loopback
    {"alias": None, "model_id": "m", "bridge": "https://127.0.0.1:12044"},   # не http
    {"alias": None, "model_id": "m", "bridge": "http://127.0.0.1:12100"},    # порт выше диапазона
    {"alias": None, "model_id": "m", "bridge": "http://127.0.0.1:11999"},    # порт ниже диапазона
    {"alias": None, "model_id": "m", "bridge": "http://user@127.0.0.1:12044"},  # userinfo
    {"alias": None, "model_id": "m", "bridge": "http://127.0.0.1:12044/?x=1"},  # query
])
def test_any_model_entries_are_strictly_validated(patch):
    with pytest.raises(SwarmError) as error:
        validate_overrides(_selections(patches={("coder", False): {"alias": None, **patch}}))
    assert error.value.code is ErrorCode.validation_error


def test_bridge_url_validation_matches_advisor_loopback_rule():
    assert validate_bridge_url("http://127.0.0.1:12007") == "http://127.0.0.1:12007"
    assert validate_bridge_url(" http://127.0.0.1:12099/v1 ") == "http://127.0.0.1:12099"
    for bad in ("http://localhost:12044", "http://0.0.0.0:12044", "http://127.0.0.1",
                "http://127.0.0.1:80", "", None, 12345):
        with pytest.raises(SwarmError) as error:
            validate_bridge_url(bad)
        assert error.value.code is ErrorCode.validation_error


@pytest.mark.parametrize("mutate", [
    lambda values: values[:-1],
    lambda values: values + [values[0]],
    lambda values: [{**values[0], "role": "unknown"}, *values[1:]],
    lambda values: [{**values[0], "alias": ""}, *values[1:]],
    lambda values: [{**values[0], "extra": 1}, *values[1:]],
])
def test_invalid_override_matrix_is_rejected(mutate):
    with pytest.raises(SwarmError) as error:
        validate_overrides(mutate(_selections()))
    assert error.value.code is ErrorCode.validation_error


def _resolver_with_overrides(monkeypatch, overrides):
    """Resolver, читающий заданный jsonb вместо БД (та же подмена transaction, что и в env-тесте)."""
    @asynccontextmanager
    async def fake_transaction(_sessionmaker):
        class _Session:
            async def execute(self, _query):
                return SimpleNamespace(one_or_none=lambda: SimpleNamespace(overrides=overrides))
        yield _Session()

    monkeypatch.setattr("swarmdeck.services.agent_model_settings.transaction", fake_transaction)
    return AgentModelResolver(object(), base_default="base", strong_default="strong")


@pytest.mark.asyncio
async def test_resolver_uses_env_when_database_is_unavailable(monkeypatch):
    @asynccontextmanager
    async def unavailable(_sessionmaker):
        raise RuntimeError("unavailable")
        yield

    monkeypatch.setattr("swarmdeck.services.agent_model_settings.transaction", unavailable)
    resolver = AgentModelResolver(object(), base_default="base", strong_default="strong")
    assert await resolver.resolve("researcher", False) == "base"
    assert await resolver.resolve("finder", True) == "strong"


@pytest.mark.asyncio
async def test_resolver_reads_legacy_string_and_new_object_overrides(monkeypatch):
    resolver = _resolver_with_overrides(monkeypatch, {
        "researcher": {"normal": "alpha"},  # legacy-строка читается как алиас
        "designer": {"normal": {"model_id": "kimi-k3", "bridge": "http://127.0.0.1:12044"}},
    })
    assert await resolver.resolve("researcher", False) == "alpha"
    assert await resolver.resolve("designer", False) == "kimi-k3"
    target = await resolver.resolve_target("designer", False)
    assert target.mode == "any" and target.bridge == "http://127.0.0.1:12044"
    alias_target = await resolver.resolve_target("researcher", False)
    assert alias_target.mode == "alias" and alias_target.alias == "alpha"
    default_target = await resolver.resolve_target("coder", True)
    assert default_target.mode == "default" and default_target.alias == "strong"


class _FakeResponse:
    def __init__(self, status_code: int, content: bytes):
        self.status_code = status_code
        self.content = content


class _FakeClient:
    """Подставной httpx.AsyncClient: отдаёт заготовленный ответ или падает как сеть."""

    def __init__(self, response=None, error: Exception | None = None):
        self._response, self._error = response, error
        self.requested: list[str] = []

    async def get(self, url: str):
        self.requested.append(url)
        if self._error is not None:
            raise self._error
        return self._response


@pytest.mark.asyncio
async def test_check_bridge_reports_ok_and_model_presence():
    client = _FakeClient(_FakeResponse(200, b'{"data": [{"id": "kimi-k3"}, {"id": "glm-4.6"}, 7]}'))
    found = await check_bridge("http://127.0.0.1:12044", "kimi-k3", client=client)
    assert found == BridgeCheck("http://127.0.0.1:12044", True, "ok", 200, 3, True)
    assert client.requested == ["http://127.0.0.1:12044/v1/models"]
    missing = await check_bridge("http://127.0.0.1:12044", "qwen3", client=client)
    assert missing.ok and missing.model_found is False
    unspecified = await check_bridge("http://127.0.0.1:12044", None, client=client)
    assert unspecified.ok and unspecified.models_count == 3 and unspecified.model_found is None


@pytest.mark.asyncio
async def test_check_bridge_reports_http_error_bad_body_and_outage():
    denied = await check_bridge("http://127.0.0.1:12007", None,
                                client=_FakeClient(_FakeResponse(401, b"unauthorized")))
    assert denied.status == "http_error" and denied.http_status == 401 and not denied.ok
    garbage = await check_bridge("http://127.0.0.1:12007", None,
                                 client=_FakeClient(_FakeResponse(200, b"<html>not json</html>")))
    assert garbage.status == "bad_response" and not garbage.ok
    no_list = await check_bridge("http://127.0.0.1:12007", None,
                                 client=_FakeClient(_FakeResponse(200, b'{"models": []}')))
    assert no_list.status == "bad_response"
    down = await check_bridge("http://127.0.0.1:12007", None,
                              client=_FakeClient(error=httpx.ConnectError("refused")))
    assert down.status == "unavailable" and down.http_status is None and not down.ok


@pytest.mark.asyncio
async def test_check_bridge_rejects_non_loopback_before_any_request():
    client = _FakeClient(_FakeResponse(200, b"{}"))
    with pytest.raises(SwarmError) as error:
        await check_bridge("http://example.com:12044", None, client=client)
    assert error.value.code is ErrorCode.validation_error
    assert client.requested == []


# ---- режим «мышления» (reasoning effort) ----------------------------------------------------


def test_reasoning_effort_accepts_only_known_values():
    for effort in REASONING_EFFORTS:
        assert validate_reasoning_effort(effort) == effort
    for bad in ("HIGH", "low", "none", " high", "high ", 1, True, ["high"], {"effort": "high"}):
        with pytest.raises(SwarmError) as error:
            validate_reasoning_effort(bad)
        assert error.value.code is ErrorCode.validation_error


def test_reasoning_effort_defaults_to_high_for_empty_values():
    """None и пустая строка — «по умолчанию»: так читаются старые записи без ключа."""
    assert DEFAULT_REASONING_EFFORT == "high"
    assert validate_reasoning_effort(None) == "high"
    assert validate_reasoning_effort("") == "high"


def test_old_matrix_without_reasoning_stays_compatible_and_stores_no_default():
    """Старая матрица (без поля) принимается, но дефолт в jsonb не пишется: он и так high."""
    result = validate_overrides(_selections("alpha"))
    assert result["researcher"] == {"normal": {"alias": "alpha"}}
    assert all("reasoning" not in values for values in result.values())


def test_non_default_reasoning_is_stored_per_role_and_default_is_dropped():
    result = validate_overrides(_selections(reasoning="max"))
    assert all(values["reasoning"] == "max" for values in result.values())
    mixed = _selections(reasoning="high", patches={("coder", False): {"reasoning_effort": "minimal"},
                                                   ("coder", True): {"reasoning_effort": "minimal"}})
    result = validate_overrides(mixed)
    assert result["coder"]["reasoning"] == "minimal"
    assert "reasoning" not in result["finder"]  # high — это дефолт, в БД не дублируем


def test_reasoning_may_come_in_one_row_and_applies_to_the_whole_role():
    rows = _selections()
    for row in rows:
        if row["role"] == "designer" and row["important"]:
            row["reasoning_effort"] = "medium"
    result = validate_overrides(rows)
    assert result["designer"]["reasoning"] == "medium"


def test_conflicting_reasoning_between_rows_of_one_role_is_rejected():
    """Роль запускается с одним режимом: два разных значения — ошибка запроса, а не лотерея."""
    rows = _selections(reasoning="max", patches={("coder", True): {"reasoning_effort": "minimal"}})
    with pytest.raises(SwarmError) as error:
        validate_overrides(rows)
    assert error.value.code is ErrorCode.validation_error


def test_invalid_reasoning_value_is_rejected_in_matrix():
    rows = _selections(reasoning="ultra")
    with pytest.raises(SwarmError) as error:
        validate_overrides(rows)
    assert error.value.code is ErrorCode.validation_error


@pytest.mark.asyncio
async def test_resolver_exposes_reasoning_effort_from_overrides(monkeypatch):
    resolver = _resolver_with_overrides(monkeypatch, {"coder": {"reasoning": "minimal"}})
    target = await resolver.resolve_target("coder", False)
    assert target.reasoning_effort == "minimal"
    # У роли без записи — дефолт владельца, а не «нет режима».
    assert (await resolver.resolve_target("finder", True)).reasoning_effort == "high"


@pytest.mark.asyncio
async def test_resolver_treats_garbage_reasoning_as_default(monkeypatch):
    resolver = _resolver_with_overrides(monkeypatch, {"coder": {"reasoning": "турбо"}})
    assert (await resolver.resolve_target("coder", False)).reasoning_effort == "high"
