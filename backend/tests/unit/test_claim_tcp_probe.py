import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from swarmdeck.services.claim_pipeline import default_tcp_probe


@pytest.mark.parametrize(
    ('args', 'kwargs', 'expected'),
    [((), {}, 3.0), ((0.25,), {}, 0.25), ((), {'timeout_seconds': 0.5}, 0.5)],
)
async def test_tcp_probe_preserves_positional_timeout_contract(monkeypatch, args, kwargs, expected):
    writer = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
    connect = AsyncMock(return_value=(None, writer))
    wait = Mock(wraps=asyncio.wait_for)
    monkeypatch.setattr(
        asyncio.get_running_loop(), 'getaddrinfo',
        AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('93.184.216.34', 8080))]),
    )
    monkeypatch.setattr(asyncio, 'open_connection', connect)
    monkeypatch.setattr(asyncio, 'wait_for', wait)

    assert await default_tcp_probe('public.example', 8080, *args, **kwargs) >= 1
    assert wait.call_args.kwargs == {'timeout': expected}
    connect.assert_awaited_once_with('public.example', 8080)
    writer.close.assert_called_once_with()
    writer.wait_closed.assert_awaited_once_with()


async def test_tcp_probe_rejects_private_resolution_before_connect(monkeypatch):
    connect = AsyncMock()
    monkeypatch.setattr(
        asyncio.get_running_loop(), 'getaddrinfo',
        AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 8080))]),
    )
    monkeypatch.setattr(asyncio, 'open_connection', connect)

    assert await default_tcp_probe('private.example', 8080) is None
    connect.assert_not_called()


@pytest.mark.parametrize('error', [TimeoutError, OSError])
async def test_tcp_probe_connection_failure_returns_none(monkeypatch, error):
    monkeypatch.setattr(
        asyncio.get_running_loop(), 'getaddrinfo',
        AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('93.184.216.34', 8080))]),
    )
    monkeypatch.setattr(asyncio, 'open_connection', AsyncMock(side_effect=error))
    assert await default_tcp_probe('public.example', 8080, 0.25) is None
