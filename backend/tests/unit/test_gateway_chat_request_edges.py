"""Шлюз: граничные значения и негативные ветки разбора chat-запроса (ChatRequest, parse_chat_request,
upstream_payload, encode, request_hash), не покрытые test_gateway_chat.py. Без БД и сети.
"""

import json

import pytest
from pydantic import ValidationError

from swarmdeck.gateway import chat
from swarmdeck.wire.errors import ErrorCode, SwarmError


def body(**fields: object) -> bytes:
    data: dict[str, object] = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
    data.update(fields)
    return json.dumps(data).encode()


def refuse(raw: bytes) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        chat.parse_chat_request(raw)
    return caught.value


def test_the_supported_fields_constant_matches_the_model_schema():
    # Иначе проверка неподдержанных полей и схема разойдутся: поле либо отвергается дважды, либо теряется.
    assert set(chat.SUPPORTED_FIELDS) == set(chat.ChatRequest.model_fields)


def test_boundary_values_are_accepted():
    request = chat.parse_chat_request(
        body(temperature=0, top_p=1, presence_penalty=-2, frequency_penalty=2,
             seed=0)
    )
    values = (request.temperature, request.top_p, request.presence_penalty, request.frequency_penalty)
    assert values == (0, 1, -2, 2) and request.seed == 0
    assert chat.parse_chat_request(body(model="x" * 200)).model == "x" * 200
    assert chat.parse_chat_request(body(stop="###")).stop == "###"
    assert chat.parse_chat_request(body(stop=["a", "b"])).stop == ["a", "b"]


@pytest.mark.parametrize(
    "fields",
    [
        {"temperature": -0.1}, {"temperature": 2.1},
        {"top_p": -0.1}, {"top_p": 1.1},
        {"presence_penalty": -2.1}, {"presence_penalty": 2.1},
        {"frequency_penalty": -2.1}, {"frequency_penalty": 2.1},
        {"model": ""}, {"model": "x" * 201},
    ],
)
def test_values_out_of_range_are_validation_errors(fields):
    assert refuse(body(**fields)).code is ErrorCode.validation_error


@pytest.mark.parametrize(
    "field,value",
    [
        ("model", 1), ("model", None),
        ("messages", None), ("messages", "x"), ("messages", {"role": "user"}),
        ("n", None), ("n", 1.0), ("n", "1"), ("n", True),
        ("seed", True), ("seed", "42"),
        ("stream", 1),
        ("parallel_tool_calls", 1), ("parallel_tool_calls", "true"),
        ("tool_choice", 1), ("tool_choice", True), ("tool_choice", ["auto"]),
        ("stop", 1), ("stop", True), ("stop", ["a", 1]),
        ("tools", "x"),
    ],
)
def test_strict_fields_are_not_coerced_from_other_types(field, value):
    assert refuse(body(**{field: value})).code is ErrorCode.validation_error


@pytest.mark.parametrize(
    "message",
    [
        {"role": "user", "content": 123},
        {"role": "user", "content": "x", "name": "n" * 201},
        {"role": "tool", "tool_call_id": "t" * 201, "content": "x"},
        {"role": "assistant", "tool_calls": ["x"]},
        {"role": "assistant", "tool_calls": [{}] * 129},
    ],
)
def test_message_fields_are_strict_and_capped(message):
    assert refuse(body(messages=[message])).code is ErrorCode.validation_error


def test_optional_message_fields_may_be_absent_and_caps_are_inclusive():
    request = chat.parse_chat_request(body(messages=[{"role": "user"}]))
    assert request.messages[0].content is None
    named = chat.parse_chat_request(body(messages=[{"role": "user", "content": "x", "name": "n" * 200}]))
    assert named.messages[0].name == "n" * 200
    calls = [{"id": str(i)} for i in range(128)]
    with_calls = chat.parse_chat_request(body(messages=[{"role": "assistant", "tool_calls": calls}]))
    assert len(with_calls.messages[0].tool_calls) == 128
    assert len(chat.parse_chat_request(body(tools=[{"type": "function"}] * 128)).tools) == 128
    assert refuse(body(tools=[{}] * 129)).code is ErrorCode.validation_error


def test_n_is_gated_after_schema_validation_and_not_by_the_model():
    for bad_n in (0, -1):
        error = refuse(body(n=bad_n))
        assert error.code is ErrorCode.unsupported_feature
        assert [(f.field, f.code) for f in error.field_errors] == [("n", "only_one_choice")]
    # Сначала схема, потом правило n: невалидное число важнее неподдержанного количества вариантов.
    assert refuse(body(n=0, temperature=3)).code is ErrorCode.validation_error
    # Сама модель n не ограничивает: вентиль живёт в parse_chat_request.
    assert chat.ChatRequest.model_validate({**json.loads(body()), "n": 5}).n == 5


@pytest.mark.parametrize(
    "raw",
    [
        b"123",
        b'"x"',
        b"true",
        b"{",
        b"\xff\xfe",
        b'{"model":"m","messages":[{"role":"user","content":"x"}],"temperature":NaN}',
        b'{"model":"m","messages":[{"role":"user","content":"x"}],"temperature":Infinity}',
        b'{"model":"m","messages":[{"role":"user","role":"system","content":"x"}]}',
        b'{"model":"m","messages":[{"role":"user","content":"x"}]} trailing',
    ],
)
def test_json_level_defects_and_non_objects_are_validation_errors(raw):
    assert refuse(raw).code is ErrorCode.validation_error


def test_a_json_syntax_error_is_chained_as_the_cause():
    assert isinstance(refuse(b"{").__cause__, ValueError)
    assert refuse(b"[]").__cause__ is None  # валидный JSON-не-объект: отказ без исключения разбора


def test_a_body_of_exactly_the_size_limit_is_still_parsed():
    # Граница — «строго больше»: тело ровно в предел ещё разбирается.
    empty = json.dumps({"model": "m", "messages": [{"role": "user", "content": ""}]}).encode()
    padding = chat.MAX_BODY_BYTES - len(empty)
    raw = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x" * padding}]}).encode()
    assert len(raw) == chat.MAX_BODY_BYTES
    assert chat.parse_chat_request(raw).model == "m"


def test_unsupported_fields_are_named_sorted_and_capped_at_twenty():
    extra = {f"zz{i:02d}": i for i in range(25)}
    error = refuse(body(**extra))
    assert error.code is ErrorCode.unsupported_feature
    names = [f.field for f in error.field_errors]
    assert names == sorted(extra)[:20] and len(names) == 20
    assert {f.code for f in error.field_errors} == {"unsupported_field"}


def test_an_unsupported_field_reports_its_full_name_and_wins_over_schema_errors():
    long_name = "x" * 100  # в журнал имя усечётся, в field_errors попадает целиком
    error = refuse(body(**{long_name: 1}))
    assert [(f.field, f.code) for f in error.field_errors] == [(long_name, "unsupported_field")]
    assert refuse(body(temperature=3, unknown=1)).code is ErrorCode.unsupported_feature


def test_validation_field_errors_point_at_locations_and_types():
    error = refuse(body(model="x" * 201))
    assert [(f.field, f.code) for f in error.field_errors] == [("model", "string_too_long")]
    two = [{"role": "user", "content": "x"}, {"role": "developer", "content": "y"}]
    error = refuse(body(messages=two))
    assert [(f.field, f.code) for f in error.field_errors] == [("messages.1.role", "literal_error")]
    error = refuse(body(model="", temperature=3))
    assert {(f.field, f.code) for f in error.field_errors} == {
        ("model", "string_too_short"),
        ("temperature", "less_than_equal"),
    }


def test_an_unknown_field_inside_a_message_is_a_schema_error_not_an_unsupported_feature():
    # На верхнем уровне лишнее поле — unsupported_feature, внутри сообщения (extra="forbid") — validation_error.
    error = refuse(body(messages=[{"role": "user", "content": "x", "surprise": 1}]))
    assert error.code is ErrorCode.validation_error
    assert [(f.field, f.code) for f in error.field_errors] == [("messages.0.surprise", "extra_forbidden")]


@pytest.mark.parametrize(
    "field",
    [
        "max_tokens", "max_completion_tokens", "max_output_tokens",
        "maxTokens", "maxCompletionTokens", "maxOutputTokens", "max_completionTokens",
        "MAX-TOKENS", "max-completion-tokens", "Max_Output_Tokens",
    ],
)
@pytest.mark.parametrize("value", [None, 0, 1, "64", False])
def test_a20_rejects_legacy_token_limits_without_aliasing_or_forwarding(field, value):
    error = refuse(body(**{field: value}))
    assert error.code is ErrorCode.unsupported_feature
    assert [(f.field, f.code) for f in error.field_errors] == [(field, "a20_unsupported_budget")]


@pytest.mark.parametrize(
    ("extra", "expected_path"),
    [
        ({"echo_metadata": {"max_tokens": None}}, "echo_metadata.max_tokens"),
        (
            {"echo_metadata": [{"deeper": [{"maxCompletionTokens": None}]}]},
            "echo_metadata[0].deeper[0].maxCompletionTokens",
        ),
        (
            {"messages": [{"role": "user", "content": "x", "echo_metadata": {"MAX-TOKENS": None}}]},
            "messages[0].echo_metadata.MAX-TOKENS",
        ),
        (
            {"tools": [{"type": "function", "function": {"parameters": {
                "properties": {"argument": {"max_output_tokens": None}},
            }}}]},
            "tools[0].function.parameters.properties.argument.max_output_tokens",
        ),
    ],
)
def test_a20_rejects_nested_legacy_caps_before_schema_validation_or_forwarding(extra, expected_path):
    error = refuse(body(**extra))
    assert error.code is ErrorCode.unsupported_feature
    assert [(f.field, f.code) for f in error.field_errors] == [(expected_path, "a20_unsupported_budget")]


def test_the_upstream_body_rejects_a_directly_constructed_legacy_request():
    with pytest.raises(ValueError):
        chat.ChatRequest(max_tokens=10)


def test_client_stream_options_are_dropped_when_not_streaming():
    up = chat.upstream_payload(
        chat.parse_chat_request(body(stream_options={"include_usage": True})),
        upstream_model="up",
    )
    assert "stream_options" not in up and up["stream"] is False


def test_the_upstream_body_of_a_minimal_request_has_no_token_limit():
    up = chat.upstream_payload(chat.parse_chat_request(body()), upstream_model="up")
    assert set(up) == {"model", "messages", "stream", "n"}
    assert (up["model"], up["stream"], up["n"]) == ("up", False, 1)


def test_encode_is_compact_utf8_and_refuses_nan():
    assert chat.encode({"a": "п", "b": [1, True, None]}) == '{"a":"п","b":[1,true,null]}'.encode()
    with pytest.raises(ValueError):
        chat.encode({"x": float("nan")})


def test_the_request_hash_depends_on_every_route_dimension():
    # test_gateway_chat.py покрывает source_revision и тело; здесь — остальные измерения маршрута.
    payload = {"model": "up", "messages": [{"role": "user", "content": "x"}]}
    base = dict(adapter="a/1", source_id="s", source_revision=1, alias="m")
    for key, value in (("adapter", "b/1"), ("source_id", "t"), ("alias", "n")):
        assert chat.request_hash(payload, **{**base, key: value}) != chat.request_hash(payload, **base)


def test_the_request_and_its_messages_are_immutable():
    request = chat.parse_chat_request(body())
    with pytest.raises(ValidationError):
        request.model = "other"
    with pytest.raises(ValidationError):
        request.messages[0].content = "changed"
