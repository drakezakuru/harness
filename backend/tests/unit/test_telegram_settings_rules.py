"""services.telegram.validate_settings: какие настройки допустимы для каждого вида записи реестра."""

import pytest

from swarmdeck.services import telegram as svc
from swarmdeck.wire.errors import ErrorCode, SwarmError

SECRET = "sk-" + "a" * 40


def refuses(kind, settings):
    with pytest.raises(SwarmError) as info:
        svc.validate_settings(kind, settings)
    assert info.value.code == ErrorCode.validation_error


@pytest.mark.parametrize(
    ("kind", "settings"),
    [
        ("bot", {}), ("bot", {"username": "swarm_bot"}), ("bot", {"persona": {"timezone": "Europe/Moscow"}}),
        ("account", {"protected_file_ref": "ref", "authorization_status": "ok"}), ("entity", {"type": "channel", "owned": True, "rubric_topics": ["a"]}),
        ("topic", {"rubric": "#находка"}), ("source", {}), ("source", {"mode": "discovery", "keywords": ["api"], "hot_reactions": 10, "poll_seconds": 3600}),
    ],
)
def test_known_settings_of_each_kind_are_accepted(kind, settings):
    svc.validate_settings(kind, settings)


@pytest.mark.parametrize("kind", ["bot", "account", "entity", "topic", "source"])
def test_unknown_keys_are_refused_for_every_kind(kind):
    refuses(kind, {"чужое": 1})


def test_settings_of_another_kind_are_refused():
    refuses("bot", {"mode": "watch"})
    refuses("source", {"username": "x"})
    refuses("topic", {"persona": {}})


def test_a_secret_in_any_setting_is_refused():
    for kind, settings in (("bot", {"username": SECRET}), ("source", {"keywords": [SECRET]}), ("account", {"protected_file_ref": SECRET})):
        refuses(kind, settings)


def test_persona_must_be_well_formed_and_have_a_real_timezone():
    refuses("bot", {"persona": {"timezone": "Нет/Такого"}})
    with pytest.raises(ValueError):  # неверная форма персоны — ошибка валидации модели
        svc.validate_settings("bot", {"persona": {"quiet_start": 99}})


@pytest.mark.parametrize("mode", ["watch", "competitor", "own", "discovery", "feed"])
def test_every_known_source_mode_is_accepted(mode):
    svc.validate_settings("source", {"mode": mode})


@pytest.mark.parametrize("settings", [{"mode": "steal"}, {"mode": ""}, {"mode": None}])
def test_unknown_source_modes_are_refused(settings):
    refuses("source", settings)


@pytest.mark.parametrize(
    "keywords",
    ["api", ["x"] * 51, [""], ["я" * 101], [5], None, {"a": 1}],
)
def test_source_keywords_must_be_a_short_list_of_short_strings(keywords):
    refuses("source", {"keywords": keywords})


def test_source_keywords_at_the_limits_are_accepted():
    svc.validate_settings("source", {"keywords": ["x" * 100] * 50})
    svc.validate_settings("source", {"keywords": []})


@pytest.mark.parametrize(
    ("key", "value"),
    [("hot_reactions", -1), ("hot_reactions", 1000001), ("hot_reactions", True), ("hot_reactions", "5"), ("hot_reactions", 1.5),
     ("poll_seconds", 9), ("poll_seconds", 86401), ("poll_seconds", True), ("poll_seconds", "60")],
)
def test_numeric_source_settings_must_be_real_integers_in_range(key, value):
    refuses("source", {key: value})


@pytest.mark.parametrize(("key", "value"), [("hot_reactions", 0), ("hot_reactions", 1000000), ("poll_seconds", 10), ("poll_seconds", 86400)])
def test_numeric_source_settings_accept_their_borders(key, value):
    svc.validate_settings("source", {key: value})
