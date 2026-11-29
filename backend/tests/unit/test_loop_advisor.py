"""Советник JEV: адрес только loopback, ответ по форме, любой сбой — «совета нет»; настройка из окружения."""

import json

import httpx
import pytest

from swarmdeck.agents.advisor import JevAdvisor, advisor_url
from swarmdeck.config import ConfigError, _advisor_url


@pytest.mark.parametrize("url", ["http://127.0.0.1:12042", "http://127.0.0.1:12042/", "http://127.0.0.1:12000"])
def test_a_loopback_bridge_address_is_accepted_and_normalized(url):
    assert advisor_url(url) == f"http://127.0.0.1:{12000 if url.endswith('12000') else 12042}"


@pytest.mark.parametrize(
    "url",
    ["https://127.0.0.1:12042", "http://localhost:12042", "http://127.0.0.1:8000", "http://127.0.0.1:12100", "http://127.0.0.1", "http://10.0.0.1:12042",
     "http://user@127.0.0.1:12042", "http://127.0.0.1:12042?x=1", "http://jev-ai.pro", "", "not a url"],
)
def test_any_other_address_is_refused(url):
    with pytest.raises(ValueError):
        advisor_url(url)


def test_the_setting_is_optional_and_a_bad_value_stops_the_start():
    assert _advisor_url({}) is None and _advisor_url({"SWARMDECK_LOOP_ADVISOR_URL": " "}) is None
    assert _advisor_url({"SWARMDECK_LOOP_ADVISOR_URL": "http://127.0.0.1:12042/"}) == "http://127.0.0.1:12042"
    with pytest.raises(ConfigError):
        _advisor_url({"SWARMDECK_LOOP_ADVISOR_URL": "http://jev-ai.pro"})


def advisor_with(handler):
    return JevAdvisor("http://127.0.0.1:12042", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def answer(choice, confidence):
    return httpx.Response(200, json={"answers": {"next": {"type": "choice", "choice": choice, "confidence": confidence}}})


async def test_the_request_carries_only_action_names_and_a_confident_known_choice_is_returned():
    seen = {}

    def handler(request):
        seen["body"], seen["auth"], seen["url"] = json.loads(request.content), request.headers["authorization"], str(request.url)
        return answer("stop", 0.8)

    signatures = ["Fetch:https://a.example/", "Fetch:https://a.example/", "Fetch:https://a.example/", "Fetch:https://a.example/"]
    assert await advisor_with(handler)(signatures) == "stop"
    assert seen["url"] == "http://127.0.0.1:12042/v1/systemone" and seen["auth"] == "Bearer jev"
    assert seen["body"]["state"] == {"recent_actions": signatures, "same_action_repeated": True}
    assert set(seen["body"]["questions"]["next"]["criteria"]) == {"continue", "retry", "verify", "stop"}


@pytest.mark.parametrize(
    "response",
    [answer("stop", 0.3), answer("delete-everything", 0.99), answer("stop", "много"), httpx.Response(200, json={"answers": {}}), httpx.Response(200, json=[]),
     httpx.Response(200, text="not json"), httpx.Response(503, json={"error": "кулдаун"})],
)
async def test_an_unconfident_unknown_or_malformed_answer_gives_no_advice(response):
    assert await advisor_with(lambda request: response)(["Fetch:x"] * 4) is None


async def test_a_network_failure_gives_no_advice():
    def down(request):
        raise httpx.ConnectError("мост не отвечает")

    assert await advisor_with(down)(["Fetch:x"] * 4) is None
