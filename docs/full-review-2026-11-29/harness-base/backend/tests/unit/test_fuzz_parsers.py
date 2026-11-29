"""Случайные и испорченные входы не должны ронять разборщики: только штатные ошибки, без зависаний (фиксированное зерно)."""

import asyncio
import json
import random

import pytest

from swarmdeck.agents.actions import ActionError, parse_action
from swarmdeck.agents.loop import CheckpointError, parse_checkpoint
from swarmdeck.browser.egress import EgressProxy

SEEDS = range(300)
SAMPLES = [
    '{"action":"fetch","url":"https://a.example/","max_chars":10}',
    '{"action":"browser_click","locator":{"kind":"css","value":"#x"}}',
    '{"action":"draft_finding","terms":{"service_id":"a"},"evidence_ids":["x"],"is_referral":false}',
    '{"action":"finish","outcome":"completed","summary":"ok","limitations":["a"],"artifact_ids":[]}',
    '{"messages":[{"role":"system","content":"s"},{"role":"user","content":"u"}],"spawned":[],"steps":1}',
]


def mutate(rng: random.Random, text: str) -> str:
    chars = list(text)
    for _ in range(rng.randint(1, 6)):
        kind = rng.randint(0, 4)
        position = rng.randrange(len(chars) + 1)
        if kind == 0 and chars:
            del chars[min(position, len(chars) - 1)]
        elif kind == 1:
            chars.insert(position, rng.choice('{}[]",:\\ \n\u0000\u2028я0-'))
        elif kind == 2 and chars:
            chars[min(position, len(chars) - 1)] = rng.choice(["null", "[]", "{}", "1e999", '"' * 3, "9" * 400])
        elif kind == 3:
            return text[:position]
        else:
            chars = list("[" * rng.randint(1, 3000) + "".join(chars))  # глубокая вложенность
    return "".join(chars)


@pytest.mark.parametrize("seed", SEEDS)
def test_action_and_checkpoint_parsers_only_raise_their_own_errors(seed):
    rng = random.Random(seed)
    sample = rng.choice(SAMPLES)
    broken = mutate(rng, sample)
    try:
        parse_action(broken)
    except ActionError:
        pass
    try:
        parse_checkpoint(broken.encode("utf-8", errors="replace"))
    except CheckpointError:
        pass


def test_random_json_values_are_never_accepted_as_actions_by_accident():
    rng = random.Random(7)
    for _ in range(500):
        value = rng.choice([None, 1, "x", [], {}, [1], {"action": 1}, {"action": "nope"}, {"action": "fetch"}, {"action": "browser_type"}])
        with pytest.raises(ActionError):
            parse_action(json.dumps(value))


class Resolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


async def test_the_egress_proxy_survives_garbage_and_never_connects_for_it():
    connected: list[tuple[str, int]] = []

    async def connect(ip, port):
        connected.append((ip, port))
        raise OSError("не подключаемся")

    proxy = EgressProxy(Resolver(), connect=connect, head_timeout=0.3, idle_timeout=0.3)
    await proxy.start()
    rng = random.Random(11)
    try:
        for _ in range(60):
            blob = bytes(rng.randrange(256) for _ in range(rng.randint(0, 200)))
            if rng.random() < 0.5:
                blob += b"\r\n\r\n"
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(blob)
            await writer.drain()
            try:
                await asyncio.wait_for(reader.read(1024), 2)  # ответ или закрытие — но не зависание
            finally:
                writer.close()
        # и один заведомо корректный запрос после мусора: служба жива
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
        writer.write(b"CONNECT shop.test:443 HTTP/1.1\r\n\r\n")
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(1024), 2)
        writer.close()
        assert reply.startswith(b"HTTP/1.1 502")  # подключение «не удалось» — штатный отказ
    finally:
        await proxy.aclose()
    assert all(ip == "93.184.216.34" for ip, _ in connected)  # подключения шли только на проверенный адрес


def test_url_html_and_secret_scanners_do_not_crash_on_hostile_input():
    from dontdo.guards import network
    from dontdo.guards.base import GuardViolation
    from dontdo.guards.secrets import find_in_text, redact_text
    from swarmdeck.services.page_text import html_to_text

    rng = random.Random(5)
    pool = ["http://", "https://", "[::1]", "0x7f.1", "2130706433", "@", "%00", "\u202e", "evil.com", ":99999", ":80", "/", "?", "#", "\\", " ", "ü.example", "169.254.169.254", "[::ffff:10.0.0.1]"]
    for _ in range(400):
        url = "".join(rng.choice(pool) for _ in range(rng.randint(1, 8)))
        try:
            network.parse_fetch_url(url)
        except GuardViolation:
            pass
    tags = ["<div>", "</div>", "<script>", "</script>", "<p hidden>", "<a href='", "'>", "<!--", "-->", "<style>", "&amp;", "&#x0;", "<", ">", "текст", " sk-" + "a" * 30 + " ", "<svg><", "</"]
    for _ in range(300):
        html = "".join(rng.choice(tags) for _ in range(rng.randint(1, 60)))
        text = html_to_text(html, base_url="https://a.example/")
        assert "sk-" + "a" * 30 not in redact_text(text)[0]
        find_in_text(html)
    assert html_to_text("<div>" * 5000 + "глубоко") is not None  # очень глубокая вложенность: без рекурсии и без падения
