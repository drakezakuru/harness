"""Проекты: права и валидация до обращения к БД; миграция 0090 обратима."""

import importlib.util
import pathlib
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.services import projects
from swarmdeck.wire.errors import SwarmError
from tests.migration_chain import linear_order, read


async def call(authenticator, method, path, **kw):
    app = create_app(None, authenticator)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.request(method, path, **kw)


@pytest.mark.parametrize("method,path", [("GET", "/api/projects"), ("POST", "/api/projects"), ("GET", "/api/sessions/unassigned")])
async def test_anonymous_refused(method, path):
    assert (await call(DenyAllAuthenticator(), method, path, json={"name": "x"})).status_code == 401


async def test_unknown_field_rejected_before_db():
    response = await call(FixedOwnerAuthenticator(uuid.uuid4()), "POST", "/api/projects", json={"name": "x", "evil": 1})
    assert response.status_code == 400 or response.status_code == 422


@pytest.mark.parametrize("bad", ["", "   ", "x" * 121, None, 5])
def test_name_validation(bad):
    with pytest.raises(SwarmError):
        projects.clean_name(bad)


def test_name_is_trimmed():
    assert projects.clean_name("  Мой проект ") == "Мой проект"


def test_migration_0090_is_reversible_and_keeps_sessions():
    path = pathlib.Path(__file__).parents[2] / "alembic/versions/0090_projects.py"
    spec = importlib.util.spec_from_file_location("m0090", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # 0090 — звено цепочки, а не её голова: родитель берётся из фактического порядка миграций.
    chain = linear_order(read())
    assert module.revision == "0090" and chain[chain.index("0090") - 1] == module.down_revision
    source = path.read_text()
    assert "DROP TABLE IF EXISTS projects" in source and "ON DELETE SET NULL" in source
    assert "DROP COLUMN IF EXISTS project_id" in source
