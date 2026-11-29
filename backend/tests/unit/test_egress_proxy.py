"""Egress-прокси браузера: проверка и закрепление адреса — на стороне прокси (локальные синтетические серверы)."""

import asyncio

import pytest

from swarmdeck.browser.egress import EgressProxy


class Resolver:
    def __init__(self, table):
        self.table = table

    async def resolve(self, host):
        if host not in self.table:
            raise OSError("нет имени")
        return self.table[host]


@pytest.fixture
async def origin():
    seen: list[bytes] = []

    async def handle(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(head)
        body = b"hello"
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1], seen
    server.close()
    await server.wait_closed()


@pytest.fixture
async def proxy(origin):
    port, _ = origin
    connected: list[tuple[str, int]] = []

    async def connect(ip, target_port):  # все «публичные» адреса ведут на локальный сервер, но фиксируется, куда шли на самом деле
        connected.append((ip, target_port))
        return await asyncio.open_connection("127.0.0.1", port)

    resolver = Resolver({"shop.test": ["93.184.216.34"], "inner.test": ["10.0.0.5"], "mixed.test": ["93.184.216.34", "127.0.0.1"]})
    instance = EgressProxy(resolver, allowed_ports=(80, 443, port), connect=connect, head_timeout=2, idle_timeout=2)
    await instance.start()
    instance.connected = connected  # type: ignore[attr-defined]
    yield instance
    await instance.aclose()


async def talk(proxy, data: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
    writer.write(data)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(65536), 5)
    finally:
        writer.close()


async def test_a_plain_http_request_goes_to_the_pinned_validated_ip_and_hop_headers_are_dropped(proxy, origin):
    port, seen = origin
    reply = await talk(proxy, f"GET http://shop.test:{port}/p?q=1 HTTP/1.1\r\nHost: shop.test:{port}\r\nProxy-Connection: keep-alive\r\nProxy-Authorization: Basic eA==\r\n\r\n".encode())
    assert reply.startswith(b"HTTP/1.1 200") and reply.endswith(b"hello")
    assert proxy.connected == [("93.184.216.34", port)]
    request = seen[0].decode()
    assert request.startswith("GET /p?q=1 HTTP/1.1") and "Proxy-" not in request and "Connection: close" in request


async def test_connect_tunnels_to_validated_addresses_only(proxy, origin):
    reply = await talk(proxy, b"CONNECT shop.test:443 HTTP/1.1\r\nHost: shop.test:443\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 200 Connection Established")
    assert proxy.connected == [("93.184.216.34", 443)]


@pytest.mark.parametrize(
    "request_line",
    [
        "CONNECT inner.test:443",          # имя ведёт на частный адрес
        "CONNECT mixed.test:443",          # хотя бы один адрес набора запрещён — отказ всему набору
        "CONNECT 127.0.0.1:443",           # литерал
        "CONNECT 169.254.169.254:80",      # метаданные облака
        "CONNECT shop.test:22",            # порт не из списка
        "CONNECT shop.test",               # порт не указан
        "CONNECT [::1]:443",
        "GET http://inner.test/",
        "GET http://user:pw@shop.test/",   # userinfo
        "GET http://2130706433/",          # числовой хост
    ],
)
async def test_forbidden_targets_get_403_and_nothing_is_connected(proxy, request_line):
    reply = await talk(proxy, f"{request_line} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    assert reply.startswith(b"HTTP/1.1 403"), reply[:60]
    assert proxy.connected == []


async def test_requests_to_the_proxy_itself_and_unknown_names_are_not_served(proxy):
    assert (await talk(proxy, b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")).startswith(b"HTTP/1.1 400")
    assert (await talk(proxy, b"garbage\r\n\r\n")).startswith(b"HTTP/1.1 400")
    assert (await talk(proxy, b"CONNECT nowhere.test:443 HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 403")  # DNS не разрешил имя = отказ
    assert proxy.connected == []
