"""Список агентов: группировка, upstream, права и валидация группы."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.services import agent_list
from swarmdeck.wire.errors import SwarmError

ITEMS = [
    {"task_id": "1", "root_task_id": "r1", "role": "coder", "launch_method": "backend"},
    {"task_id": "2", "root_task_id": "r1", "role": "researcher", "launch_method": "roy-bash"},
    {"task_id": "3", "root_task_id": "r2", "role": "coder", "launch_method": None},
]


def test_group_by_role_task_and_swarm():
    by_role = {g["key"]: g["count"] for g in agent_list.group_items(ITEMS, "role")}
    assert by_role == {"coder": 2, "researcher": 1}
    assert {g["key"]: g["count"] for g in agent_list.group_items(ITEMS, "task")} == {"r1": 2, "r2": 1}
    assert {g["key"]: g["count"] for g in agent_list.group_items(ITEMS, "swarm")} == {"backend": 2, "roy-bash": 1}


def test_empty_list_has_no_groups():
    assert agent_list.group_items([], "role") == []


def test_unknown_group_rejected():
    with pytest.raises(SwarmError):
        agent_list.group_items(ITEMS, "zzz")


def test_upstream_falls_back_to_default_and_flags_health():
    assert agent_list.upstream_of("zb/x", "zb/d", True) == {"model": "zb/x", "provider": "zb", "health": "ok"}
    assert agent_list.upstream_of(None, "zb/d", False) == {"model": "zb/d", "provider": "zb", "health": "unknown"}
    assert agent_list.upstream_of(None, None, True)["provider"] is None


async def call(authenticator, path):
    app = create_app(None, authenticator)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.get(path)


async def test_anonymous_refused():
    assert (await call(DenyAllAuthenticator(), "/api/agents")).status_code == 401


async def test_bad_project_id_is_validation_error():
    assert (await call(FixedOwnerAuthenticator(uuid.uuid4()), "/api/agents?project=nope")).status_code in (400, 422)
